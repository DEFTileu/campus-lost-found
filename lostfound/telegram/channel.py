import asyncio
import logging
import re

from aiogram import Bot
from aiogram.exceptions import ClientDecodeError, TelegramAPIError, TelegramBadRequest
from aiogram.types import BufferedInputFile, InlineKeyboardButton, LinkPreviewOptions
from psycopg import Error as DatabaseError
from psycopg_pool import AsyncConnectionPool

from lostfound.config import Community, Settings
from lostfound.contracts import PhotoStore, TicketService
from lostfound.core import outbox
from lostfound.domain import Ticket

from .buttons import channel_id, keyboard
from .i18n import item_summary, tr
from .scheduler import wait_for_stop

log = logging.getLogger(__name__)

_CONTACTS = re.compile(
    r"\b(?:https?://|www\.|t\.me/|wa\.me/|tg://)\S+"
    r"|[\w.+-]+@[\w.-]+\.[\w-]+|@[\w]+"
    r"|(?<!\w)\+?\d(?:[ ().-]*\d){6,}(?!\w)",
    re.IGNORECASE,
)
_IDENTIFYING_TEXT = re.compile(
    r"\b(?:contact(?: me)?|call me|phone|whatsapp|my name is|name"
    r"|связь|контакты?|звоните|телефон|номер телефона|меня зовут|имя|фио"
    r"|байланыс|телефон нөмірі|менің атым|аты-жөні)\b\s*[:=]?[^.!?\n]*",
    re.IGNORECASE,
)


def _redact(text: str | None) -> str:
    return _IDENTIFYING_TEXT.sub("", _CONTACTS.sub("", text or "")).strip()


def _post_text(ticket: Ticket, lang: str) -> str:
    summary = item_summary(
        lang, ticket.kind, _redact(ticket.item), _redact(ticket.place_text),
        ticket.date_from, ticket.date_to,
    )
    original = _redact(ticket.original_text) if ticket.item_category != "id_card" else ""
    return "\n\n".join(filter(None, (summary, original)))


async def _publish(
    bot: Bot, chat: int | str, tickets: TicketService, photos: PhotoStore,
    ticket: Ticket, lang: str,
) -> None:
    is_found = ticket.kind == "found"
    prefix = "c" if is_found else "f"
    username = (await bot.me()).username
    if not username:
        raise ValueError("Telegram bot has no username")
    link = f"https://t.me/{username}?start={prefix}_{ticket.id.hex}"
    markup = keyboard([InlineKeyboardButton(text=tr(lang, "mine" if is_found else "i_found"), url=link)])
    text = _post_text(ticket, lang)
    if ticket.photo_keys and ticket.item_category != "id_card":
        photo = BufferedInputFile(await photos.get(ticket.photo_keys[0]), filename="ticket.jpg")
        message = await bot.send_photo(chat_id=chat, photo=photo, caption=text[:1024], reply_markup=markup)
    else:
        message = await bot.send_message(
            chat_id=chat, text=text[:4096], reply_markup=markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    await tickets.set_channel_message(ticket.id, message.message_id)


async def _close_post(bot: Bot, chat: int | str, ticket: Ticket, lang: str) -> None:
    text = f"✅ {tr(lang, 'returned')}\n\n{_post_text(ticket, lang)}"
    try:
        try:
            await bot.edit_message_text(
                chat_id=chat, message_id=ticket.channel_message_id, text=text[:4096],
                reply_markup=None, link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramBadRequest as error:
            if "no text" not in error.message.lower():
                raise
            # The ticket's photos can change after the channel post is published.
            await bot.edit_message_caption(
                chat_id=chat, message_id=ticket.channel_message_id,
                caption=text[:1024], reply_markup=None,
            )
    except TelegramBadRequest as error:
        if "message is not modified" not in error.message.lower():
            raise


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
                        if ticket and ticket.source != "channel":
                            if event["type"] == "ticket.closed" and ticket.channel_message_id:
                                await _close_post(bot, chat, ticket, lang)
                            elif (
                                event["type"] == "ticket.created" and ticket.status != "closed"
                                and ticket.publish_to_channel and ticket.channel_message_id is None
                            ):
                                await _publish(bot, chat, tickets, photos, ticket, lang)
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
