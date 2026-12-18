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

from lostfound.config import EmojiSet, Settings
from lostfound.core.outbox import send_msg
from lostfound.domain import PublicCard

TEMPLATES = [
    "match_card", "claim_card", "claim_reminder", "claim_declined", "claim_expired",
    "claim_reset", "contacts", "ask_phone", "still_looking", "confirm_receipt",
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
def test_every_template_is_localized(template, payload, community):
    from lostfound.telegram.notifier import render_notification

    renders = [render_notification(template, payload, lang, community) for lang in ("ru", "kk", "en")]
    renders = [(text.render()[0], markup) for text, markup in renders]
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


def test_public_match_links_to_post(payload, community):
    from lostfound.telegram.notifier import render_notification

    payload["post_url"] = "https://t.me/test_channel/123"
    _, markup = render_notification("match_card", payload, "en", community)
    mine, post = markup.inline_keyboard
    assert mine[0].callback_data.startswith("m:c:")
    assert post[0].url == payload["post_url"] and post[0].callback_data is None
    payload["card"]["claimable"] = False  # a channel post without an owner: only the post link
    _, markup = render_notification("match_card", payload, "en", community)
    assert [[b.url for b in row] for row in markup.inline_keyboard] == [[payload["post_url"]]]


def test_claim_card_links_to_the_lost_post(payload, community):
    from lostfound.telegram.notifier import render_notification

    payload["card"]["channel_message_id"] = 42
    _, markup = render_notification("claim_card", payload, "ru", community, "@campus")
    answer, post = markup.inline_keyboard
    assert [b.callback_data[:3] for b in answer] == ["m:a", "m:d"]
    assert post[0].url == "https://t.me/campus/42"


@pytest.mark.parametrize("stored", [True, False])
async def test_match_card_carries_the_public_photo(pool, community, payload, stored):
    from lostfound.telegram.notifier import run_notifier

    stop = Event()
    payload["card"]["photo_keys"] = ["photo-key"]
    async with pool.connection() as conn:
        await send_msg(conn, 123, "match_card", payload, "photo-test")
    sent = []

    class Photos:
        async def get(self, key):
            if not stored:
                raise FileNotFoundError(key)
            return b"jpeg-bytes"

    class Bot:
        async def send_photo(self, chat_id, photo, caption, **kwargs):
            sent.append(("photo", photo.data, caption))
            stop.set()

        async def send_message(self, chat_id, text, **kwargs):
            sent.append(("text", None, text))
            stop.set()

    await run_notifier(pool, Bot(), Photos(), community, Settings(), stop)
    [(kind, data, text)] = sent
    assert kind == ("photo" if stored else "text")
    assert data == (b"jpeg-bytes" if stored else None)
    assert "Hat" in text  # the card text goes with the photo as its caption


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

    await run_notifier(pool, Bot(), None, community, Settings(), stop)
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


def test_match_card_without_owner_or_post_has_no_button(community):
    from uuid import uuid4

    from lostfound.telegram.notifier import render_notification

    card = {"ticket_id": str(uuid4()), "kind": "found", "item": "hat", "item_category": "clothing",
            "original_text": "hat", "place_text": None, "date_from": None, "date_to": None,
            "has_photo": False, "channel_message_id": None, "claimable": False}
    _, markup = render_notification("match_card", {"match_id": str(uuid4()), "card": card}, "ru", community)
    assert markup is None


def test_notifications_show_place_names_not_keys(community):
    from lostfound.telegram.notifier import render_notification

    card = {"ticket_id": str(uuid4()), "kind": "found", "item": "Термос", "item_category": "bottle",
            "original_text": "", "place_text": "canteen", "date_from": "2026-12-08", "date_to": "2026-12-08",
            "time_text": "утром", "has_photo": False, "channel_message_id": None}
    text, _ = render_notification("match_card", {"match_id": str(uuid4()), "card": card}, "ru", community)
    body, entities = text.render()
    assert "📍 Столовая" in body and "🗓 8 декабря, утром" in body and "canteen" not in body
    # The found badge, then the place and date icons, are custom emoji from community.yaml.
    tiles = community.emoji.badges["found"]["ru"]
    assert [e.custom_emoji_id for e in entities] == [*tiles, community.emoji.icons["place"], community.emoji.icons["date"]]
    assert "Находка" not in body and "Термос" in body

    plain = community.model_copy(update={"emoji": EmojiSet()})
    body, entities = render_notification("match_card", {"match_id": str(uuid4()), "card": card}, "ru", plain)[0].render()
    assert "Находка: Термос\nМесто: Столовая\nДата: 8 декабря" in body and not entities


async def test_notification_uses_the_language_of_the_request(pool, community):
    from lostfound.telegram.notifier import run_notifier

    stop = Event()
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO users (tg_id, language_code) VALUES (123, 'en')")
        await conn.execute(
            """INSERT INTO drafts (id, owner_tg_id, body, expires_at)
               VALUES (gen_random_uuid(), 123, '{"original_lang": "ru"}', now() + interval '1 day')""",
        )
        await send_msg(conn, 123, "claim_declined", {"match_id": str(uuid4())}, "lang-test")
    sent = []

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append(text)
            stop.set()

    await run_notifier(pool, Bot(), None, community, Settings(), stop)
    assert sent == ["Нашедший отклонил заявку."]


@pytest.mark.parametrize(("reason", "desk", "expected"), [
    ("desk", {"en": "room F101"}, "The finder left the item at the lost & found desk: room F101."),
    ("desk", {}, "The finder declined your request."),  # no desk configured: no address to give
    ("wrong", {}, "The finder thinks this is a different item."),
    ("returned", {}, "The finder says this item is already back with its owner."),
    (None, {}, "The finder declined your request."),
])
def test_claim_declined_names_the_reason(community, reason, desk, expected):
    from lostfound.telegram.notifier import render_notification

    text, markup = render_notification(
        "claim_declined", {"match_id": str(uuid4()), "reason": reason}, "en",
        community.model_copy(update={"desk": desk}),
    )
    assert text.render()[0].startswith(expected) and markup is None
