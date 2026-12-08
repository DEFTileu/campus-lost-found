import hmac

from aiogram.types import Update
from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

router = APIRouter()
_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


@router.post("/telegram/webhook")
async def telegram_webhook(request: Request) -> dict[str, bool]:
    state = request.app.state
    expected = state.services.settings.telegram_webhook_secret
    actual = request.headers.get(_SECRET_HEADER, "")
    if not expected or not hmac.compare_digest(actual.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")
    try:
        update = Update.model_validate_json(await request.body(), context={"bot": state.bot})
    except ValidationError:
        raise HTTPException(status_code=400, detail="Invalid Telegram update") from None
    await state.dispatcher.feed_update(state.bot, update)
    return {"ok": True}
