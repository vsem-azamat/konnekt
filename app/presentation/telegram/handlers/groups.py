"""`/report` — the one thing an ordinary member can ask the bot to do."""

from aiogram import Bot, Router, types
from aiogram.filters import Command

from app.moderation import report as report_services
from app.presentation.telegram.handlers.moderation._common import replied_message
from app.presentation.telegram.utils import other
from app.presentation.telegram.utils.throttle import Throttle

groups_router = Router()


# One report per member per chat per minute.
_reports = Throttle(60)


def forget_reports() -> None:
    _reports.clear()


@groups_router.message(Command("report", prefix="!/"))
async def report_user(message: types.Message, bot: Bot) -> None:
    """Forward a message to the moderators.

    Both prefixes reach here. `/report` used to land in a different handler
    than `!report`, in another file, so the same complaint produced a different
    summary depending on which key the member happened to press — and `/spam`
    was a third name for it, one character away from the command that bans
    somebody out of every chat.
    """
    reported = replied_message(message)
    if reported is None:
        await other.answer_privately(message, "Ответьте этой командой на сообщение, чтобы на него пожаловаться.", 10)
        await message.delete()
        return

    if not reported.from_user:
        await other.answer_privately(message, "Это не сообщение пользователя.", 10)
        await message.delete()
        return

    if not message.from_user:
        return

    if not _reports.allow((message.from_user.id, message.chat.id)):
        # Each report is a message to a super admin, and the command is deleted,
        # so a flood would be seen by nobody but them.
        await message.delete()
        await other.answer_privately(message, "Жалоба уже отправлена. Следующую можно через минуту.", 10)
        return

    await report_services.report_to_moderators(
        bot,
        message.from_user,
        reported.from_user,
        reported,
    )
    await other.answer_privately(message, "Спасибо! Жалоба отправлена, мы разберёмся.", 10)
    await message.delete()
