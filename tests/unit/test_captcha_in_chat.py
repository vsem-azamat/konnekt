"""The captcha asked in the chat: let in muted, named in a card, asked in a private message.

A chat with `captcha_in_chat` approves the request at once, but only after
muting the applicant, and names them in the chat, where a mention notifies.
The card's button opens the bot, which may then write to them any time.
Passed, they may write and are greeted; out of tries or time, removed.
"""

import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import RestrictChatMember
from aiogram.types import (
    Chat,
    ChatJoinRequest,
    ChatMemberBanned,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberRestricted,
    ChatMemberUpdated,
    ChatPermissions,
    User,
)
from app.captcha import in_chat, service
from app.captcha.challenge import CaptchaPick
from app.chats import welcome
from app.core.config import settings
from app.core.time import utc_now
from app.db.models import Chat as DbChat
from app.db.models import JoinCaptcha, WelcomeGreeting
from app.moderation.mute_permissions import UNMUTED
from app.presentation.telegram.handlers import events
from app.presentation.telegram.handlers.captcha import captcha_pick, captcha_start
from app.presentation.telegram.handlers.events import join_requested, user_joined, user_left, user_unmuted
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.unit

CHAT_ID = -1001370017010
BOT_ID = 1
BOT_USERNAME = "konnekt_test_bot"
CARD_URL = f"https://t.me/{BOT_USERNAME}?start=captcha"
BATCH = datetime.timedelta(seconds=settings.captcha.card_batch_seconds)
NAMES = {4242: "Marek", 4343: "Tereza", 4444: "Jakub"}


def _user(user_id: int) -> User:
    return User(id=user_id, is_bot=False, first_name=NAMES.get(user_id, "Anna"))


def _request(user_id: int = 4242) -> ChatJoinRequest:
    return ChatJoinRequest(
        chat=Chat(id=CHAT_ID, type="supergroup", title="ČVUT FIT"),
        from_user=_user(user_id),
        user_chat_id=user_id,
        date=datetime.datetime.now(datetime.UTC),
    )


def _muted(user_id: int, *, is_member: bool = True) -> ChatMemberRestricted:
    return ChatMemberRestricted.model_validate(
        {
            "user": _user(user_id),
            "status": ChatMemberStatus.RESTRICTED,
            "is_member": is_member,
            "until_date": datetime.datetime.fromtimestamp(0, datetime.UTC),
            **dict.fromkeys(ChatPermissions.model_fields, False),
        }
    )


_NEVER = datetime.datetime.fromtimestamp(0, datetime.UTC)


def _update(user_id: int, old, new, *, by: int | None = None) -> ChatMemberUpdated:
    return ChatMemberUpdated(
        chat=Chat(id=CHAT_ID, type="supergroup", title="ČVUT FIT"),
        from_user=User(id=by or user_id, is_bot=False, first_name="Someone"),
        date=datetime.datetime.now(datetime.UTC),
        old_chat_member=old,
        new_chat_member=new,
    )


async def _seed(session: AsyncSession, **kwargs) -> DbChat:
    chat = DbChat(
        id=CHAT_ID,
        title="ČVUT FIT",
        resource_status=DbChat.STATUS_APPROVED,
        join_mode=DbChat.JOIN_CAPTCHA,
        captcha_in_chat=True,
        **kwargs,
    )
    session.add(chat)
    await session.commit()
    return chat


@pytest.fixture(autouse=True)
def _no_intro_media(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings.telegram, "intro_video", "")
    monkeypatch.setattr(settings.telegram, "intro_video_cover", "")
    welcome.forget()
    in_chat._not_before.clear()


@pytest.fixture
def calls() -> list[str]:
    return []


@pytest.fixture
def invites_refused() -> bool:
    """Where Telegram refuses the newcomer's own invitation, the card names them at once: the card's tests run there."""
    return True


