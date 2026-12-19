import asyncio
import json
import logging
from contextlib import suppress
from io import BytesIO
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
    WebAppInfo,
)
from aiogram.utils.chat_action import ChatActionSender
from aiogram.utils.formatting import Text, as_list

from lostfound import archive
from lostfound.config import Settings
from lostfound.core.service import LimitExceeded
from lostfound.domain import Actor, Draft, IntakeReply
from lostfound.intake.messages import message as intake_text
from lostfound.llm import ModelError
from lostfound.services import Services

from .buttons import (
    button,
    channel_id,
    channel_post_url,
    channel_url,
    keyboard,
    parse_callback,
    parse_deep_link,
)
from .i18n import badge, item_summary, language, tr

log = logging.getLogger(__name__)

_STATE_ERRORS = (PermissionError, LookupError, ValueError)


class _TelegramSession(AiohttpSession):
    def check_response(self, bot, method, status_code, content):
        try:
            return super().check_response(bot, method, status_code, content)
        except TelegramRetryAfter:
            raise
        except (ClientDecodeError, TelegramAPIError):
            if status_code == 403:
                raise TelegramForbiddenError(method, "Forbidden") from None
            if status_code == 429:
                raise TelegramRetryAfter(method, "Rate limited", 0) from None
            if status_code >= 500:
                raise TelegramServerError(method, "Server error") from None
            raise


def make_bot(settings: Settings) -> Bot:
    return Bot(token=settings.telegram_bot_token, session=_TelegramSession())


def _app_button(settings: Settings, lang: str, label: str):
    if settings.public_base_url:
        return [InlineKeyboardButton(
            text=tr(lang, label), web_app=WebAppInfo(url=f"{settings.public_base_url.rstrip('/')}/app/"),
        )]
    return []


def _help_keyboard(settings: Settings, lang: str) -> InlineKeyboardMarkup | None:
    rows = [row for row in [_app_button(settings, lang, "app")] if row]
    if url := channel_url(settings.telegram_channel_id):
        rows.append([InlineKeyboardButton(text=tr(lang, "channel"), url=url)])
    return keyboard(*rows) if rows else None


def _privacy(services: Services, lang: str) -> str:
    settings = services.settings
    if settings.llm_provider == "ollama":
        ai = tr(lang, "ai_local")
    else:
        cloud = tr(lang, "ai_anthropic" if settings.llm_provider == "anthropic" else "ai_external")
        ai = tr(lang, "ai_cloud").format(ai=cloud)
    return tr(lang, "privacy").format(ai=ai)


def _terms(services: Services, lang: str) -> str:
    desk = services.community.desk_text(lang)
    return tr(lang, "terms").format(
        days=services.community.limits.ttl_days, desk=tr(lang, "desk_rule").format(desk=desk) if desk else "",
    )


def _claim_buttons(lang: str, ident, links: list) -> InlineKeyboardMarkup:
    return keyboard([button(tr(lang, "accept"), "m:a", ident), button(tr(lang, "decline"), "m:d", ident)], *links)


def _draft_buttons(lang: str, draft: Draft):
    return keyboard([
        button(tr(lang, "save"), "d:s", draft.id, draft.version),
        button(tr(lang, "fix"), "d:f", draft.id, draft.version),
    ])


