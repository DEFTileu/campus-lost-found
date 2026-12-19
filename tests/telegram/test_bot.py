import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import Update

from lostfound.config import EmojiSet, Settings
from lostfound.domain import Draft, DraftFields, IntakeReply, MyTickets


class Bot:
    id = 999

    def __init__(self):
        self.send_message = AsyncMock()
        self.send_photo = AsyncMock()
        self.answer_callback_query = AsyncMock()
        self.edit_message_reply_markup = AsyncMock()
        self.send_chat_action = AsyncMock()
        self.delete_message = AsyncMock()
        self.download = AsyncMock(side_effect=self._download)

    async def _download(self, file_id, destination):
        destination.write(file_id.encode())


@pytest.fixture
def services(community):
    return SimpleNamespace(
        settings=Settings(
            app_secret="secret", telegram_channel_id="-10012345", public_base_url="https://demo.test",
        ),
        community=community,
        tickets=SimpleNamespace(
            upsert_user=AsyncMock(),
            student_language=AsyncMock(return_value=None),
            my_tickets=AsyncMock(return_value=MyTickets(tickets=[], matches=[], incoming_claims=[])),
            share_contact=AsyncMock(),
            claim_post=AsyncMock(return_value="pending"),
            respond_post_claim=AsyncMock(),
            close_ticket=AsyncMock(),
            get_draft=AsyncMock(),
            save_draft=AsyncMock(),
        ),
        intake=SimpleNamespace(
            on_message=AsyncMock(return_value=IntakeReply(kind="question", text="When?")),
            on_action=AsyncMock(return_value=IntakeReply(kind="info", text="Done")),
            start_counter_ticket=AsyncMock(return_value=IntakeReply(kind="question", text="When?")),
            ingest_channel_post=AsyncMock(),
        ),
        photos=SimpleNamespace(get=AsyncMock(return_value=b"jpeg")),
    )


def user():
    return {"id": 123, "is_bot": False, "first_name": "Student", "language_code": "en"}


def message(message_id=1, **kwargs):
    return {
        "message_id": message_id, "date": 1, "chat": {"id": 123, "type": "private"},
        "from": user(), **kwargs,
    }


async def feed(dispatcher, bot, update_id=1, **kwargs):
    await dispatcher.feed_update(bot, Update.model_validate({"update_id": update_id, **kwargs}))


async def test_counter_ticket_uses_verified_sender(services):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot, ticket = make_dispatcher(services), Bot(), uuid4()
    await feed(dispatcher, bot, message=message(text=f"/start f_{ticket.hex}"))
    actor = services.tickets.upsert_user.await_args.args[0]
    assert actor.tg_id == 123
    services.intake.start_counter_ticket.assert_awaited_once_with(actor, ticket)


async def test_album_is_one_intake_message(services):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()

    def photo(file_id):
        return [{"file_id": file_id, "file_unique_id": file_id, "width": 64, "height": 64}]

    await asyncio.gather(
        feed(dispatcher, bot, 2, message=message(2, media_group_id="g", photo=photo("second"))),
        feed(dispatcher, bot, 1, message=message(1, media_group_id="g", photo=photo("first"), caption="Hat")),
    )
    # The album is one question, and nothing reaches the model before the answer.
    services.intake.on_message.assert_not_awaited()
    question = bot.send_message.await_args
    assert question.args[1].startswith("Does the photo show any personal data")
    yes, no = (row[0].callback_data for row in question.kwargs["reply_markup"].inline_keyboard)
    assert yes.startswith("f:y:") and no.startswith("f:n:")
    await click(dispatcher, bot, yes, 3)
    actor, text, photos = services.intake.on_message.await_args.args
    assert (actor.tg_id, text, photos) == (123, "Hat", [b"first", b"second"])
    assert services.intake.on_message.await_count == 1
    # One "looking at the photo" notice for the album, removed once the reply is ready.
    assert len([c for c in bot.send_message.await_args_list if "30" in str(c.args[1])]) == 1
    bot.delete_message.assert_awaited_once()
    await click(dispatcher, bot, yes, 4)  # answered questions are gone
    assert services.intake.on_message.await_count == 1