@pytest.fixture
def bot(calls: list[str], invites_refused: bool) -> MagicMock:
    tg_bot = MagicMock()
    tg_bot.id = BOT_ID
    tg_bot.me = AsyncMock(return_value=User(id=BOT_ID, is_bot=True, first_name="Konnekt", username=BOT_USERNAME))
    ids = iter(range(100, 1000))

    def record(name: str, result=None):
        async def call(*_, **kwargs):
            calls.append(name)
            return result() if callable(result) else result

        return AsyncMock(side_effect=call)

    tg_bot.restrict_chat_member = record("restrict")
    tg_bot.approve_chat_join_request = record("approve")
    tg_bot.decline_chat_join_request = record("decline")
    send = record("send", lambda: MagicMock(message_id=next(ids)))

    async def send_message(*args, **kwargs):
        if kwargs.get("ephemeral_message_parameters") is not None:
            calls.append("invite")
            if invites_refused:
                raise TelegramBadRequest(method=MagicMock(), message="Bad Request: ephemeral messages are unavailable")
            return MagicMock(message_id=0, ephemeral_message_id=next(ids))
        return await send(*args, **kwargs)

    tg_bot.send_message = AsyncMock(side_effect=send_message)
    tg_bot.send_video = record("send_video", lambda: MagicMock(message_id=next(ids)))
    tg_bot.edit_message_text = record("edit")
    tg_bot.delete_message = record("delete")
    tg_bot.ban_chat_member = record("ban")
    tg_bot.unban_chat_member = record("unban")

    async def member(*, chat_id: int, user_id: int):
        return MagicMock(user=_user(user_id))

    tg_bot.get_chat_member = AsyncMock(side_effect=member)
    return tg_bot


def _sent(bot, chat_id: int) -> list[dict]:
    """What everyone in `chat_id` sees: not the invitations only the newcomer does."""
    return [
        c.kwargs
        for c in bot.send_message.await_args_list
        if c.kwargs["chat_id"] == chat_id and c.kwargs.get("ephemeral_message_parameters") is None
    ]


def _invites(bot) -> list[dict]:
    return [c.kwargs for c in bot.send_message.await_args_list if c.kwargs.get("ephemeral_message_parameters")]


async def _rows(session: AsyncSession) -> list[JoinCaptcha]:
    session.expire_all()
    return list((await session.scalars(select(JoinCaptcha).order_by(JoinCaptcha.id))).all())


async def _let_in(session: AsyncSession, bot, user_id: int = 4242) -> JoinCaptcha:
    await join_requested(_request(user_id), bot, session)
    return next(r for r in await _rows(session) if r.user_id == user_id)


async def _ask(session: AsyncSession, bot, user_id: int = 4242) -> dict:
    message = MagicMock(from_user=_user(user_id))
    await captcha_start(message, bot, session)
    return _sent(bot, user_id)[-1]


def _right(row: JoinCaptcha) -> int:
    return row.options.index(row.answer)


def _wrong(row: JoinCaptcha) -> int:
    return next(i for i, emoji in enumerate(row.options) if emoji != row.answer)


# --- let in muted ------------------------------------------------------------


async def test_the_applicant_is_muted_before_the_request_is_approved(session: AsyncSession, bot, calls) -> None:
    await _seed(session)

    row = await _let_in(session, bot)

    assert calls[:3] == ["restrict", "approve", "invite"]
    permissions = bot.restrict_chat_member.await_args.kwargs["permissions"]
    assert not any(permissions.model_dump(exclude_none=True).values())
    assert row.in_chat
    assert row.status == JoinCaptcha.STATUS_PENDING
    # Nothing in a private message: the request's five minutes are not what this waits on.
    assert _sent(bot, 4242) == []


async def test_a_card_in_the_chat_names_them_with_a_mention_and_a_button(session: AsyncSession, bot) -> None:
    await _seed(session)

    row = await _let_in(session, bot)

    [card] = _sent(bot, CHAT_ID)
    assert card["text"] == (
        '👋 <a href="tg://user?id=4242">Marek</a>, чтобы писать в чат, нажми «Пройти капчу»: '
        "бот задаст один вопрос в личке.\n\n⏱ На это 2 часа, потом бот уберёт из чата."
    )
    [[button]] = card["reply_markup"].inline_keyboard
    assert (button.text, button.url) == ("Пройти капчу", CARD_URL)
    assert row.card_message_id is not None
    assert row.announced_at is not None


async def test_in_the_chat_they_have_two_hours_not_the_day_a_request_waits(session: AsyncSession, bot) -> None:
    await _seed(session)

    row = await _let_in(session, bot)

    # Muted in the chat and named on a card the whole time: a day of that is a day of a stale card.
    assert row.expires_at - row.created_at == datetime.timedelta(hours=2)


