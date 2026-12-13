import json

from aiogram import Router, types
from aiogram.filters import Command

from app.core.text import escape_html
from app.presentation.telegram.utils import other

router = Router()


@router.message(Command("json", prefix="!/"))
async def json_message(message: types.Message) -> None:
    json_text = json.dumps(message.model_dump(exclude_none=True), indent=4)
    text = f"<pre>{escape_html(json_text)}</pre>"
    await other.answer_privately(message, text, 30)
    await message.delete()