@pytest.mark.parametrize(("caption", "sent"), [("Hat", True), (None, False)])
async def test_photo_with_personal_data_is_dropped(services, caption, sent):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()
    photo = [{"file_id": "id", "file_unique_id": "id", "width": 64, "height": 64}]
    await feed(dispatcher, bot, message=message(photo=photo, caption=caption))
    no = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
    await click(dispatcher, bot, no, 2)
    if sent:
        assert services.intake.on_message.await_args.args[1:] == ("Hat", [])
        bot.download.assert_not_awaited()
    else:
        services.intake.on_message.assert_not_awaited()
        assert bot.send_message.await_args.args[1].startswith("The photo was not sent")


@pytest.mark.parametrize("content", [
    {"voice": {"file_id": "v", "file_unique_id": "v", "duration": 3}},
    {"document": {"file_id": "d", "file_unique_id": "d", "mime_type": "application/pdf"}},
    {"document": {"file_id": "d", "file_unique_id": "d", "mime_type": "image/heic"}},
    {"sticker": {"file_id": "s", "file_unique_id": "s", "type": "regular", "width": 1, "height": 1,
                 "is_animated": False, "is_video": False}},
])
async def test_other_formats_are_refused(services, content):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(**content))
    assert bot.send_message.await_args.args[1].startswith("I understand only text and photos")
    services.intake.on_message.assert_not_awaited()
    bot.download.assert_not_awaited()


async def test_image_file_is_a_photo(services):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()
    image = {"file_id": "png", "file_unique_id": "png", "mime_type": "image/png", "file_size": 1000}
    await feed(dispatcher, bot, message=message(document=image, caption="Hat"))
    yes = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await click(dispatcher, bot, yes, 2)
    assert services.intake.on_message.await_args.args[1:] == ("Hat", [b"png"])


@pytest.mark.parametrize("open_draft", [True, False])
async def test_cancel_drops_the_draft_and_the_photo_question(services, open_draft):
    from lostfound.telegram.bot import make_dispatcher

    services.intake.cancel = AsyncMock(return_value=open_draft)
    dispatcher, bot = make_dispatcher(services), Bot()
    photo = [{"file_id": "id", "file_unique_id": "id", "width": 64, "height": 64}]
    await feed(dispatcher, bot, message=message(photo=photo))
    yes = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await feed(dispatcher, bot, 2, message=message(2, text="/cancel"))
    services.intake.cancel.assert_awaited_once()
    expected = "The post you started is cancelled" if open_draft else "There is nothing to cancel"
    assert bot.send_message.await_args.args[1].startswith(expected)
    await click(dispatcher, bot, yes, 3)  # the photo question died with the draft
    services.intake.on_message.assert_not_awaited()


async def test_contact_uses_telegram_contact_user_id(services):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()
    services.tickets.share_contact.side_effect = PermissionError
    await feed(dispatcher, bot, message=message(
        contact={"first_name": "Another", "phone_number": "+77010000000", "user_id": 456},
    ))
    actor, match, phone, contact_user = services.tickets.share_contact.await_args.args
    assert (actor.tg_id, match, phone, contact_user) == (123, None, "+77010000000", 456)
    assert "own number" in bot.send_message.await_args.args[1]


async def test_channel_ingestion_ignores_own_and_other_channel(services):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()
    post = {
        "message_id": 9, "date": 1, "text": "Found a hat",
        "chat": {"id": -10012345, "type": "channel"},
    }
    await feed(dispatcher, bot, 1, channel_post=post)
    await feed(dispatcher, bot, 2, channel_post={**post, "from": {
        "id": bot.id, "is_bot": True, "first_name": "Bot",
    }})
    await feed(dispatcher, bot, 3, channel_post={**post, "chat": {"id": -1003, "type": "channel"}})
    services.intake.ingest_channel_post.assert_awaited_once_with(
        "Found a hat", [], external_ref="-10012345:9",
    )
    services.tickets.upsert_user.assert_not_awaited()