async def test_without_the_right_to_mute_the_request_waits_for_the_admins(session: AsyncSession, bot) -> None:
    await _seed(session)
    bot.restrict_chat_member.side_effect = TelegramBadRequest(
        method=MagicMock(spec=RestrictChatMember), message="Bad Request: not enough rights"
    )

    row = await _let_in(session, bot)

    bot.approve_chat_join_request.assert_not_awaited()
    assert row.status == JoinCaptcha.STATUS_UNDELIVERED
    assert _sent(bot, CHAT_ID) == []
    [report] = _sent(bot, settings.admin.default_report_chat_id)
    assert "Проверьте права бота" in report["text"]


async def test_the_dm_captcha_stays_for_chats_without_the_switch(session: AsyncSession, bot) -> None:
    await _seed(session)
    chat = await session.get(DbChat, CHAT_ID)
    assert chat is not None
    chat.captcha_in_chat = False
    await session.commit()

    row = await _let_in(session, bot)

    assert not row.in_chat
    bot.restrict_chat_member.assert_not_awaited()
    bot.approve_chat_join_request.assert_not_awaited()
    assert len(_sent(bot, 4242)) == 1
    assert row.expires_at - row.created_at == datetime.timedelta(minutes=settings.captcha.answer_minutes)


# --- the invitation only the newcomer sees -----------------------------------

GRACE = datetime.timedelta(seconds=settings.captcha.invite_grace_seconds)


@pytest.mark.parametrize("invites_refused", [False])
async def test_the_newcomer_is_invited_where_only_they_see_it_and_the_room_sees_nothing(
    session: AsyncSession, bot
) -> None:
    await _seed(session)

    row = await _let_in(session, bot)

    [invite] = _invites(bot)
    assert invite["chat_id"] == CHAT_ID
    assert invite["ephemeral_message_parameters"].receiver_user_id == 4242
    assert invite["text"] == (
        "👋 Чтобы писать в чат, нажми «Пройти капчу»: бот задаст один вопрос в личке.\n\n"
        "⏱ На это 2 часа, потом бот уберёт из чата."
    )
    [[button]] = invite["reply_markup"].inline_keyboard
    assert (button.text, button.url) == ("Пройти капчу", CARD_URL)
    # The question still comes in a private message, which is what lets the bot write to them later.
    assert _sent(bot, CHAT_ID) == []
    assert _sent(bot, 4242) == []
    assert row.invited_at is not None
    assert row.announced_at is None


@pytest.mark.parametrize("invites_refused", [False])
async def test_who_opened_the_bot_from_the_invitation_is_never_named_on_a_card(session: AsyncSession, bot) -> None:
    await _seed(session)
    await _let_in(session, bot)

    await _ask(session, bot)
    await in_chat.announce_due(bot, session, utc_now() + GRACE + BATCH)

    assert _sent(bot, CHAT_ID) == []


@pytest.mark.parametrize("invites_refused", [False])
async def test_who_has_not_opened_the_bot_after_the_grace_is_named_on_the_card(session: AsyncSession, bot) -> None:
    """Telegram does not promise an ephemeral message to somebody offline."""
    await _seed(session)
    await _let_in(session, bot)

    await in_chat.announce_due(bot, session, utc_now() + GRACE / 2)
    assert _sent(bot, CHAT_ID) == []

    await in_chat.announce_due(bot, session, utc_now() + GRACE + datetime.timedelta(seconds=1))

    [card] = _sent(bot, CHAT_ID)
    assert card["text"].startswith('👋 <a href="tg://user?id=4242">Marek</a>, чтобы писать в чат')


@pytest.mark.parametrize("invites_refused", [False])
async def test_a_card_for_somebody_else_leaves_out_who_is_still_within_their_grace(session: AsyncSession, bot) -> None:
    await _seed(session)
    marek = await _let_in(session, bot, 4242)
    marek.invited_at = None  # as if Telegram had refused his
    await session.commit()
    await _let_in(session, bot, 4343)

    await in_chat.announce(bot, session, CHAT_ID, utc_now())

    [card] = _sent(bot, CHAT_ID)
    assert "Marek" in card["text"]
    assert "Tereza" not in card["text"]
    tereza = next(r for r in await _rows(session) if r.user_id == 4343)
    assert tereza.card_message_id is None


