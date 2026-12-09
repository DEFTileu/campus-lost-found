import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from lostfound.config import Settings


@pytest.mark.parametrize(("secret", "status"), [("wrong", 403), (None, 403), ("correct", 200)])
async def test_webhook_checks_secret_before_dispatch(secret, status):
    from lostfound.telegram.webhook import router

    app = FastAPI()
    app.include_router(router)
    app.state.services = SimpleNamespace(settings=Settings(telegram_webhook_secret="correct"))
    app.state.bot = object()
    app.state.dispatcher = SimpleNamespace(feed_update=AsyncMock())
    headers = {"X-Telegram-Bot-Api-Secret-Token": secret} if secret else {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/telegram/webhook", json={"update_id": 32}, headers=headers)
    assert response.status_code == status
    await asyncio.sleep(0)  # the update is handled in a background task after the 200
    if status == 200:
        bot, update = app.state.dispatcher.feed_update.await_args.args
        assert bot is app.state.bot and update.update_id == 32
    else:
        app.state.dispatcher.feed_update.assert_not_awaited()
