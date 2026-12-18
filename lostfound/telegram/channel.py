import asyncio
import logging
from datetime import UTC, datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import ClientDecodeError, TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InputMediaPhoto,
    LinkPreviewOptions,
)
from PIL import Image
from psycopg import Error as DatabaseError
from psycopg_pool import AsyncConnectionPool

from lostfound.config import Community, Settings
from lostfound.contracts import PhotoStore, TicketService
from lostfound.core import outbox
from lostfound.domain import Ticket

from ..redact import redact
from .buttons import channel_id, keyboard
from .i18n import human_dates, tr
from .scheduler import wait_for_stop

log = logging.getLogger(__name__)

def _post_text(ticket: Ticket, lang: str, community: Community, returned: bool = False) -> str:
    header = f"{'📦' if ticket.kind == 'found' else '🔎'} {tr(lang, ticket.kind).upper()}"
    id_card = ticket.item_category == "id_card" or ticket.moderation != "visible"
    title = redact(ticket.item)
    if id_card:
        title = tr(lang, "document" if ticket.item_category == "id_card" else "masked")
    place = "" if id_card else redact(ticket.place_text)
    dates = ", ".join(filter(None, (human_dates(lang, ticket.date_from, ticket.date_to), ticket.time_text)))
    facts = "\n".join(filter(None, (
        f"📍 {community.place_label(place)}" if place else "", f"🗓 {dates}" if dates else "",
    )))
    # The first line is the student's own description; later lines are answers like "не знаю".
    first = "" if id_card else redact(ticket.original_text.split("\n", 1)[0])[:200].rstrip(" ,;:-–—")
    quote = f"«{first}»" if len(first.split()) >= 2 else ""
    footer = tr(lang, "desk_label") if ticket.shelf and ticket.status != "closed" else ""
    if returned:
        day = (ticket.closed_at or datetime.now(UTC)).astimezone(ZoneInfo(community.timezone)).date()
        footer = f"✅ {tr(lang, 'returned_owner')} {human_dates(lang, day, day)}"
    return "\n\n".join(filter(None, (f"{header}\n{title[:1].upper()}{title[1:]}", facts, quote, footer)))


async def _post_buttons(bot: Bot, ticket: Ticket, lang: str):
    is_found = ticket.kind == "found"
    prefix = "c" if is_found else "f"
    username = (await bot.me()).username
    if not username:
        raise ValueError("Telegram bot has no username")
    link = f"https://t.me/{username}?start={prefix}_{ticket.id.hex}"
    return keyboard([InlineKeyboardButton(text=tr(lang, "mine" if is_found else "i_found"), url=link)])