@pytest.mark.parametrize("invites_refused", [False])
async def test_a_card_put_up_for_another_newcomer_leaves_out_who_opened_the_bot(session: AsyncSession, bot) -> None:
    """The card a refused invitation puts up at once: not the sweep's path, which filters in SQL first."""
    await _seed(session)
    await _let_in(session, bot, 4242)
    await _ask(session, bot, 4242)
    later = utc_now() + GRACE + BATCH
    tereza = await _let_in(session, bot, 4343)
    tereza.invited_at = None  # as if Telegram had refused hers
    await session.commit()

    await in_chat.announce(bot, session, CHAT_ID, later)

    [card] = _sent(bot, CHAT_ID)
    assert "Tereza" in card["text"]
    assert "Marek" not in card["text"]


@pytest.mark.parametrize("invites_refused", [False])
async def test_no_card_names_a_newcomer_while_their_invitation_is_on_its_way(
    session: AsyncSession, bot, session_maker
) -> None:
    """The sweep, in its own session, may run while Telegram is still being asked."""
    await _seed(session)

    async def sweep_meanwhile(**_):
        async with session_maker() as other:
            await in_chat.announce_due(bot, other, utc_now())

    bot.approve_chat_join_request.side_effect = sweep_meanwhile

    await _let_in(session, bot)

    assert len(_invites(bot)) == 1
    assert _sent(bot, CHAT_ID) == []


def test_the_grace_must_end_before_the_time_to_answer() -> None:
    from app.core.config import CaptchaSettings

    with pytest.raises(ValueError, match="INVITE_GRACE"):
        CaptchaSettings(in_chat_answer_minutes=2, in_chat_remind_after_minutes=1, invite_grace_seconds=120)


async def test_a_refused_invitation_puts_up_the_card_at_once(session: AsyncSession, bot) -> None:
    await _seed(session)

    row = await _let_in(session, bot)

    assert len(_invites(bot)) == 1
    assert row.invited_at is None
    assert len(_sent(bot, CHAT_ID)) == 1


# --- the card: one per window ------------------------------------------------


async def test_joiners_within_the_window_wait_for_the_next_card(session: AsyncSession, bot) -> None:
    await _seed(session)
    await _let_in(session, bot, 4242)

    await _let_in(session, bot, 4343)
    await _let_in(session, bot, 4444)

    assert len(_sent(bot, CHAT_ID)) == 1
    waiting = [r for r in await _rows(session) if r.announced_at is None]
    assert [r.user_id for r in waiting] == [4343, 4444]


async def test_the_next_card_mentions_the_new_and_carries_the_rest_without_a_ping(session: AsyncSession, bot) -> None:
    await _seed(session)
    first_card = (await _let_in(session, bot, 4242)).card_message_id
    await _let_in(session, bot, 4343)
    await _let_in(session, bot, 4444)

    await in_chat.announce_due(bot, session, utc_now() + BATCH)

    cards = _sent(bot, CHAT_ID)
    assert len(cards) == 2
    assert cards[1]["text"].startswith(
        '👋 Marek, <a href="tg://user?id=4343">Tereza</a>, <a href="tg://user?id=4444">Jakub</a>, '
        "чтобы писать в чат, нажмите «Пройти капчу»: бот задаст каждому один вопрос в личке."
    )
    bot.delete_message.assert_awaited_once_with(chat_id=CHAT_ID, message_id=first_card)
    rows = await _rows(session)
    assert len({r.card_message_id for r in rows}) == 1


async def test_the_card_gives_the_time_of_those_it_mentions(session: AsyncSession, bot) -> None:
    await _seed(session)
    marek = await _let_in(session, bot, 4242)
    tereza = await _let_in(session, bot, 4343)
    now = utc_now() + BATCH
    marek.expires_at = now + datetime.timedelta(minutes=3)
    tereza.expires_at = now + datetime.timedelta(minutes=100)
    await session.commit()

    await in_chat.announce_due(bot, session, now)

    # The mention is what Tereza reads, and her two hours are hers; Marek was told his own.
    card = _sent(bot, CHAT_ID)[-1]["text"]
    assert card.startswith('👋 Marek, <a href="tg://user?id=4343">Tereza</a>,')
    assert card.endswith("⏱ На это 1 час 40 минут, потом бот уберёт из чата.")


