"""Main entry point — the moderator bot and the services beside it.

One Telegram identity, one dispatcher. Alongside its polling loop this process
sweeps unanswered captchas and records member counts — work that needs a
long-lived bot, which is what this process is.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from aiogram.utils.callback_answer import CallbackAnswerMiddleware

from app.core.alerts import AlertHandler
from app.core.config import settings
from app.core.container import setup_container
from app.core.enums import Touchpoint
from app.core.error_tracking import setup_error_tracking
from app.core.logging import get_logger, setup_logging

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from app.db.session import close_db, get_session_maker
from app.presentation.telegram import heartbeat
from app.presentation.telegram.handlers import router
from app.presentation.telegram.metrics import ApiCallMetrics, run_metrics_server, run_queue_depths
from app.presentation.telegram.middlewares import (
    ApprovedChatGateMiddleware,
    AudienceMiddleware,
    BlacklistMiddleware,
    ChatStateMiddleware,
    DependenciesMiddleware,
    HandlerNameMiddleware,
    HistoryMiddleware,
    LoggingContextMiddleware,
    ManagedChatsMiddleware,
)
from app.presentation.telegram.middlewares.logging_context import AlreadyReported
from app.presentation.telegram.profile import publish_profile

setup_logging()
setup_error_tracking("bot")
logger = get_logger("bot")


_ALREADY_REPORTED = AlreadyReported()


# ---------------------------------------------------------------------------
# Lifecycle callbacks (main bot only)
# ---------------------------------------------------------------------------


# A connection reset on the first call once failed a deploy (#549, 2026-12-13):
# the process exited and the deploy's wait called the bot unhealthy, though the
# restart polled within seconds. At most 5×10 s of attempts and 2+4+6+8 s of
# waiting per call, inside the time the healthcheck and the deploy allow.
STARTUP_ATTEMPTS = 5
STARTUP_ATTEMPT_TIMEOUT_SECONDS = 10.0
STARTUP_RETRY_DELAY_SECONDS = 2.0


async def _at_startup[T](call: Callable[[], Awaitable[T]], *, name: str) -> T:
    """Make a call the bot cannot start without, riding out a passing fault.

    Retried: the network, a timeout, and Telegram's own 5xx (it restarts too).
    Anything else Telegram answered (a revoked token, a refusal) will answer the
    same way again, and ends the process at once.
    """
    for attempt in range(1, STARTUP_ATTEMPTS + 1):
        try:
            async with asyncio.timeout(STARTUP_ATTEMPT_TIMEOUT_SECONDS):
                return await call()
        except (TelegramNetworkError, TelegramServerError, TimeoutError) as e:
            if attempt == STARTUP_ATTEMPTS:
                raise
            logger.warning("startup_call_retry", call=name, attempt=attempt, error=str(e), error_type=type(e).__name__)
            await asyncio.sleep(STARTUP_RETRY_DELAY_SECONDS * attempt)
    raise AssertionError("unreachable")  # pragma: no cover


async def konnekt_username(bot: Bot) -> str | None:
    """The main bot's @name, asked once with retries; aiogram's poller reuses the cached answer."""
    return (await _at_startup(bot.me, name="get_me")).username


async def on_startup(bot: Bot) -> None:
    """Main bot startup: clear any leftover webhook before polling."""
    try:
        await _at_startup(bot.delete_webhook, name="delete_webhook")
        logger.info("main_bot_startup_complete")
    except Exception as e:
        logger.error("startup_error", error=str(e), exc_info=True)
        raise

    # Deliberately not fatal, and deliberately after the line above: a bot that
    # could not draw its menu button still moderates, and refusing to start
    # over a cosmetic call would trade the whole service for a nicety.
    try:
        await publish_profile(bot)
    except Exception as e:
        logger.warning("profile_not_set", error=str(e), exc_info=True)


async def on_shutdown(bot: Bot) -> None:
    """Main bot shutdown.

    Not `bot.close()`: that is the Bot API method for moving a bot between API
    servers, refused for ten minutes after launch. The HTTP session is closed
    by `_run_polling`, and the database by `main` once nothing uses it.
    """
    try:
        await bot.delete_webhook()
    except Exception as e:
        logger.warning("shutdown_delete_webhook_failed", error=str(e), exc_info=True)
    logger.info("main_bot_shutdown_complete")


# ---------------------------------------------------------------------------
# Initialization helpers
# ---------------------------------------------------------------------------


def _setup_main_bot(session_maker: async_sessionmaker[AsyncSession]) -> tuple[Bot, Dispatcher]:
    """Create and configure the moderation bot — the only bot in this process."""
    bot = Bot(token=settings.telegram.token, default=DefaultBotProperties(parse_mode="HTML"))
    bot.session.middleware(heartbeat.PollingHeartbeat())
    bot.session.middleware(ApiCallMetrics())
    return bot, build_dispatcher(bot, session_maker)


def build_dispatcher(bot: Bot, session_maker: async_sessionmaker[AsyncSession]) -> Dispatcher:
    """The moderator dispatcher, middlewares in their order, for any bot."""
    dp = Dispatcher()

    # First, so everything below logs with the update in hand, and a failure
    # is reported once, here, with it.
    dp.update.outer_middleware(LoggingContextMiddleware())
    for observer in dp.observers.values():
        if observer is not dp.update and observer is not dp.errors:
            observer.middleware(HandlerNameMiddleware())
    # aiogram logs the same exception again, without any of that.
    logging.getLogger("aiogram.event").addFilter(_ALREADY_REPORTED)
    dp.update.outer_middleware(AudienceMiddleware(session_maker, Touchpoint.MAIN_BOT))
    dp.update.middleware(DependenciesMiddleware(session_pool=session_maker, bot=bot))
    dp.update.middleware(ManagedChatsMiddleware())
    # Before the approval gate: what the bot is in a chat is worth knowing before anybody approves it.
    dp.update.middleware(ChatStateMiddleware())
    dp.update.middleware(HistoryMiddleware())
    dp.update.middleware(ApprovedChatGateMiddleware())
    # Outer, so they see every message and membership change: an inner
    # middleware runs only once a handler's filters match, and plain text
    # matches none, so a blacklisted member could write freely. Also at the
    # door: a blacklisted user who rejoins must not get to speak once first.
    dp.message.outer_middleware(BlacklistMiddleware())
    dp.chat_member.outer_middleware(BlacklistMiddleware())
    dp.callback_query.middleware(CallbackAnswerMiddleware())

    dp.include_router(router)

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    return dp


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------


async def _run_polling(bot: Bot, dp: Dispatcher, *, name: str, **kwargs: Any) -> None:
    """Run a single bot's polling loop with structured logging."""
    logger.info("polling_start", bot=name)
    try:
        await dp.start_polling(bot, **kwargs)
    except asyncio.CancelledError:
        logger.info("polling_cancelled", bot=name)
        raise
    except Exception:
        # Raised on, not swallowed: a poller that died must end the process
        # so the container restarts, rather than leave it running deaf.
        logger.exception("polling_error", bot=name)
        raise
    finally:
        await bot.session.close()
        logger.info("polling_stopped", bot=name)