async def click(dispatcher, bot, data, update_id=1):
    await feed(dispatcher, bot, update_id, callback_query={
        "id": str(update_id), "chat_instance": "x", "from": user(), "message": message(), "data": data,
    })


async def test_save_over_the_limit_says_why_and_keeps_the_card(services):
    from lostfound.core.service import LimitExceeded
    from lostfound.telegram.bot import make_dispatcher

    services.intake.on_action.side_effect = LimitExceeded("You can have at most 5 open tickets.")
    dispatcher, bot = make_dispatcher(services), Bot()
    await click(dispatcher, bot, f"d:s:{uuid4().hex}:1")
    text = bot.send_message.await_args.args[1]
    assert "at most 5 posts open" in text and "/my" in text
    bot.edit_message_reply_markup.assert_not_awaited()


@pytest.mark.parametrize("kind,question", [("found", "Did you hand it over?"), ("lost", "Did you get it back?")])
async def test_return_requires_second_callback(services, kind, question):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot, ticket = make_dispatcher(services), Bot(), uuid4()
    services.tickets.get_ticket = AsyncMock(return_value=SimpleNamespace(kind=kind))
    await click(dispatcher, bot, f"t:r:{ticket.hex}")
    assert bot.send_message.await_args.args[1] == question
    services.tickets.close_ticket.assert_not_awaited()
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == f"t:R:{ticket.hex}"
    await click(dispatcher, bot, f"t:R:{ticket.hex}", 2)
    assert services.tickets.close_ticket.await_args.args[1:] == (ticket, "returned")


async def test_confirmed_return_replies_with_returned_badge(services):
    from lostfound.telegram.bot import make_dispatcher

    with_emoji(services)
    dispatcher, bot, ticket = make_dispatcher(services), Bot(), uuid4()
    await click(dispatcher, bot, f"t:R:{ticket.hex}")
    assert [e.custom_emoji_id for e in bot.send_message.await_args.kwargs["entities"]] == ["7"]


async def test_help_and_my_use_localized_copy_and_web_app(services):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text="/help"))
    assert "what you lost or found" in bot.send_message.await_args.args[1]
    assert "you accept the terms of use (/terms) and the privacy policy (/privacy)" in bot.send_message.await_args.args[1]
    assert "Don't send personal data" in bot.send_message.await_args.args[1]
    await feed(dispatcher, bot, 2, message=message(text="/my"))
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].web_app.url == "https://demo.test/app/"


@pytest.mark.parametrize("text", ["/start", "/start app", "/help"])
async def test_help_links_mini_app_and_channel(services, text):
    from lostfound.telegram.bot import make_dispatcher

    services.settings = services.settings.model_copy(update={"telegram_channel_id": "@sdu_lf"})
    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text=text))
    first, second = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
    assert first[0].web_app.url == "https://demo.test/app/"
    assert second[0].url == "https://t.me/sdu_lf"


async def test_confirm_card_includes_photo_and_draft_buttons(services):
    from lostfound.telegram.bot import make_dispatcher

    draft = Draft(
        id=uuid4(), owner_tg_id=123, channel="bot", fields=DraftFields(kind="found", item="Hat"),
        photo_keys=["photo"],
    )
    services.intake.on_message.return_value = IntakeReply(kind="confirm", text="Confirm", draft=draft)
    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text="Found a hat"))
    services.photos.get.assert_awaited_once_with("photo")
    assert "Found: Hat" in bot.send_photo.await_args.kwargs["caption"]
    buttons = bot.send_photo.await_args.kwargs["reply_markup"].inline_keyboard
    assert [button.callback_data[:3] for row in buttons for button in row] == ["d:s", "d:f"]