async def test_an_edited_card_gives_the_time_of_those_it_still_mentions(session: AsyncSession, bot) -> None:
    await _seed(session)
    await _let_in(session, bot, 4242)
    await _let_in(session, bot, 4343)
    await _let_in(session, bot, 4444)
    now = utc_now() + BATCH
    await in_chat.announce_due(bot, session, now)
    marek, tereza, jakub = await _rows(session)
    marek.expires_at = now + datetime.timedelta(minutes=3)
    tereza.expires_at = now + datetime.timedelta(minutes=100)
    jakub.expires_at = now + datetime.timedelta(minutes=110)
    await session.commit()

    def last_card() -> str:
        return [c.kwargs for c in bot.edit_message_text.await_args_list if c.kwargs["chat_id"] == CHAT_ID][-1]["text"]

    await _ask(session, bot, 4444)
    await service.answer(bot, session, challenge_id=jakub.id, user_id=4444, pick=_right(jakub), now=now)
    # Marek, carried by name, runs out first; Tereza is the one the card notified.
    assert last_card().endswith("⏱ На это 1 час 40 минут, потом бот уберёт из чата.")

    await _ask(session, bot, 4343)
    await service.answer(bot, session, challenge_id=tereza.id, user_id=4343, pick=_right(tereza), now=now)
    # Nobody it mentions is left: the time is Marek's.
    assert last_card().endswith("⏱ На это 3 минуты, потом бот уберёт из чата.")


def test_the_time_on_a_card_rounds_up_and_is_never_nothing() -> None:
    now = utc_now()
    row = MagicMock(spec=JoinCaptcha, expires_at=now + datetime.timedelta(minutes=119, seconds=30))
    overdue = MagicMock(spec=JoinCaptcha, expires_at=now - datetime.timedelta(seconds=5))

    assert in_chat._minutes_left([row], now) == 120
    assert in_chat._minutes_left([overdue], now) == 1


async def test_ten_names_still_make_one_card(session: AsyncSession, bot) -> None:
    await _seed(session)
    for user_id in range(5000, 5010):
        await _let_in(session, bot, user_id)
    await in_chat.announce_due(bot, session, utc_now() + BATCH)

    last = _sent(bot, CHAT_ID)[-1]
    assert last["text"].count("tg://user?id=") == 9
    assert last["reply_markup"].inline_keyboard[0][0].url == CARD_URL


async def test_the_sweep_waits_out_the_window(session: AsyncSession, bot) -> None:
    await _seed(session)
    await _let_in(session, bot, 4242)
    await _let_in(session, bot, 4343)

    await in_chat.announce_due(bot, session, utc_now())

    assert len(_sent(bot, CHAT_ID)) == 1


# --- the private message ------------------------------------------------------


async def test_the_cards_button_brings_the_question_to_a_private_message(session: AsyncSession, bot) -> None:
    await _seed(session)
    row = await _let_in(session, bot)

    asked = await _ask(session, bot)

    assert asked["chat_id"] == 4242
    assert asked["text"].startswith("🔐 Проверка для чата <b>ČVUT FIT</b>\n\nНажми на <b>")
    assert "и сможешь писать в чате." in asked["text"]
    [row] = await _rows(session)
    assert row.asked_at is not None
    assert row.message_id is not None


async def test_with_nothing_to_ask_the_button_is_a_plain_start(session: AsyncSession, bot) -> None:
    await _seed(session)

    with pytest.raises(SkipHandler):
        await captcha_start(MagicMock(from_user=_user(4242)), bot, session)


async def test_the_reminder_comes_after_the_five_minutes_a_request_allows(session: AsyncSession, bot) -> None:
    await _seed(session)
    await _let_in(session, bot)
    await _ask(session, bot)
    later = utc_now() + datetime.timedelta(minutes=settings.captcha.in_chat_remind_after_minutes, seconds=1)
    assert later - (await _rows(session))[0].created_at > datetime.timedelta(minutes=5)

    await service.remind(bot, session, now=later)

    assert _sent(bot, 4242)[-1]["text"].startswith("⏳ Ещё ")
    assert (await _rows(session))[0].reminded_at == later