async def _publish(
    bot: Bot, chat: int | str, tickets: TicketService, photos: PhotoStore,
    ticket: Ticket, lang: str, community: Community,
) -> None:
    markup = await _post_buttons(bot, ticket, lang)
    text = _post_text(ticket, lang, community)
    if ticket.photo_keys and ticket.item_category != "id_card" and ticket.moderation == "visible":
        photo = BufferedInputFile(await photos.get(ticket.photo_keys[0]), filename="ticket.jpg")
        message = await bot.send_photo(chat_id=chat, photo=photo, caption=text[:1024], reply_markup=markup)
    else:
        message = await bot.send_message(
            chat_id=chat, text=text[:4096], reply_markup=markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    await tickets.set_channel_message(ticket.id, message.message_id)


async def _refresh_post(bot: Bot, chat: int | str, ticket: Ticket, lang: str, community: Community) -> None:
    text = _post_text(ticket, lang, community, returned=ticket.close_reason == "returned")
    markup = None if ticket.status == "closed" else await _post_buttons(bot, ticket, lang)
    try:
        try:
            await bot.edit_message_text(
                chat_id=chat, message_id=ticket.channel_message_id, text=text[:4096],
                reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramBadRequest as error:
            if "no text" not in error.message.lower():
                raise
            # The ticket's photos can change after the channel post is published.
            await bot.edit_message_caption(
                chat_id=chat, message_id=ticket.channel_message_id,
                caption=text[:1024], reply_markup=markup,
            )
    except TelegramBadRequest as error:
        if "message is not modified" not in error.message.lower():
            raise


async def _remove_post(pool: AsyncConnectionPool, bot: Bot, chat: int | str, ticket: Ticket, lang: str) -> None:
    target = {"chat_id": chat, "message_id": ticket.channel_message_id}
    try:
        await bot.delete_message(**target)
    except TelegramBadRequest as error:  # transient errors propagate so the outbox retries
        if "message to delete not found" not in error.message.lower():
            await _redact_post(pool, bot, target, ticket, tr(lang, "masked"))
            return
    # Commit before _publish writes the replacement ID through the ticket service.
    async with pool.connection() as conn:
        await conn.execute("UPDATE tickets SET channel_message_id=NULL WHERE id=%s", (ticket.id,))
    ticket.channel_message_id = None


async def _redact_post(pool: AsyncConnectionPool, bot: Bot, target: dict, ticket: Ticket, text: str) -> None:
    try:
        await bot.edit_message_text(**target, text=text, reply_markup=None)
        return
    except TelegramBadRequest as error:
        if "message is not modified" in error.message.lower():
            return

    blank = BytesIO()
    Image.new("RGB", (320, 320), "gray").save(blank, format="JPEG")
    media = InputMediaPhoto(media=BufferedInputFile(blank.getvalue(), filename="hidden.jpg"), caption=text)
    try:
        await bot.edit_message_media(**target, media=media, reply_markup=None)
        return
    except TelegramBadRequest:
        pass

    try:
        await bot.edit_message_caption(**target, caption=text, reply_markup=None)
        reason = "Original media may still be visible"
    except TelegramBadRequest:
        reason = "Could not redact channel post"
    async with pool.connection() as conn:
        await conn.execute("""INSERT INTO audit_log(action,entity_id,details)
            VALUES('system.channel_manual',%s,jsonb_build_object('reason',%s::text,'message_id',%s::bigint))""",
            (ticket.id, reason, ticket.channel_message_id))


async def run_channel_consumer(
    pool: AsyncConnectionPool, bot: Bot, tickets: TicketService, photos: PhotoStore,
    community: Community, settings: Settings, stop: asyncio.Event,
) -> None:
    channel = settings.telegram_channel_id
    chat = channel_id(channel)
    lang = community.default_language
    while not stop.is_set():
        async with pool.connection() as conn, conn.transaction():
            event = await outbox.claim_next(conn, "channel")
            if event is not None:
                try:
                    if channel:
                        # A close and a publication for one ticket may be claimed by different workers.
                        await conn.execute(
                            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                            (f"channel:{event['entity_id']}",),
                        )
                        ticket = await tickets.get_ticket(event["entity_id"])
                        current_edit = ticket and event["type"] == "ticket.updated" and event["version"] == ticket.version
                        if ticket and ticket.channel_message_id and (
                            (ticket.moderation in ("hidden", "masked") and current_edit)
                            or (ticket.moderation == "pending" and ticket.source != "channel")
                        ):
                            await _remove_post(pool, bot, chat, ticket, lang)
                        if ticket and ticket.source != "channel" and ticket.moderation in ("visible", "masked"):
                            if ticket.channel_message_id and event["type"] in (
                                "ticket.closed", "ticket.stored", "ticket.released",
                            ):
                                await _refresh_post(bot, chat, ticket, lang, community)
                            elif (
                                event["type"] != "ticket.closed" and ticket.status != "closed"
                                and ticket.publish_to_channel and ticket.channel_message_id is None
                            ):
                                await _publish(bot, chat, tickets, photos, ticket, lang, community)
                except (
                    ClientDecodeError, TelegramAPIError, DatabaseError, LookupError, OSError, ValueError,
                ) as error:
                    name = type(error).__name__
                    log.warning("Channel delivery %s failed (%s)", event["event_id"], name)
                    await outbox.fail(conn, event["event_id"], "channel", event["attempts"], name)
                else:
                    await outbox.done(conn, event["event_id"], "channel")
        if event is None:
            await wait_for_stop(stop, 1)