def with_emoji(services):
    services.community = services.community.model_copy(update={"emoji": EmojiSet(
        badges={"found": {"en": ["1", "2"]}, "returned": {"en": ["7"]}}, icons={"place": "5", "date": "6"},
    )})


async def test_confirm_card_summarizes_instead_of_repeating_the_conversation(services):
    from lostfound.telegram.bot import make_dispatcher

    with_emoji(services)
    draft = Draft(
        id=uuid4(), owner_tg_id=123, channel="bot", original_text="Found a hat\nnear the canteen\n" + "x" * 3000,
        fields=DraftFields(kind="found", item="Hat", place_text="canteen"), photo_keys=["photo"],
        review_reason="photo_private",
    )
    services.intake.on_message.return_value = IntakeReply(kind="confirm", text="Confirm", draft=draft)
    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text="Found a hat"))
    sent = bot.send_photo.await_args.kwargs
    assert "Hat" in sent["caption"] and "Found a hat" not in sent["caption"] and "xxx" not in sent["caption"]
    assert "personal data" in sent["caption"]
    assert [e.custom_emoji_id for e in sent["caption_entities"]] == ["1", "2", "5"]


@pytest.mark.parametrize("owner_tg_id", [456, None])
async def test_match_deep_link_uses_claim_for_owned_found_ticket(services, owner_tg_id):
    from datetime import UTC, datetime

    from lostfound.domain import Match, PublicCard
    from lostfound.telegram.bot import make_dispatcher

    ident, lost, found = uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    match = Match(
        id=ident, lost_id=lost, found_id=found, lost_version=1, found_version=1, state="notified",
        created_at=now, updated_at=now,
    )
    card = PublicCard(
        ticket_id=found, kind="found", item="Hat", item_category="clothing", original_text="",
        place_text=None, date_from=None, date_to=None, has_photo=False, channel_message_id=99,
    )
    services.tickets.my_tickets.return_value = MyTickets(
        tickets=[], matches=[(match, card)], incoming_claims=[],
    )
    services.tickets.get_ticket = AsyncMock(
        return_value=SimpleNamespace(owner_tg_id=owner_tg_id, status="open"),
    )
    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text=f"/start m_{ident.hex}"))
    btn = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    if owner_tg_id:
        assert btn.callback_data == f"m:c:{ident.hex}"
    else:
        assert btn.url == "https://t.me/c/12345/99"


@pytest.mark.parametrize(("status", "body", "name", "retry"), [
    (429, "", "TelegramRetryAfter", 0),
    (429, '{"ok":false,"description":"Too Many Requests","parameters":{"retry_after":7}}',
     "TelegramRetryAfter", 7),
    (503, "<html>503</html>", "TelegramServerError", None),
    (403, "", "TelegramForbiddenError", None),
])
async def test_transport_preserves_http_status_with_invalid_body(status, body, name, retry):
    from aiogram import exceptions
    from aiogram.methods import SendMessage

    from lostfound.telegram.bot import make_bot

    bot = make_bot(Settings(telegram_bot_token="123456:fake"))
    try:
        with pytest.raises(getattr(exceptions, name)) as caught:
            bot.session.check_response(bot, SendMessage(chat_id=123, text="test"), status, body)
        if retry is not None:
            assert caught.value.retry_after == retry
    finally:
        await bot.session.close()


@pytest.mark.parametrize(("action", "method", "args"), [
    ("m:c", "claim_match", ()),
    ("m:a", "respond_claim", (True,)),
    ("m:w", "respond_claim", (False, "wrong")),
    ("m:g", "respond_claim", (False, "returned")),
    ("m:k", "respond_claim", (False, "desk")),
    ("t:y", "answer_still_looking", (True,)),
    ("t:n", "answer_still_looking", (False,)),
    ("t:x", "close_ticket", ("owner_closed",)),
])
async def test_callback_routes_to_ticket_service_and_clears_buttons(services, action, method, args):
    from lostfound.telegram.bot import make_dispatcher

    target = AsyncMock()
    setattr(services.tickets, method, target)
    ident = uuid4()
    dispatcher, bot = make_dispatcher(services), Bot()
    await click(dispatcher, bot, f"{action}:{ident.hex}")
    actor = services.tickets.upsert_user.await_args.args[0]
    target.assert_awaited_once_with(actor, ident, *args)
    assert bot.edit_message_reply_markup.await_args.kwargs["reply_markup"] is None