async def test_no_reminder_before_they_open_the_bot(session: AsyncSession, bot) -> None:
    await _seed(session)
    await _let_in(session, bot)

    await service.remind(bot, session, now=utc_now() + datetime.timedelta(hours=1))

    assert _sent(bot, 4242) == []


# --- the answer ---------------------------------------------------------------


async def test_a_pass_unmutes_deletes_the_card_and_greets(session: AsyncSession, bot, calls) -> None:
    await _seed(session, is_welcome_enabled=True, time_delete=900)
    row = await _let_in(session, bot)
    await _ask(session, bot)
    calls.clear()

    outcome = await service.answer(bot, session, challenge_id=row.id, user_id=4242, pick=_right(row))

    assert outcome is service.Outcome.PASSED
    assert calls[0] == "restrict"
    permissions = bot.restrict_chat_member.await_args.kwargs["permissions"]
    assert all(permissions.model_dump(exclude_none=True).values())
    bot.delete_message.assert_awaited_once_with(chat_id=CHAT_ID, message_id=row.card_message_id)
    [greeting] = _sent(bot, CHAT_ID)[1:]
    assert "добро пожаловать" in greeting["text"]
    assert (await session.scalars(select(WelcomeGreeting))).first() is not None
    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_PASSED
    done = bot.edit_message_text.await_args_list[0].kwargs
    assert "✅ Готово, теперь можно писать в" in done["text"]
    [[button]] = done["reply_markup"].inline_keyboard
    assert button.url == f"https://t.me/{BOT_USERNAME}?startapp=captcha_passed"


async def test_a_pass_brings_konnekt_to_the_private_chat_they_opened(session: AsyncSession, bot) -> None:
    """They started the bot from the card, so the video may go even with nothing in the audience yet."""
    await _seed(session)
    row = await _let_in(session, bot)
    await _ask(session, bot)

    await service.answer(bot, session, challenge_id=row.id, user_id=4242, pick=_right(row))

    assert _sent(bot, 4242)[-1]["text"].startswith("👋 Это Konnekt")


async def test_a_pass_takes_one_name_off_a_shared_card(session: AsyncSession, bot) -> None:
    await _seed(session)
    marek = await _let_in(session, bot, 4242)
    await _let_in(session, bot, 4343)
    await in_chat.announce_due(bot, session, utc_now() + BATCH)
    [marek, _] = await _rows(session)
    await _ask(session, bot, 4242)
    bot.edit_message_text.reset_mock()

    await service.answer(bot, session, challenge_id=marek.id, user_id=4242, pick=_right(marek))

    edits = [c.kwargs for c in bot.edit_message_text.await_args_list if c.kwargs["chat_id"] == CHAT_ID]
    assert edits[-1]["text"].startswith('👋 <a href="tg://user?id=4343">Tereza</a>, чтобы писать в чат, нажми')
    bot.delete_message.assert_awaited_once()  # the first card only


async def test_two_wrong_taps_remove_them_with_their_messages(session: AsyncSession, bot, calls) -> None:
    await _seed(session)
    row = await _let_in(session, bot)
    await _ask(session, bot)

    for _ in range(2):
        outcome = await service.answer(bot, session, challenge_id=row.id, user_id=4242, pick=_wrong(row))

    assert outcome is service.Outcome.FAILED
    assert bot.ban_chat_member.await_args.kwargs["revoke_messages"] is True
    assert bot.unban_chat_member.await_args.kwargs["only_if_banned"] is True
    bot.decline_chat_join_request.assert_not_awaited()
    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_FAILED


async def test_out_of_time_they_are_removed(session: AsyncSession, bot) -> None:
    await _seed(session)
    row = await _let_in(session, bot)

    await service.expire_stale(bot, session, now=row.expires_at + datetime.timedelta(seconds=1))

    bot.ban_chat_member.assert_awaited_once()
    bot.decline_chat_join_request.assert_not_awaited()
    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_EXPIRED
    bot.delete_message.assert_awaited_once_with(chat_id=CHAT_ID, message_id=row.card_message_id)


