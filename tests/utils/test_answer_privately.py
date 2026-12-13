"""A word for one member is shown to that member alone, and goes after a while.

Telegram's ephemeral messages: the rest of the chat never sees a refusal or a
hint meant for the person who typed the command. Where there is nobody to show
it to, or Telegram refuses, the old way: in the chat, deleted after a while.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from app.presentation.telegram.utils import other

pytestmark = pytest.mark.asyncio

AUTHOR = 555
CHAT = -1001370017010


def _message(
    *, user_id: int | None = AUTHOR, is_bot: bool = False, sender_chat: bool = False, chat_type: str = "supergroup"
) -> MagicMock:
    msg = MagicMock(spec=types.Message)
    msg.chat = MagicMock(spec=types.Chat)
    msg.chat.id = CHAT
    msg.chat.type = chat_type
    if user_id is None:
        msg.from_user = None
    else:
        msg.from_user = MagicMock(spec=types.User)
        msg.from_user.id = user_id
        msg.from_user.is_bot = is_bot
    msg.sender_chat = MagicMock(spec=types.Chat) if sender_chat else None
    sent = MagicMock(spec=types.Message)
    sent.ephemeral_message_id = 42
    sent.delete = AsyncMock()
    msg.answer = AsyncMock(return_value=sent)
    msg.bot = MagicMock()
    msg.bot.delete_ephemeral_message = AsyncMock()
    return msg


def _refused(error: type[TelegramBadRequest | TelegramForbiddenError]) -> Exception:
    return error(method=SendMessage(chat_id=CHAT, text="x"), message="refused")


async def test_only_the_author_is_shown_it() -> None:
    msg = _message()

    await other.answer_privately(msg, "Это не сообщение пользователя.", 10)

    msg.answer.assert_awaited_once()
    params = msg.answer.await_args.kwargs["ephemeral_message_parameters"]
    assert params.receiver_user_id == AUTHOR


async def test_extra_arguments_reach_telegram() -> None:
    msg = _message()

    await other.answer_privately(msg, "text", 10, disable_web_page_preview=True)

    assert msg.answer.await_args.kwargs["disable_web_page_preview"] is True


async def test_it_is_deleted_after_the_delay() -> None:
    msg = _message()

    await other.answer_privately(msg, "text", 0)
    await asyncio.sleep(0.01)

    msg.bot.delete_ephemeral_message.assert_awaited_once_with(
        chat_id=CHAT, receiver_user_id=AUTHOR, ephemeral_message_id=42
    )
    assert not other._pending_deletions


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"sender_chat": True}, id="anonymous admin or channel"),
        pytest.param({"user_id": None}, id="no sender"),
        pytest.param({"is_bot": True}, id="a bot"),
        pytest.param({"chat_type": "private"}, id="a private chat"),
    ],
)
async def test_with_nobody_to_hide_it_from_it_is_said_in_the_chat_for_a_while(kwargs: dict) -> None:
    msg = _message(**kwargs)

    await other.answer_privately(msg, "text", 0)
    await asyncio.sleep(0.01)

    assert "ephemeral_message_parameters" not in msg.answer.await_args.kwargs
    msg.answer.return_value.delete.assert_awaited_once()


async def test_when_telegram_refuses_the_ephemeral_one_it_is_said_in_the_chat() -> None:
    msg = _message()
    public = MagicMock(spec=types.Message)
    public.delete = AsyncMock()
    msg.answer.side_effect = [_refused(TelegramBadRequest), public]

    await other.answer_privately(msg, "text", 0)
    await asyncio.sleep(0.01)

    assert msg.answer.await_count == 2
    assert "ephemeral_message_parameters" not in msg.answer.await_args_list[1].kwargs
    public.delete.assert_awaited_once()


async def test_a_forbidden_ephemeral_one_is_said_in_the_chat() -> None:
    """Not an administrator: Telegram refuses the unprompted ephemeral message, not the public one."""
    msg = _message()
    public = MagicMock(spec=types.Message)
    public.delete = AsyncMock()
    msg.answer.side_effect = [_refused(TelegramForbiddenError), public]

    await other.answer_privately(msg, "text", 0)
    await asyncio.sleep(0.01)

    assert msg.answer.await_count == 2
    public.delete.assert_awaited_once()


async def test_a_bot_that_cannot_write_at_all_raises() -> None:
    msg = _message()
    msg.answer.side_effect = [_refused(TelegramForbiddenError), _refused(TelegramForbiddenError)]

    with pytest.raises(TelegramForbiddenError):
        await other.answer_privately(msg, "text", 0)


async def test_flood_control_is_not_retried_in_public() -> None:
    msg = _message()
    msg.answer.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=CHAT, text="x"), message="wait", retry_after=5
    )

    with pytest.raises(TelegramRetryAfter):
        await other.answer_privately(msg, "text", 0)

    msg.answer.assert_awaited_once()


async def test_an_answer_that_came_back_without_an_ephemeral_id_is_deleted_as_public() -> None:
    msg = _message()
    msg.answer.return_value.ephemeral_message_id = None

    await other.answer_privately(msg, "text", 0)
    await asyncio.sleep(0.01)

    msg.answer.return_value.delete.assert_awaited_once()
    msg.bot.delete_ephemeral_message.assert_not_awaited()