async def test_stale_callback_has_localized_reply(services):
    from lostfound.telegram.bot import make_dispatcher

    services.tickets.claim_match = AsyncMock(side_effect=ValueError("internal error"))
    dispatcher, bot = make_dispatcher(services), Bot()
    await click(dispatcher, bot, f"m:c:{uuid4().hex}")
    assert "no longer available" in bot.send_message.await_args.args[1]


@pytest.mark.parametrize("start", [f"c_{uuid4().hex}", "app"])
async def test_anonymous_post_with_our_generated_deep_link_is_not_ingested(services, start):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()
    bot.me = AsyncMock(return_value=SimpleNamespace(username="lostfound_test_bot"))
    await feed(dispatcher, bot, 1, channel_post={
        "message_id": 9, "date": 1, "text": "Found a hat",
        "chat": {"id": -10012345, "type": "channel"},
        "reply_markup": {"inline_keyboard": [[{
            "text": "That's mine", "url": f"https://t.me/lostfound_test_bot?start={start}",
        }]]},
    })
    services.intake.ingest_channel_post.assert_not_awaited()


async def test_bot_answers_in_the_language_of_the_request(services):
    from lostfound.telegram.bot import make_dispatcher

    services.tickets.student_language.return_value = "ru"  # Telegram itself is in English
    bot = Bot()
    await feed(make_dispatcher(services), bot, message=message(text="Потерял шапку"))
    actor = services.intake.on_message.await_args.args[0]
    assert actor.language_code == "ru"
    services.tickets.upsert_user.assert_awaited_with(actor)  # notifications follow it too


DESK = {"ru": "кабинет F101", "en": "room F101"}


@pytest.mark.parametrize("desk", [DESK, {}])
async def test_decline_asks_for_a_reason_and_back_restores_the_claim(services, desk):
    from lostfound.telegram.bot import make_dispatcher

    services.community = services.community.model_copy(update={"desk": desk})
    services.tickets.respond_claim = AsyncMock()
    ident = uuid4().hex
    post = [{"text": "Open post", "url": "https://t.me/c/1/2"}]
    dispatcher, bot = make_dispatcher(services), Bot()
    for update_id, data in enumerate((f"m:d:{ident}", f"m:b:{ident}"), 1):
        await feed(dispatcher, bot, update_id, callback_query={
            "id": str(update_id), "chat_instance": "x", "from": user(), "data": data,
            "message": message(reply_markup={"inline_keyboard": [
                [{"text": "Share contact", "callback_data": f"m:a:{ident}"}], post,
            ]}),
        })
        rows = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
        assert rows[-1][0].url == "https://t.me/c/1/2"
        codes = [b.callback_data[:3] for row in rows[:-1] for b in row]
        if data.startswith("m:d"):
            assert codes == ["m:w", "m:g", *(["m:k"] if desk else []), "m:b"]
        else:
            assert codes == ["m:a", "m:d"]
    services.tickets.respond_claim.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize(("provider", "ai"), [
    ("anthropic", "Text and photos are processed by Claude by Anthropic (USA)"),
    ("ollama", "They don't leave it."),
])
async def test_privacy_says_where_texts_and_photos_go(services, provider, ai):
    from lostfound.telegram.bot import make_dispatcher

    services.settings = services.settings.model_copy(update={"llm_provider": provider})
    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text="/privacy"))
    text = bot.send_message.await_args.args[1]
    assert text.startswith("Privacy policy\n\n") and ai in text and "{" not in text
    assert ("asks whether a photo shows personal data" in text) == (provider != "ollama")


