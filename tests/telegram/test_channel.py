from asyncio import Event, create_task, sleep, timeout, wait_for
from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

from lostfound.config import Settings
from lostfound.core.outbox import emit
from lostfound.domain import Attributes, Ticket


@pytest.mark.parametrize("kind, category, configured", [
    ("found", "clothing", True), ("lost", "id_card", True), ("found", "clothing", False),
])
async def test_publish_and_close_channel_post(pool, community, kind, category, configured):
    from lostfound.telegram.channel import run_channel_consumer

    stop = Event()
    calls = []
    now = datetime.now(UTC)
    ticket = Ticket(
        id=uuid4(), version=1, owner_tg_id=123, source="bot", kind=kind, status="open",
        item="Hat", item_category=category, attributes=Attributes(), place_text="Library",
        date_from=date(2026, 12, 8), date_to=None, date_status="exact",
        original_text="Blue hat. Contact @private_user or +7 701 123 45 67",
        original_lang="en", user_corrections={}, photo_keys=["one"], photo_description=None,
        normalized_description=None, norm_status="ok", photo_status="ok", publish_to_channel=True,
        channel_message_id=None, created_at=now, updated_at=now, last_confirmed_at=now,
        closed_at=None, close_reason=None,
    )

    class Tickets:
        async def get_ticket(self, ticket_id):
            assert ticket_id == ticket.id
            return ticket

        async def set_channel_message(self, ticket_id, message_id):
            assert ticket_id == ticket.id
            ticket.channel_message_id = message_id
            stop.set()

    class Photos:
        async def get(self, key):
            assert category != "id_card"
            assert key == "one"
            return b"jpeg"

    class Bot:
        async def me(self):
            return SimpleNamespace(username="lostfound_test_bot")

        async def send_message(self, **kwargs):
            calls.append(("text", kwargs))
            return SimpleNamespace(message_id=99)

        async def send_photo(self, **kwargs):
            calls.append(("photo", kwargs))
            return SimpleNamespace(message_id=99)

        async def edit_message_text(self, **kwargs):
            if category == "clothing":
                raise TelegramBadRequest(
                    EditMessageText(text=kwargs["text"]), "There is no text in the message to edit",
                )
            calls.append(("edit_text", kwargs))
            stop.set()

        async def edit_message_caption(self, **kwargs):
            calls.append(("edit_photo", kwargs))
            stop.set()

    settings = Settings(telegram_channel_id="-10012345" if configured else "")
    async with pool.connection() as conn:
        await emit(conn, "ticket.created", ticket.id, 1)

    async def run():
        await run_channel_consumer(pool, Bot(), Tickets(), Photos(), community, settings, stop)

    if not configured:
        task = create_task(run())
        try:
            async with timeout(3):
                while True:
                    async with pool.connection() as conn:
                        row = await (await conn.execute(
                            "SELECT status FROM event_deliveries WHERE consumer='channel'"
                        )).fetchone()
                    if row["status"] == "done":
                        break
                    await sleep(0.01)
        finally:
            stop.set()
            await wait_for(task, 1)
        assert not calls
        return

    await wait_for(run(), 3)
    assert ticket.channel_message_id == 99
    mode, data = calls[0]
    assert mode == ("photo" if category == "clothing" else "text")
    assert data["chat_id"] == -10012345
    content = data.get("text", data.get("caption"))
    assert ("📍 Library" in content) == (category != "id_card")
    assert "🗓 8 декабря" in content
    assert "@private_user" not in content and "123 45 67" not in content
    if category == "clothing":
        assert "Blue hat." in content
    btn = data["reply_markup"].inline_keyboard[0][0]
    prefix = "c" if kind == "found" else "f"
    assert btn.url == f"https://t.me/lostfound_test_bot?start={prefix}_{ticket.id.hex}"
    assert btn.web_app is None

    ticket.status = "closed"
    ticket.close_reason = "returned"
    ticket.closed_at = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)  # 01:00 on Dec 10 in Almaty
    ticket.photo_keys = []
    async with pool.connection() as conn:
        await emit(conn, "ticket.closed", ticket.id, 1)
    stop.clear()
    await wait_for(run(), 3)
    mode, data = calls[1]
    assert mode == ("edit_photo" if category == "clothing" else "edit_text")
    closed = data.get("text", data.get("caption"))
    assert closed.startswith("📦 НАХОДКА" if kind == "found" else "🔎 ПОТЕРЯ")
    assert closed.endswith("✅ Вернулась владельцу 10 декабря")
    assert data["reply_markup"] is None
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT status FROM event_deliveries WHERE consumer='channel'"
        )).fetchall()
    assert [r["status"] for r in rows] == ["done", "done"]

