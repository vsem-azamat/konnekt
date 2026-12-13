import asyncio
import contextlib
import datetime
import re
from collections.abc import Awaitable, Callable
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("telegram.other")


async def _delete_later(seconds: int, delete: Callable[[], Awaitable[Any]]) -> None:
    """Delete something after a delay (background task)."""
    await asyncio.sleep(seconds)
    with contextlib.suppress(Exception):
        await delete()


# The event loop keeps only weak references to tasks; one nobody holds can be
# collected before it runs, and the message then stays.
_pending_deletions: set[asyncio.Task[None]] = set()


def sleep_and_delete(message: types.Message, seconds: int = 60) -> None:
    """Schedule a message for deletion after a delay (non-blocking)."""
    _schedule(seconds, message.delete)


def _schedule(seconds: int, delete: Callable[[], Awaitable[Any]]) -> None:
    task = asyncio.create_task(_delete_later(seconds, delete))
    _pending_deletions.add(task)
    task.add_done_callback(_pending_deletions.discard)


async def answer_privately(message: types.Message, text: str, seconds: int = 60, **kwargs: Any) -> None:
    """Answer the person who wrote `message`, and only them; gone after `seconds`.

    An ephemeral message, so the rest of the chat never sees a refusal or a
    hint meant for one member (Azamat, 13693). Said in the chat instead, and
    deleted the same way, in a private chat (nobody else to hide it from), when
    there is no person to show it to — an anonymous admin or a channel writes
    as a chat — or when Telegram will not send it: an unprompted ephemeral
    message needs the bot to be an administrator of the chat, and Telegram does
    not say which error it gives when it is not. If the bot cannot write here
    at all, the public answer raises what Telegram said.
    """
    user = message.from_user
    bot = message.bot
    in_group = message.chat.type in ("group", "supergroup")
    if in_group and user is not None and not user.is_bot and message.sender_chat is None and bot is not None:
        try:
            sent = await message.answer(
                text,
                ephemeral_message_parameters=types.EphemeralMessageParameters(receiver_user_id=user.id),
                **kwargs,
            )
        except (TelegramBadRequest, TelegramForbiddenError) as err:
            logger.info(
                "ephemeral_answer_refused", chat_id=message.chat.id, error=str(err), error_type=type(err).__name__
            )
        else:
            # Counted against the refusals above: Azamat chose to try this in production (13693).
            logger.info("ephemeral_answer_sent", chat_id=message.chat.id)
            if (ephemeral_id := sent.ephemeral_message_id) is None:
                # Not ephemeral after all, whatever Telegram made of it: delete it as a public one.
                sleep_and_delete(sent, seconds)
            else:
                chat_id, user_id = message.chat.id, user.id
                _schedule(
                    seconds,
                    lambda: bot.delete_ephemeral_message(
                        chat_id=chat_id, receiver_user_id=user_id, ephemeral_message_id=ephemeral_id
                    ),
                )
            return
    sleep_and_delete(await message.answer(text, **kwargs), seconds)


def get_user_mention(user: types.User) -> str:
    """Return mention markup for a user."""
    return user.mention_html()


_MUTE_COMMAND = re.compile(r"[!/]mute(?:@\w+)?(?:\s+(?P<time>\d+)\s*(?P<unit>[mhdw])?)?", re.IGNORECASE)


# Telegram reads an until_date more than 366 days away as forever.
MAX_MUTE = datetime.timedelta(days=366)


class MuteDuration:
    def __init__(self, until_date: datetime.datetime, time: int, unit: str):
        self.until_date = until_date
        self.time = time
        self.unit = unit

    def formatted_until_date(self) -> str:
        return self.until_date.strftime("%Y-%m-%d %H:%M:%S")


def calculate_mute_duration(message: str) -> MuteDuration:
    """Parse a `!mute` command into how long the mute lasts.

    The whole text must match: a typo used to become five minutes, and a zero
    became an until_date Telegram reads as forever, as is anything past 366 days.
    """
    parsed = _MUTE_COMMAND.fullmatch(message.strip())
    if not parsed:
        raise ValueError(f"Invalid mute command format: {message!r}")

    time = int(parsed.group("time") or 5)
    if time < 1:
        raise ValueError(f"Mute duration must be at least 1: {message!r}")
    unit = (parsed.group("unit") or "m").lower()

    # Define time units and calculate the duration
    units = {
        "m": datetime.timedelta(minutes=time),
        "h": datetime.timedelta(hours=time),
        "d": datetime.timedelta(days=time),
        "w": datetime.timedelta(weeks=time),
    }
    timedelta = units[unit]
    if timedelta > MAX_MUTE:
        raise ValueError(f"Mute duration over 366 days would be permanent: {message!r}")
    local_tz = ZoneInfo(settings.timezone)
    until_date = datetime.datetime.now(datetime.UTC).astimezone(local_tz) + timedelta

    return MuteDuration(until_date, time, unit)