@pytest.mark.parametrize("desk", [DESK, {}])
async def test_terms_give_the_limits_and_the_desk(services, desk):
    from lostfound.telegram.bot import make_dispatcher

    services.community = services.community.model_copy(update={"desk": desk})
    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text="/terms"))
    text = bot.send_message.await_args.args[1]
    assert text.startswith("Terms of use\n\nBy using the bot you accept these terms and the privacy policy")
    assert f"for {services.community.limits.ttl_days} days" in text and "{" not in text
    assert text.endswith("lost & found desk: room F101.") == bool(desk)


@pytest.mark.parametrize("kind", ["found", "lost"])
async def test_saved_found_item_offers_the_desk(services, kind):
    from lostfound.domain import Ticket
    from lostfound.telegram.bot import make_dispatcher

    services.community = services.community.model_copy(update={"desk": DESK})
    ticket = Ticket.model_construct(kind=kind)
    services.intake.on_message.return_value = IntakeReply(kind="saved", text="", ticket=ticket)
    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text="found keys"))
    text = bot.send_message.await_args.args[1]
    assert ("lost & found desk: room F101" in text) == (kind == "found")


async def test_channel_mine_bypasses_intake_and_routes_finder_buttons(services):
    from lostfound.telegram.bot import make_dispatcher
    from lostfound.telegram.notifier import render_notification

    dispatcher, bot, ticket, claim = make_dispatcher(services), Bot(), uuid4(), uuid4()
    await feed(dispatcher, bot, message=message(text=f"/start c_{ticket.hex}"))
    actor = services.tickets.upsert_user.await_args.args[0]
    services.tickets.claim_post.assert_awaited_once_with(actor, ticket)
    services.intake.start_counter_ticket.assert_not_awaited()
    assert "Запрос" in bot.send_message.await_args.args[1]
    for lang in ("ru", "kk", "en"):
        text, markup = render_notification("direct_request", {
            "claim_id": str(claim), "item": "Boots", "channel_message_id": 3,
        }, lang, services.community, "@example")
        assert "Boots" in text.render()[0]
        assert markup.inline_keyboard[1][0].url == "https://t.me/example/3"
        assert "tg://user" not in str(markup)
        for accept, btn in zip((True, False), markup.inline_keyboard[0], strict=True):
            await click(dispatcher, bot, btn.callback_data)
            services.tickets.respond_post_claim.assert_awaited_with(actor, claim, accept)
        _, contact = render_notification("direct_contact", {"tg_id": 87, "item": "Boots"}, lang, services.community)
        assert contact.inline_keyboard[0][0].url == "tg://user?id=87"


async def test_channel_claim_reaches_both_chats_without_matcher(pool, services):
    from lostfound.core.service import make_ticket_service
    from lostfound.domain import Actor
    from lostfound.telegram.bot import make_dispatcher
    from lostfound.telegram.notifier import _claim_message, _deliver
    from tests.core.test_service import ask_first, posted_find

    services.tickets = make_ticket_service(pool, services.community, services.settings)
    finder = Actor(tg_id=123, username="finder_test")
    found = await posted_find(services.tickets, finder)
    await ask_first(pool, found)
    dispatcher, bot = make_dispatcher(services), Bot()
    request = message(text=f"/start c_{found.id.hex}")
    request["from"].update(id=456, username="owner_test")
    request["chat"]["id"] = 456
    await feed(dispatcher, bot, message=request)

    async def deliver():
        row = await _claim_message(pool)
        await _deliver(pool, bot, services.photos, services.community, "@example", row)
        return bot.send_message.await_args

    notice = await deliver()
    assert notice.args[0] == finder.tg_id
    assert "owner_test" not in str(notice)
    accept = notice.kwargs["reply_markup"].inline_keyboard[0][0]
    await click(dispatcher, bot, accept.callback_data, 2)
    for recipient, url in [(456, "tg://user?id=123"), (123, "https://t.me/owner_test")]:
        contact = await deliver()
        assert contact.args[0] == recipient
        assert contact.kwargs["reply_markup"].inline_keyboard[0][0].url == url
    assert await _claim_message(pool) is None


