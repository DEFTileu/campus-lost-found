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
        date_from=date(2026, 12, 8), date_to=None, date_status="exact", time_text="12:00",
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
    assert "🗓 8 декабря, 12:00" in content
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



@pytest.mark.parametrize("fails", [True, False])
async def test_old_post_falls_back_to_masked_caption(pool, community, fails):
    from lostfound.core.service import make_ticket_service
    from lostfound.telegram.channel import run_channel_consumer

    settings = Settings(telegram_channel_id="-10012345", _env_file=None)
    tickets = make_ticket_service(pool, community, settings)
    stop = Event()
    async with pool.connection() as conn:
        ticket = (await (await conn.execute("""INSERT INTO tickets(owner_tg_id,source,kind,item,
            item_category,moderation,channel_message_id,status) VALUES
            (1,'bot','found','secret','clothing','hidden',91,'closed') RETURNING id""")).fetchone())["id"]
        await emit(conn, "ticket.updated", ticket, 1)

    class Bot:
        async def delete_message(self, **kwargs):
            raise TelegramBadRequest(EditMessageText(text=""), "message can't be deleted")

        async def edit_message_text(self, **kwargs):
            raise TelegramBadRequest(EditMessageText(text=""), "no text")

        async def edit_message_media(self, **kwargs):
            raise TelegramBadRequest(EditMessageText(text=""), "cannot replace")

        async def edit_message_caption(self, **kwargs):
            stop.set()
            assert "secret" not in kwargs["caption"] and kwargs["reply_markup"] is None
            if fails:
                raise TelegramBadRequest(EditMessageText(text=""), "cannot edit")

    await wait_for(run_channel_consumer(pool, Bot(), tickets, None, community, settings, stop), 2)
    async with pool.connection() as conn:
        assert (await (await conn.execute(
            "SELECT status FROM event_deliveries WHERE consumer='channel'")).fetchone())["status"] == "done"
        assert await (await conn.execute(
            "SELECT 1 FROM audit_log WHERE action='system.channel_manual' AND entity_id=%s",
            (ticket,))).fetchone()
    assert (await tickets.get_ticket(ticket)).channel_message_id == 91


@pytest.mark.parametrize("deletable", [True, False])
async def test_mask_photo_republishes_or_replaces_media(pool, community, deletable):
    from lostfound.core.service import make_ticket_service
    from lostfound.telegram.channel import run_channel_consumer

    settings = Settings(telegram_channel_id="-10012345", _env_file=None)
    tickets = make_ticket_service(pool, community, settings)
    stop = Event()
    async with pool.connection() as conn:
        ticket = (await (await conn.execute("""INSERT INTO tickets(owner_tg_id,source,kind,item,
            item_category,moderation,channel_message_id,publish_to_channel) VALUES
            (1,'bot','found','secret','clothing','masked',91,true) RETURNING id""")).fetchone())["id"]
        await emit(conn, "ticket.updated", ticket, 1)

    class Bot:
        async def delete_message(self, **kwargs):
            if not deletable:
                raise TelegramBadRequest(EditMessageText(text=""), "message can't be deleted")

        async def me(self):
            return SimpleNamespace(username="test")

        async def send_message(self, **kwargs):
            assert deletable and "secret" not in kwargs["text"]
            stop.set()
            return SimpleNamespace(message_id=92)

        async def edit_message_text(self, **kwargs):
            raise TelegramBadRequest(EditMessageText(text=""), "no text")

        async def edit_message_media(self, **kwargs):
            assert kwargs["reply_markup"] is None and "secret" not in kwargs["media"].caption
            assert kwargs["media"].media.data.startswith(b"\xff\xd8")
            stop.set()

    await wait_for(run_channel_consumer(pool, Bot(), tickets, None, community, settings, stop), 2)
    assert (await tickets.get_ticket(ticket)).channel_message_id == (92 if deletable else 91)


async def test_storage_update_keeps_claim_link_and_hides_shelf(community):
    from unittest.mock import AsyncMock

    from lostfound.telegram.channel import _refresh_post

    bot = AsyncMock()
    bot.me.return_value = SimpleNamespace(username="fixture")
    ticket = SimpleNamespace(
        kind="found", id=uuid4(), item="Lamp", item_category="other", moderation="visible",
        place_text=None, date_from=None, date_to=None, time_text=None, original_text="Lamp",
        shelf="Private shelf", status="open", close_reason=None, channel_message_id=7,
    )
    await _refresh_post(bot, "@fixture", ticket, "ru", community)
    sent = bot.edit_message_text.await_args.kwargs
    assert "бюро" in sent["text"] and ticket.shelf not in sent["text"]
    assert sent["reply_markup"].inline_keyboard[0][0].url.endswith("c_" + ticket.id.hex)
