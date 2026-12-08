from asyncio import Event
from uuid import uuid4

import pytest
from aiogram.exceptions import (
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import SendMessage
from aiohttp import ClientConnectorError

from lostfound.config import Settings
from lostfound.core.outbox import send_msg
from lostfound.domain import PublicCard

TEMPLATES = [
    "match_card", "claim_card", "claim_reminder", "claim_declined", "claim_expired",
    "claim_reset", "contacts", "ask_phone", "still_looking",
]


@pytest.fixture
def payload():
    card = PublicCard(
        ticket_id=uuid4(), kind="found", item="Hat", item_category="clothing", original_text="Hat",
        place_text="Library", date_from=None, date_to=None, has_photo=False, channel_message_id=None,
    )
    return {
        "card": card.model_dump(mode="json"), "match_id": str(uuid4()), "item": "Hat",
        "ticket_id": str(card.ticket_id), "username": "test_user", "phone": "+77010000000",
    }


@pytest.mark.parametrize("template", TEMPLATES)
def test_every_template_is_localized(template, payload):
    from lostfound.telegram.notifier import render_notification

    renders = [render_notification(template, payload, lang) for lang in ("ru", "kk", "en")]
    assert len({text for text, _ in renders}) == 3
    if template == "ask_phone":
        assert all(markup.keyboard[0][0].request_contact for _, markup in renders)
    if template == "match_card":
        assert all(markup.inline_keyboard[0][0].callback_data.startswith("m:c:") for _, markup in renders)
    if template in {"claim_card", "claim_reminder"}:
        assert all(
            [b.callback_data[:3] for b in markup.inline_keyboard[0]] == ["m:a", "m:d"]
            for _, markup in renders
        )
    if template == "contacts":
        assert all(
            payload["phone"] in text and markup.inline_keyboard[0][0].url == "https://t.me/test_user"
            for text, markup in renders
        )
    if template == "still_looking":
        assert all(
            [b.callback_data[:3] for b in markup.inline_keyboard[0]] == ["t:y", "t:n"]
            for _, markup in renders
        )


def test_public_match_links_to_post(payload):
    from lostfound.telegram.notifier import render_notification

    payload["post_url"] = "https://t.me/test_channel/123"
    _, markup = render_notification("match_card", payload, "en")
    assert markup.inline_keyboard[0][0].url == payload["post_url"]
    assert markup.inline_keyboard[0][0].callback_data is None


@pytest.mark.parametrize(
    ("outcome", "status", "retry"),
    [
        ("success", "sent", None),
        ("forbidden", "blocked", None),
        ("rate-limit", "pending", 45),
        ("server", "pending", 2),
        ("connector", "pending", 2),
        ("disconnect", "unknown", None),
        ("timeout", "unknown", None),
    ],
)
async def test_notifier_commits_reservation_and_handles_outcome(
    pool, community, outcome, status, retry,
):
    from lostfound.telegram.notifier import run_notifier

    stop = Event()
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO users (tg_id, language_code) VALUES (123, 'kk')")
        await send_msg(conn, 123, "claim_declined", {"match_id": str(uuid4())}, "test")
    method = SendMessage(chat_id=123, text="test")

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            assert chat_id == 123
            assert text == "Затты тапқан адам сұрауды қабылдамады."
            async with pool.connection() as conn:
                row = await (await conn.execute("SELECT status FROM outbox_messages")).fetchone()
                assert row["status"] == "unknown"
            stop.set()
            match outcome:
                case "forbidden":
                    raise TelegramForbiddenError(method, "blocked")
                case "rate-limit":
                    raise TelegramRetryAfter(method, "rate limit", 45)
                case "server":
                    raise TelegramServerError(method, "server error")
                case "connector":
                    raise TelegramNetworkError(method, "network") from ClientConnectorError(
                        None, OSError("connect failed")
                    )
                case "disconnect":
                    raise TelegramNetworkError(method, "server disconnected")
                case "timeout":
                    raise TimeoutError

    await run_notifier(pool, Bot(), community, Settings(), stop)
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT status, attempts, extract(epoch from available_at-now()) AS delay "
            "FROM outbox_messages"
        )).fetchone()
        user = await (await conn.execute("SELECT bot_reachable FROM users")).fetchone()
    assert row["status"] == status
    assert row["attempts"] == 1
    assert user["bot_reachable"] == (outcome != "forbidden")
    if retry:
        assert retry - 1 < float(row["delay"]) <= retry


def test_match_card_without_owner_or_post_has_no_button():
    from uuid import uuid4

    from lostfound.telegram.notifier import render_notification

    card = {"ticket_id": str(uuid4()), "kind": "found", "item": "hat", "item_category": "clothing",
            "original_text": "hat", "place_text": None, "date_from": None, "date_to": None,
            "has_photo": False, "channel_message_id": None, "claimable": False}
    _, markup = render_notification("match_card", {"match_id": str(uuid4()), "card": card}, "ru")
    assert markup is None