async def test_desk_claim_replies_with_the_address(services):
    from lostfound.telegram.bot import make_dispatcher

    services.community = services.community.model_copy(update={"desk": {"ru": "Блок A, каб. 105"}})
    services.tickets.claim_post = AsyncMock(return_value="desk")
    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text=f"/start c_{uuid4().hex}"))
    text = bot.send_message.await_args.args[1]
    assert "бюро" in text and "Блок A, каб. 105" in text


async def test_direct_receipt_buttons_and_second_handoff_confirmation(services):
    from lostfound.telegram.bot import make_dispatcher
    from lostfound.telegram.notifier import render_notification

    services.tickets.finish_post_claim = AsyncMock()
    dispatcher, bot, claim = make_dispatcher(services), Bot(), uuid4()
    _, contact = render_notification("direct_contact", {
        "claim_id": claim, "username": "fixture", "item": "Scarf",
    }, "ru", services.community)
    await click(dispatcher, bot, contact.inline_keyboard[1][0].callback_data)
    services.tickets.finish_post_claim.assert_not_awaited()
    confirm = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    await click(dispatcher, bot, confirm.callback_data)
    actor = services.tickets.upsert_user.await_args.args[0]
    services.tickets.finish_post_claim.assert_awaited_once_with(actor, claim, "handed")
    _, receipt = render_notification("direct_receipt", {
        "claim_id": claim, "ticket": "fixture",
    }, "ru", services.community)
    for task, action in zip(("received", "dispute"), receipt.inline_keyboard[0], strict=True):
        await click(dispatcher, bot, action.callback_data)
        services.tickets.finish_post_claim.assert_awaited_with(actor, claim, task)


@pytest.mark.parametrize("answer,expected", [
    ("Library", "2025-02-16 · Blue ruler"),
    ("Elsewhere", "No location confirmed"),
    ("timeout", "Archive unavailable"),
])
async def test_archive_question_is_separate_from_intake(services, tmp_path, answer, expected):
    import json

    import httpx
    import respx

    from lostfound.archive import build_index
    from lostfound.telegram.bot import make_dispatcher

    doc = {"kind": "found", "date": "2025-02-16", "description": "Blue ruler", "place": "Library"}
    documents = tmp_path / "docs.json"
    documents.write_text(json.dumps([doc]))
    services.settings.archive_index = tmp_path / "index.json"
    base = services.settings.archive_url
    with respx.mock:
        respx.post(base + "/api/embed").respond(json={"embeddings": [[1, 0]]})
        async with httpx.AsyncClient(base_url=base) as client:
            await build_index(client, documents, services.settings.archive_index)
        generator = respx.post(base + "/api/generate")
        if answer == "timeout":
            generator.mock(side_effect=httpx.ReadTimeout("late"))
        else:
            generator.respond(json={"response": answer})
        dispatcher, bot = make_dispatcher(services), Bot()
        await feed(dispatcher, bot, message=message(text="/ask Where was the ruler?"))
        assert "Blue ruler" in json.loads(generator.calls.last.request.content)["prompt"]
        assert expected in bot.send_message.await_args.args[1]
        services.intake.on_message.assert_not_awaited()


async def test_archive_disabled(services):
    from lostfound.telegram.bot import make_dispatcher

    dispatcher, bot = make_dispatcher(services), Bot()
    await feed(dispatcher, bot, message=message(text="/ask Where was the book?"))
    assert "Archive unavailable" in bot.send_message.await_args.args[1]
    services.intake.on_message.assert_not_awaited()