async def test_a_chat_that_stops_checking_lets_its_muted_write(session: AsyncSession, bot) -> None:
    chat = await _seed(session)
    await _let_in(session, bot)
    chat.join_mode = DbChat.JOIN_ADMINS
    await session.commit()

    await service.expire_stale(bot, session)

    assert all(bot.restrict_chat_member.await_args.kwargs["permissions"].model_dump(exclude_none=True).values())
    bot.ban_chat_member.assert_not_awaited()
    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_GONE


async def test_a_card_that_could_not_go_up_is_tried_again_with_its_mentions(session: AsyncSession, bot) -> None:
    await _seed(session)
    bot.send_message.side_effect = TelegramBadRequest(method=MagicMock(), message="Bad Request: chat write forbidden")
    await _let_in(session, bot)
    [row] = await _rows(session)
    assert row.announced_at is None
    bot.send_message.side_effect = None
    bot.send_message.return_value = MagicMock(message_id=555)
    bot.send_message.reset_mock()

    # Not at every sweep: a window later.
    await in_chat.announce_due(bot, session, utc_now())
    bot.send_message.assert_not_awaited()
    await in_chat.announce_due(bot, session, utc_now() + BATCH)

    assert "tg://user?id=4242" in bot.send_message.await_args.kwargs["text"]


async def test_flood_control_on_a_card_is_waited_out(session: AsyncSession, bot) -> None:
    await _seed(session)
    bot.send_message.side_effect = TelegramRetryAfter(method=MagicMock(), message="Too Many Requests", retry_after=120)
    await _let_in(session, bot)
    bot.send_message.reset_mock()

    await in_chat.announce_due(bot, session, utc_now() + datetime.timedelta(seconds=90))

    bot.send_message.assert_not_awaited()


async def test_the_popup_speaks_of_the_chat_not_a_request(session: AsyncSession, bot) -> None:
    await _seed(session)
    row = await _let_in(session, bot)
    await _ask(session, bot)
    callback = MagicMock(from_user=_user(4242), answer=AsyncMock())

    for _ in range(2):
        await captcha_pick(callback, CaptchaPick(challenge_id=row.id, pick=_wrong(row)), bot, session)

    callback.answer.assert_awaited_with("Проверка не пройдена")


# --- membership updates -------------------------------------------------------


async def test_the_join_the_approval_makes_is_neither_greeted_nor_settled(session: AsyncSession, bot) -> None:
    await _seed(session, is_welcome_enabled=True)
    await _let_in(session, bot)
    sent_before = len(_sent(bot, CHAT_ID))

    left = ChatMemberLeft(user=_user(4242), status=ChatMemberStatus.LEFT)
    await user_joined(_update(4242, left, _muted(4242)), bot, session)

    assert len(_sent(bot, CHAT_ID)) == sent_before
    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_PENDING


async def test_leaving_closes_their_captcha_and_lifts_the_mute_telegram_keeps(session: AsyncSession, bot) -> None:
    await _seed(session)
    row = await _let_in(session, bot)
    card = row.card_message_id
    bot.restrict_chat_member.reset_mock()

    # Telegram's own shape for a muted member who leaves: still restricted, no longer a member.
    await user_left(_update(4242, _muted(4242), _muted(4242, is_member=False)), bot, session)

    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_GONE
    assert bot.restrict_chat_member.await_args.kwargs["permissions"] == UNMUTED
    bot.delete_message.assert_awaited_once_with(chat_id=CHAT_ID, message_id=card)


async def test_an_admins_ban_is_not_undone(session: AsyncSession, bot) -> None:
    await _seed(session)
    await _let_in(session, bot)
    bot.restrict_chat_member.reset_mock()

    banned = ChatMemberBanned(user=_user(4242), status=ChatMemberStatus.KICKED, until_date=_NEVER)
    await user_left(_update(4242, _muted(4242), banned, by=777), bot, session)

    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_GONE
    bot.restrict_chat_member.assert_not_awaited()


@pytest.mark.parametrize("by", [777, BOT_ID], ids=["by hand", "through the bot"])
async def test_an_admin_unmuting_them_settles_it(session: AsyncSession, bot, by: int) -> None:
    """`/unmute` acts as the bot: still an admin's decision."""
    await _seed(session)
    await _let_in(session, bot)

    member = ChatMemberMember(user=_user(4242), status=ChatMemberStatus.MEMBER)
    await user_unmuted(_update(4242, _muted(4242), member, by=by), bot, session)

    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_GONE
    await service.expire_stale(bot, session, now=row.expires_at + datetime.timedelta(seconds=1))
    bot.ban_chat_member.assert_not_awaited()