async def _show_reply(bot: Bot, actor: Actor, reply: IntakeReply, services: Services) -> None:
    lang = language(services.community, reply.draft.original_lang if reply.draft else actor.language_code)
    text = Text(reply.text[:4096])
    markup = None
    if reply.kind == "confirm" and (draft := reply.draft):
        fields = draft.fields
        summary = item_summary(
            lang, services.community, fields.kind, fields.item, fields.place_text, fields.date_from, fields.date_to, fields.time_text,
        )
        attrs = fields.attributes
        details = ", ".join(filter(None, [*attrs.colors, attrs.brand, attrs.model, *attrs.marks]))
        # The fields are the summary; the student's whole conversation stays out of the card.
        held = draft.photo_keys and draft.review_reason in ("photo_private", "photo_unchecked")
        text = as_list(*filter(None, [
            tr(lang, "confirm"), summary, f"{tr(lang, 'details')}: {details}" if details else "",
            intake_text(lang, draft.review_reason) if held else "",
        ]), sep="\n\n")
        markup = _draft_buttons(lang, draft)
        if draft.photo_keys:
            image = BufferedInputFile(await services.photos.get(draft.photo_keys[0]), "draft.jpg")
            caption, entities = text.render()
            await bot.send_photo(actor.tg_id, image, caption=caption, caption_entities=entities, reply_markup=markup)
            return
    elif reply.kind == "saved":
        text = Text(tr(lang, "saved"))
        if reply.ticket and reply.ticket.kind == "found" and (desk := services.community.desk_text(lang)):
            text = Text(text, "\n\n", tr(lang, "desk_offer").format(desk=desk))
        if row := _app_button(services.settings, lang, "my"):
            markup = keyboard(row)
        else:
            text = Text(text, " /my")
    body, entities = text.render()
    await bot.send_message(actor.tg_id, body, entities=entities, reply_markup=markup)


# Image files are photos sent without compression. Bots can download files up to 20 MB.
_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


def _image_file(message: Message) -> bool:
    document = message.document
    return bool(document) and document.mime_type in _IMAGE_TYPES and (document.file_size or 0) <= 20 * 1024 * 1024


def _photo_ids(messages: list[Message]) -> list[str]:
    return [m.photo[-1].file_id if m.photo else m.document.file_id for m in messages if m.photo or _image_file(m)]


async def _photo_bytes(bot: Bot, file_ids: list[str]) -> list[bytes]:
    photos = []
    for file_id in file_ids:
        with BytesIO() as buffer:
            await bot.download(file_id, destination=buffer)
            photos.append(buffer.getvalue())
    return photos


def _message_text(messages: list[Message]) -> str:
    return "\n".join(text for m in messages if (text := m.text or m.caption))


async def _is_own_post(bot: Bot, message: Message) -> bool:
    if any(user and user.id == bot.id for user in (message.from_user, message.via_bot)):
        return True
    if not message.reply_markup:
        return False
    # Anonymous channel posts may have no from_user, including posts we just sent.
    for row in message.reply_markup.inline_keyboard:
        for btn in row:
            url = urlsplit(btn.url or "")
            link = parse_deep_link(url.query.removeprefix("start="))
            if (
                url.netloc == "t.me" and url.query.startswith("start=")
                and (url.query == "start=app" or (link and link[0] in {"c", "f"}))
                and url.path.strip("/").lower() == ((await bot.me()).username or "").lower()
            ):
                return True
    return False


