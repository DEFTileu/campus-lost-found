import asyncio
import hmac
import logging

from aiogram.types import Update
from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

router = APIRouter()
log = logging.getLogger(__name__)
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
    task = asyncio.create_task(state.dispatcher.feed_update(state.bot, update))
    _running.add(task)
    task.add_done_callback(_finished)
    return {"ok": True}


_running: set[asyncio.Task] = set()  # keep references so tasks are not garbage-collected


def _finished(task: asyncio.Task) -> None:
    _running.discard(task)
    if not task.cancelled() and task.exception():
        log.error("Telegram update failed", exc_info=task.exception())