async def main() -> None:
    """Application entry point."""
    logger.info("starting", environment=settings.environment)

    # First, so that a failure anywhere in the process reaches the report chat.
    close_alerts = await _start_alerts()
    try:
        await _serve()
    finally:
        await close_alerts()
        logger.info("stopped")


async def _serve() -> None:
    """The bot, its poller and the services beside it, until the poller ends."""
    session_maker = get_session_maker()

    main_bot, main_dp = _setup_main_bot(session_maker)
    setup_container(session_maker, main_bot)

    tasks: list[Coroutine[Any, Any, None]] = []

    # Always, not only for the retired bots: the poller's first act is the same
    # getMe, unretried, and Bot.me() caches what this one got.
    main_username = await konnekt_username(main_bot)

    from app.presentation.telegram.moved import build_moved_bots

    if moved := build_moved_bots(session_maker):
        for moved_bot, moved_dp in moved:
            # The bot id is the token's public half: enough to tell them apart in the logs.
            name = f"moved:{moved_bot.id}"
            tasks.append(
                # Contained, each on its own: a revoked retired token must not
                # crash-loop moderation or silence the other retired bots.
                _contained(
                    # The main bot owns SIGTERM: aiogram replaces the handler on each start_polling,
                    # and taking it here would leave the main bot without a shutdown path.
                    _run_polling(
                        moved_bot,
                        moved_dp,
                        name=name,
                        handle_signals=False,
                        allowed_updates=["message"],
                        konnekt_username=main_username,
                    ),
                    name=name,
                )
            )

    from app.presentation.telegram.ads import build_ads_bot

    if ads := build_ads_bot(session_maker):
        ads_bot, ads_dp = ads
        # Contained and without signals, as the retired bots above: a revoked
        # token must not take moderation down, and SIGTERM is the main bot's.
        tasks.append(
            _contained(
                _run_polling(
                    ads_bot,
                    ads_dp,
                    name="ads",
                    handle_signals=False,
                    # my_chat_member: a person blocking or unblocking the desk.
                    allowed_updates=["message", "my_chat_member"],
                ),
                name="ads",
            )
        )

    # Declines join captchas nobody answered, including those a restart left open.
    from app.captcha.service import run_sweep as run_captcha_sweep

    tasks.append(run_captcha_sweep(session_maker, main_bot))

    # What people wrote is kept half a year (#174).
    from app.moderation.history_service import run_history_retention

    tasks.append(run_history_retention(session_maker))

    # Member counts are recorded here because this is the process holding a
    # long-lived bot. Nothing about it is conditional any more: the loop asks
    # Telegram over the bot token, which every deployment has by definition.
    from app.chats.snapshots import run_snapshot_loop

    tasks.append(run_snapshot_loop(session_maker=session_maker, bot=main_bot))

    # The invite link of every listed private chat: adopted at startup, then
    # checked and replaced when Telegram says it no longer works.
    from app.chats.invite_links import run_sync_loop as run_invite_link_sync

    tasks.append(run_invite_link_sync(session_maker=session_maker, bot=main_bot))

    # The faculties' chats a university chat pins, in the chats it was approved for.
    from app.chats.faculty_list import run_sync_loop as run_faculty_list_sync

    tasks.append(run_faculty_list_sync(session_maker=session_maker, bot=main_bot))

    # What the bot may do in each chat, asked again for any chat no update has confirmed lately.
    from app.chats.bot_rights import run_check_loop as run_bot_rights_check

    tasks.append(run_bot_rights_check(session_maker=session_maker, bot=main_bot))

    # A stalled poller ends the process, so the container restarts it.
    tasks.append(heartbeat.watch())

    # What Prometheus reads: the scrape (returns at once without a secret) and
    # the queue gauges it cannot compute at scrape time.
    tasks.append(_contained(run_metrics_server(), name="metrics"))
    tasks.append(run_queue_depths(session_maker))

    polling = _run_polling(
        main_bot,
        main_dp,
        name="main",
        # Edits too: a message posted clean and edited into an ad went unseen.
        # my_chat_member: in a private chat, the person blocking or unblocking the bot.
        allowed_updates=[
            "message",
            "edited_message",
            "callback_query",
            "chat_member",
            "my_chat_member",
            "chat_join_request",
        ],
    )
    try:
        await _supervise(polling, tasks)
    finally:
        try:
            await close_db()
        except Exception as e:
            logger.error("close_db_failed", error=str(e), exc_info=True)