async def test_a_held_request_let_in_by_hand_is_settled(session: AsyncSession, bot) -> None:
    await _seed(session)
    session.add(
        JoinCaptcha(
            chat_id=CHAT_ID,
            user_id=4242,
            user_chat_id=4242,
            status=JoinCaptcha.STATUS_HELD,
            answer="🍕",
            options=["🍕"],
            attempts_left=2,
            created_at=utc_now(),
            expires_at=utc_now() + datetime.timedelta(days=1),
            in_chat=True,
        )
    )
    await session.commit()

    left = ChatMemberLeft(user=_user(4242), status=ChatMemberStatus.LEFT)
    member = ChatMemberMember(user=_user(4242), status=ChatMemberStatus.MEMBER)
    await user_joined(_update(4242, left, member, by=777), bot, session)

    [row] = await _rows(session)
    assert row.status == JoinCaptcha.STATUS_GONE


# Which handler each transition reaches, through the real filters: aiogram
# gives a chat_member update to the first that matches.
_TRANSITIONS = {
    "the mute before joining": (
        ChatMemberLeft(user=_user(1), status=ChatMemberStatus.LEFT),
        _muted(1, is_member=False),
        None,
    ),
    "the approval": (_muted(1, is_member=False), _muted(1), user_joined),
    "an unmute": (_muted(1), ChatMemberMember(user=_user(1), status=ChatMemberStatus.MEMBER), user_unmuted),
    "a removal": (
        _muted(1),
        ChatMemberBanned(user=_user(1), status=ChatMemberStatus.KICKED, until_date=_NEVER),
        user_left,
    ),
    "leaving muted": (_muted(1), _muted(1, is_member=False), user_left),
    "the unban after a removal": (
        ChatMemberBanned(user=_user(1), status=ChatMemberStatus.KICKED, until_date=_NEVER),
        ChatMemberLeft(user=_user(1), status=ChatMemberStatus.LEFT),
        None,
    ),
    "lifting the mute of one who left": (
        _muted(1, is_member=False),
        ChatMemberLeft(user=_user(1), status=ChatMemberStatus.LEFT),
        None,
    ),
}


@pytest.mark.parametrize("transition", _TRANSITIONS)
async def test_each_transition_reaches_one_handler(transition: str) -> None:
    old, new, expected = _TRANSITIONS[transition]
    update = _update(1, old, new)
    matched = [h.callback for h in events.router.chat_member.handlers if (await h.check(update))[0]]
    assert matched == ([expected] if expected else [])


async def test_a_leave_handled_late_leaves_the_next_request_alone(session: AsyncSession, bot) -> None:
    await _seed(session)
    await _let_in(session, bot)
    left_at = datetime.datetime.now(datetime.UTC)
    await user_left(_update(4242, _muted(4242), _muted(4242, is_member=False)), bot, session)
    await _let_in(session, bot)
    bot.restrict_chat_member.reset_mock()

    # The same leave again, as if its update had only now been handled.
    late = _update(4242, _muted(4242), _muted(4242, is_member=False)).model_copy(update={"date": left_at})
    await user_left(late, bot, session)

    assert [r.status for r in await _rows(session)] == [JoinCaptcha.STATUS_GONE, JoinCaptcha.STATUS_PENDING]
    bot.restrict_chat_member.assert_not_awaited()


async def test_a_refused_removal_is_not_called_one(session: AsyncSession, bot) -> None:
    await _seed(session)
    row = await _let_in(session, bot)
    await _ask(session, bot)
    bot.ban_chat_member.side_effect = TelegramBadRequest(method=MagicMock(), message="Bad Request: not enough rights")

    await service.expire_stale(bot, session, now=row.expires_at + datetime.timedelta(seconds=1))

    [told] = [c.kwargs["text"] for c in bot.edit_message_text.await_args_list if c.kwargs["chat_id"] == 4242]
    assert told == "Время на проверку в <b>ČVUT FIT</b> вышло: писать в чате пока нельзя, дальше решат админы чата."
    [report] = _sent(bot, settings.admin.default_report_chat_id)
    assert "остаётся в чате без права писать" in report["text"]