def make_dispatcher(services: Services) -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)
    settings, tickets, intake = services.settings, services.tickets, services.intake
    albums: dict[tuple[int, str], dict[int, Message]] = {}
    # Photos wait here until the student says they show no personal data; only then do they reach the model.
    # shortcut: kept in memory, so a restart drops unanswered questions; move to Postgres if that matters
    asked: dict[UUID, tuple[int, str | None, list[str]]] = {}

    async def actor_middleware(handler, event, data):
        message = event.message if isinstance(event, CallbackQuery) else event
        if not message or message.chat.type != "private" or not event.from_user:
            return None
        user = event.from_user
        # Answer in the language of the student's request; Telegram's UI language only before the first one.
        code = await tickets.student_language(user.id) or user.language_code
        actor = Actor(tg_id=user.id, username=user.username, language_code=code)
        await tickets.upsert_user(actor)
        data.update(actor=actor, lang=language(services.community, actor.language_code))
        return await handler(event, data)

    dispatcher.message.outer_middleware(actor_middleware)
    dispatcher.callback_query.outer_middleware(actor_middleware)

    async def collect(message: Message) -> list[Message]:
        if not message.media_group_id:
            return [message]
        key = message.chat.id, message.media_group_id
        if key in albums:
            albums[key][message.message_id] = message
            return []
        album = albums[key] = {message.message_id: message}
        try:
            received = 0
            while received != len(album):
                received = len(album)
                await asyncio.sleep(0.5)
            return [album[i] for i in sorted(album)]
        finally:
            albums.pop(key, None)

    @dispatcher.message(CommandStart())
    async def start(message: Message, bot: Bot, command: CommandObject, actor: Actor, lang: str):
        if command.args in (None, "app"):  # "app" comes from the pinned channel post
            await bot.send_message(actor.tg_id, tr(lang, "help"), reply_markup=_help_keyboard(settings, lang))
            return
        link = parse_deep_link(command.args)
        if not link:
            await bot.send_message(actor.tg_id, tr(lang, "invalid"))
            return
        kind, ident = link
        if kind == "c":
            lang = services.community.default_language
            try:
                state = await tickets.claim_post(actor, ident)
                text = tr(lang, {
                    "desk": "desk_sent", "pending": "direct_sent", "connected": "direct_connected",
                    "accepted": "contact_soon",
                    "declined": "claim_declined", "expired": "claim_expired",
                }[state])
                if state == "desk" and (desk := services.community.desk_text(lang)):
                    text += "\n" + desk
            except PermissionError:
                text = intake_text(lang, "own_post")
            except (LookupError, ValueError):
                text = tr(lang, "direct_unavailable")
            await bot.send_message(actor.tg_id, text)
            return
        if kind == "f":
            try:
                reply = await intake.start_counter_ticket(actor, ident)
            except _STATE_ERRORS:
                await bot.send_message(actor.tg_id, tr(lang, "invalid"))
            else:
                await _show_reply(bot, actor, reply, services)
            return
        view = await tickets.my_tickets(actor)
        for match, card in [*view.matches, *view.incoming_claims]:
            if match.id != ident:
                continue
            markup = None
            if match.state in {"notified", "silent"} and card.kind == "found":
                found = await tickets.get_ticket(card.ticket_id)
                rows = []
                if found and found.owner_tg_id is not None and found.status != "closed":
                    rows.append([button(tr(lang, "mine"), "m:c", ident)])
                if post_url := channel_post_url(settings.telegram_channel_id, card.channel_message_id):
                    rows.append([InlineKeyboardButton(text=tr(lang, "open_post"), url=post_url)])
                markup = keyboard(*rows) if rows else None
            elif match.state == "claimed" and card.kind == "lost":
                markup = _claim_buttons(lang, ident, [])
            body, entities = item_summary(
                lang, services.community, card.kind, card.item, card.place_text, card.date_from, card.date_to, card.time_text,
            ).render()
            await bot.send_message(actor.tg_id, body[:4096], entities=entities, reply_markup=markup)
            return
        await bot.send_message(actor.tg_id, tr(lang, "invalid"))

    archive_data = None

    @dispatcher.message(Command("ask"))
    async def ask_archive(message: Message, bot: Bot, command: CommandObject, actor: Actor, lang: str):
        nonlocal archive_data
        if not settings.archive_index:
            reply = tr(lang, "archive_off")
        elif not command.args or len(command.args) > 500:
            reply = tr(lang, "archive_usage")
        else:
            try:
                if archive_data is None:
                    raw = await asyncio.to_thread(settings.archive_index.read_text, encoding="utf-8")
                    archive_data = json.loads(raw)
                async with httpx.AsyncClient(base_url=settings.archive_url, timeout=90) as client:
                    doc = await archive.ask(client, archive_data, command.args)
                reply = tr(lang, "archive_none")
                if doc:
                    reply = tr(lang, "archive_result").format(
                        place=doc["place"], date=doc["date"], item=doc["description"],
                    )
            except (OSError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                reply = tr(lang, "archive_off")
        await bot.send_message(actor.tg_id, reply)

    @dispatcher.message(Command("help"))
    async def help_message(message: Message, bot: Bot, actor: Actor, lang: str):
        help_text = tr(lang, "help")
        if settings.archive_index:
            help_text += "\n\n" + tr(lang, "archive_usage")
        await bot.send_message(actor.tg_id, help_text, reply_markup=_help_keyboard(settings, lang))

    @dispatcher.message(Command("privacy"))
    async def privacy(message: Message, bot: Bot, actor: Actor, lang: str):
        await bot.send_message(actor.tg_id, _privacy(services, lang))

    @dispatcher.message(Command("terms"))
    async def terms(message: Message, bot: Bot, actor: Actor, lang: str):
        await bot.send_message(actor.tg_id, _terms(services, lang))

    @dispatcher.message(Command("cancel"))
    async def cancel(message: Message, bot: Bot, actor: Actor, lang: str):
        for ident in [ident for ident, (owner, _, _) in asked.items() if owner == actor.tg_id]:
            asked.pop(ident)
        cancelled = await intake.cancel(actor)
        await bot.send_message(actor.tg_id, tr(lang, "cancelled" if cancelled else "nothing_to_cancel"))

    @dispatcher.message(Command("my"))
    async def my_tickets(message: Message, bot: Bot, actor: Actor, lang: str):
        view = await tickets.my_tickets(actor)
        rows = []
        lines = []
        summary = sorted(view.tickets, key=lambda ticket: ticket.status == "closed")[:5]
        for ticket in summary:
            item = ticket.item[:80]
            line = f"{tr(lang, ticket.kind)}: {item}"
            if ticket.status == "closed":
                line += f" ({tr(lang, 'closed')})"
            else:
                buttons = [] if ticket.shelf else [button(tr(lang, "close"), "t:x", ticket.id)]
                if ticket.kind == "found" and not ticket.shelf and settings.admin_ids:
                    buttons.append(button(tr(lang, "desk_route"), "b:i", ticket.id))
                if ticket.shelf:
                    line += " · " + tr(lang, "desk_label")
                for match, _ in [*view.matches, *view.incoming_claims]:
                    if match.state != "connected":
                        continue
                    if ticket.id == match.found_id and not match.handed_at and not ticket.shelf:
                        buttons.insert(0, button(tr(lang, "handed"), "t:r", ticket.id))
                    if ticket.id == match.lost_id and match.handed_at:
                        buttons.insert(0, button(tr(lang, "received"), "t:r", ticket.id))
                if buttons:
                    rows.append(buttons)
            lines.append(line)
        for direct in view.direct_returns:
            action = "c:h" if direct.action == "handed" else "c:r"
            label = f"{tr(lang, direct.action)} · {direct.item[:30]} · {direct.id.hex[:6]}"
            rows.append([button(label, action, direct.id)])
            if not summary:
                lines.append(direct.item[:80])
        if row := _app_button(settings, lang, "app"):
            rows.append(row)
        await bot.send_message(
            actor.tg_id, "\n".join(lines) or tr(lang, "empty"), reply_markup=keyboard(*rows) if rows else None,
        )

    @dispatcher.message(F.contact)
    async def contact(message: Message, bot: Bot, actor: Actor, lang: str):
        card = message.contact
        if card.user_id is None:
            await bot.send_message(actor.tg_id, tr(lang, "phone_invalid"))
            return
        try:
            # request_contact does not carry a match id. Core resolves the user's accepted matches.
            await tickets.share_contact(actor, None, card.phone_number, card.user_id)
        except _STATE_ERRORS:
            await bot.send_message(actor.tg_id, tr(lang, "phone_invalid"))
        else:
            await bot.send_message(actor.tg_id, tr(lang, "phone_saved"), reply_markup=ReplyKeyboardRemove())

    async def run_intake(bot: Bot, actor: Actor, lang: str, text: str | None, photo_ids: list[str]) -> IntakeReply:
        # Photos take 10-30 s: say so at once and keep "typing..." on until the reply.
        notice = None
        if photo_ids:
            with suppress(TelegramAPIError):  # the notice is a courtesy; the request must still go through
                notice = await bot.send_message(actor.tg_id, tr(lang, "working_photo"))
        try:
            async with ChatActionSender.typing(bot=bot, chat_id=actor.tg_id):
                return await intake.on_message(actor, text, await _photo_bytes(bot, photo_ids))
        finally:
            if notice:
                with suppress(TelegramAPIError):
                    await bot.delete_message(actor.tg_id, notice.message_id)

    @dispatcher.message(F.text | F.photo | F.document)
    async def intake_message(message: Message, bot: Bot, actor: Actor, lang: str):
        if messages := await collect(message):
            if any(m.document and not _image_file(m) for m in messages):
                await bot.send_message(actor.tg_id, tr(lang, "unsupported"))
                return
            text, photo_ids = _message_text(messages) or None, _photo_ids(messages)
            if photo_ids:
                while len(asked) >= 1000:  # unanswered questions must not grow without bound
                    asked.pop(next(iter(asked)))
                ident = uuid4()
                asked[ident] = (actor.tg_id, text, photo_ids)
                await bot.send_message(actor.tg_id, tr(lang, "photo_question"), reply_markup=keyboard(
                    [button(tr(lang, "photo_clean"), "f:y", ident)], [button(tr(lang, "photo_drop"), "f:n", ident)],
                ))
                return
            await _show_reply(bot, actor, await run_intake(bot, actor, lang, text, []), services)

    @dispatcher.message()
    async def unsupported(message: Message, bot: Bot, actor: Actor, lang: str):
        """Voice, video, stickers and the like: nothing is stored, published or sent to an admin."""
        await bot.send_message(actor.tg_id, tr(lang, "unsupported"))

    @dispatcher.channel_post()
    async def channel_post(message: Message, bot: Bot):
        configured = channel_id(settings.telegram_channel_id)
        if isinstance(configured, str):
            own_channel = configured.startswith("@") and (
                configured[1:].lower() == (message.chat.username or "").lower()
            )
        else:
            own_channel = configured == message.chat.id
        if not own_channel or await _is_own_post(bot, message):
            return
        if (message.text or message.caption or message.photo) and (messages := await collect(message)):
            try:
                await intake.ingest_channel_post(
                    _message_text(messages), await _photo_bytes(bot, _photo_ids(messages)),
                    external_ref=f"{message.chat.id}:{messages[0].message_id}",
                )
            except ModelError:
                # shortcut: the post is skipped, not retried; add a retry queue if outages are common
                log.warning("Channel post %s skipped: model unavailable", messages[0].message_id)

    @dispatcher.callback_query()
    async def callback(query: CallbackQuery, bot: Bot, actor: Actor, lang: str):
        parsed = parse_callback(query.data or "")
        if not parsed or not isinstance(query.message, Message):
            with suppress(TelegramBadRequest):
                await bot.answer_callback_query(query.id, text=tr(lang, "invalid"))
            return
        with suppress(TelegramBadRequest):  # expired query id: still perform the action
            await bot.answer_callback_query(query.id)
        action, ident, version = parsed

        async def edit_buttons(markup=None):
            with suppress(TelegramBadRequest):
                await bot.edit_message_reply_markup(
                    chat_id=query.message.chat.id, message_id=query.message.message_id, reply_markup=markup,
                )

        text, markup, reply = tr(lang, "done"), None, None
        try:
            if action in {"f:y", "f:n"}:
                owner, question_text, photo_ids = asked.pop(ident, (None, None, []))
                if owner != actor.tg_id:
                    raise LookupError("The photo question expired")
                photo_ids = photo_ids if action == "f:y" else []
                if question_text or photo_ids:
                    reply = await run_intake(bot, actor, lang, question_text, photo_ids)
                else:
                    text = tr(lang, "photo_dropped")
            elif action in {"d:s", "d:f"}:
                from lostfound.core.service import confirm_token

                token = confirm_token(settings.app_secret, ident, version, actor.tg_id)
                reply = await intake.on_action(
                    actor, ident, "save" if action == "d:s" else "fix", version, token,
                )
            elif action == "m:n":
                await tickets.dispute(actor, ident)
            elif action in {"c:y", "c:n"}:
                await tickets.respond_post_claim(actor, ident, action == "c:y")
            elif action == "b:i":
                ticket = await tickets.get_ticket(ident)
                if not ticket or ticket.owner_tg_id != actor.tg_id or ticket.kind != "found" or ticket.shelf:
                    raise ValueError("No current drop-off")
                text = tr(lang, "desk_guide").format(ticket=ident.hex[:8])
                if desk := services.community.desk_text(lang):
                    text += "\n" + desk
                await bot.send_message(actor.tg_id, text)
                return
            elif action in {"c:h", "c:r"}:
                text = tr(lang, "handover_question" if action == "c:h" else "return_question")
                markup = keyboard([button(tr(lang, "return_yes"), "c:H" if action == "c:h" else "c:R", ident)])
            elif action in {"c:H", "c:R", "c:x"}:
                task = {"c:H": "handed", "c:R": "received", "c:x": "dispute"}[action]
                await tickets.finish_post_claim(actor, ident, task)
                if action == "c:H":
                    text = tr(lang, "waiting")
            elif action == "m:c":
                state = await tickets.claim_match(actor, ident)
                text = tr(lang, {
                    "desk": "desk_sent", "connected": "direct_connected", "declined": "claim_declined",
                    "expired": "claim_expired", "accepted": "contact_soon",
                }.get(state, "claim_sent"))
                if state == "desk" and (desk := services.community.desk_text(lang)):
                    text += "\n" + desk
            elif action in {"m:d", "m:b"}:  # show the decline reasons, or go back; links such as "Open post" stay
                current = query.message.reply_markup.inline_keyboard if query.message.reply_markup else []
                links = [row for row in current if all(b.url for b in row)]
                if action == "m:b":
                    await edit_buttons(_claim_buttons(lang, ident, links))
                    return
                reasons = [("decline_wrong", "m:w"), ("decline_returned", "m:g")]
                if services.community.desk_text(lang):
                    reasons.append(("decline_desk", "m:k"))
                rows = [[button(tr(lang, key), code, ident)] for key, code in [*reasons, ("back", "m:b")]]
                await edit_buttons(keyboard(*rows, *links))
                return
            elif action == "m:a":
                await tickets.respond_claim(actor, ident, True)
            elif action in {"m:w", "m:g", "m:k"}:
                reason = {"m:w": "wrong", "m:g": "returned", "m:k": "desk"}[action]
                await tickets.respond_claim(actor, ident, False, reason)
            elif action == "t:r":
                ticket = await tickets.get_ticket(ident)
                text = tr(lang, "handover_question" if ticket and ticket.kind == "found" else "return_question")
                markup = keyboard([button(tr(lang, "return_yes"), "t:R", ident)])
            elif action in {"t:R", "t:x"}:
                closed = await tickets.close_ticket(actor, ident, "returned" if action == "t:R" else "owner_closed")
                if action == "t:R":
                    text = (badge(services.community, lang, "returned") or text) if closed else tr(lang, "waiting")
            elif action in {"t:y", "t:n"}:
                await tickets.answer_still_looking(actor, ident, action == "t:y")
        except LimitExceeded:  # the card keeps its buttons: Save works again once a ticket is closed
            limits = services.community.limits
            await bot.send_message(actor.tg_id, tr(lang, "limit_reached").format(
                count=limits.open_tickets_per_user, hours=limits.recreate_cooldown_hours,
            ))
            return
        except _STATE_ERRORS:
            text = tr(lang, "invalid")
        await edit_buttons()
        if reply is not None:
            await _show_reply(bot, actor, reply, services)
        else:
            body, entities = Text(text).render()
            await bot.send_message(actor.tg_id, body, entities=entities, reply_markup=markup)

    return dispatcher