async def _start_alerts() -> Callable[[], Awaitable[None]]:
    """Send this process's errors to the report chat, until the returned closer runs.

    Outside the supervised tasks and on a session of its own: the alert that
    matters most is the one logged as the poller dies, and by then the
    services are being cancelled and the main bot's session closed.
    """
    alert_bot = Bot(token=settings.telegram.token)
    report_chat = settings.admin.default_report_chat_id
    handler = AlertHandler(process="bot")
    handler.start(lambda text: alert_bot.send_message(report_chat, text, parse_mode=None))

    async def close() -> None:
        await handler.stop()
        await alert_bot.session.close()

    return close


async def _contained(service: Coroutine[Any, Any, None], *, name: str) -> None:
    """Run a service whose failure should be logged rather than end the process."""
    try:
        await service
    except Exception:
        logger.exception("service_failed", service=name)


async def _supervise(polling: Coroutine[Any, Any, None], services: list[Coroutine[Any, Any, None]]) -> None:
    """Run the services for as long as the main poller runs, and no longer.

    The poller ending, by SIGTERM or by failing, ends the process: waiting for
    every task kept it alive after a failed start, deaf and immune to SIGTERM,
    and made every deploy end in a kill. A service that returns is simply done
    (metrics return at once without their secret); one that raises takes the
    process down with it, so a restart brings it back.
    """
    main = asyncio.ensure_future(polling)
    running = {asyncio.ensure_future(service) for service in services}
    try:
        while True:
            done, running = await asyncio.wait({main, *running}, return_when=asyncio.FIRST_COMPLETED)
            running.discard(main)
            if main in done:
                main.result()
                return
            for task in done:
                task.result()
    finally:
        for task in (main, *running):
            task.cancel()
        await asyncio.gather(main, *running, return_exceptions=True)


def run_bot() -> None:
    """Run the bot."""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("stopped_by_user")
    except Exception as e:
        logger.error("unexpected_error", error=str(e), exc_info=True)
        raise


if __name__ == "__main__":
    run_bot()
