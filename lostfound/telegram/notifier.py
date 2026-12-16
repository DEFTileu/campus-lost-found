import asyncio
import logging
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    ReplyKeyboardMarkup,
)
from aiogram.utils.formatting import Text, as_list
from aiohttp import ClientConnectionError, ClientConnectorError, ConnectionTimeoutError
from psycopg_pool import AsyncConnectionPool

from lostfound.config import Community, Settings
from lostfound.domain import PublicCard

from .buttons import button, keyboard
from .i18n import item_summary, language, tr
from .scheduler import wait_for_stop

log = logging.getLogger(__name__)


def render_notification(
    template: str, payload: dict, lang: str, community: Community,
) -> tuple[Text, InlineKeyboardMarkup | ReplyKeyboardMarkup | None]:
    if template == "broadcast":
        return Text(payload["text"]), None
    text = tr(lang, template)
    if template == "confirm_receipt":
        return Text(text, " ", payload["item"]), keyboard([
            button(tr(lang, "received"), "t:R", UUID(str(payload["ticket_id"]))),
            button(tr(lang, "dispute"), "m:n", UUID(str(payload["match_id"]))),
        ])
    if template in {"match_card", "claim_card", "claim_reminder"}:
        card = PublicCard.model_validate(payload["card"])
        text = as_list(text, item_summary(
            lang, community, card.kind, card.item, card.place_text, card.date_from, card.date_to,
        ), sep="\n\n")
        if template == "match_card" and payload.get("post_url"):
            return text, keyboard([InlineKeyboardButton(
                text=tr(lang, "open_post"), url=payload["post_url"],
            )])
        if template == "match_card" and not card.claimable:
            return text, None  # owner unknown and no post link: nothing to press
        match_id = UUID(str(payload["match_id"]))
        if template == "match_card":
            return text, keyboard([button(tr(lang, "mine"), "m:c", match_id)])
        return text, keyboard([
            button(tr(lang, "accept"), "m:a", match_id),
            button(tr(lang, "decline"), "m:d", match_id),
        ])
    if template == "contacts":
        details = [value for key in ("first_name", "phone") if (value := payload.get(key))]
        text = "\n".join([text, *details])
        user_id = payload.get("tg_id")
        url = None
        if username := payload.get("username"):
            url = f"https://t.me/{username.lstrip('@')}"
        elif user_id:
            url = f"tg://user?id={int(user_id)}"
        return Text(text), keyboard([InlineKeyboardButton(text=tr(lang, "contact_link"), url=url)]) if url else None
    if template == "ask_phone":
        return Text(text), ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=tr(lang, "phone"), request_contact=True)]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
    if template == "still_looking":
        ticket_id = UUID(str(payload["ticket_id"]))
        return Text(f"{text}\n{payload['item']}"), keyboard([
            button(tr(lang, "looking_yes"), "t:y", ticket_id),
            button(tr(lang, "looking_no"), "t:n", ticket_id),
        ])
    if template in {"claim_declined", "claim_expired", "claim_reset"}:
        return Text(text), None
    raise ValueError("Unknown notification template")


async def _claim_message(pool: AsyncConnectionPool) -> dict | None:
    async with pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            """
            SELECT o.id, o.to_tg_id, o.template, o.payload, o.attempts, u.language_code
            FROM outbox_messages o LEFT JOIN users u ON u.tg_id = o.to_tg_id
            WHERE o.status = 'pending' AND o.available_at <= now()
            ORDER BY (o.template='broadcast'), o.id
            LIMIT 1 FOR UPDATE OF o SKIP LOCKED
            """
        )).fetchone()
        if row:
            # Telegram has no idempotency key. A crash after this commit must not resend.
            await conn.execute(
                "UPDATE outbox_messages SET status='unknown', attempts=attempts+1 WHERE id=%s",
                (row["id"],),
            )
        return row


async def _deliver(pool: AsyncConnectionPool, bot: Bot, community: Community, row: dict) -> None:
    status, delay = "sent", 0
    backoff = 2 ** min(row["attempts"] + 1, 11)
    lang = language(community, row["language_code"])
    try:
        text, markup = render_notification(row["template"], row["payload"], lang, community)
    except (KeyError, TypeError, ValueError):
        log.warning("Invalid Telegram notification %s", row["id"])
        status = "failed"
    else:
        try:
            body, entities = text.render()
            await bot.send_message(
                row["payload"]["channel"] if row["template"] == "broadcast" and "channel" in row["payload"] else row["to_tg_id"], body[:4096], entities=entities, reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramForbiddenError:
            status = "blocked"
        except TelegramRetryAfter as error:
            status, delay = "pending", error.retry_after or backoff
        except (TelegramServerError, ClientConnectorError, ConnectionTimeoutError):
            status, delay = "pending", backoff
        except TelegramNetworkError as error:
            original = getattr(error, "original", None) or error.__cause__ or error.__context__
            if not isinstance(original, (ClientConnectorError, ConnectionTimeoutError)):
                return
            status, delay = "pending", backoff
        except (ClientDecodeError, ClientConnectionError, TimeoutError):
            return
        except TelegramAPIError:
            log.warning("Telegram rejected notification %s", row["id"])
            status = "failed"

    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            """UPDATE outbox_messages SET status=%s,
               available_at=CASE WHEN %s='pending' THEN now()+make_interval(secs=>%s)
                                 ELSE available_at END WHERE id=%s""",
            (status, status, delay, row["id"]),
        )
        if status == "blocked" and row["to_tg_id"] > 0:
            await conn.execute(
                """INSERT INTO users (tg_id, bot_reachable) VALUES (%s, false)
                   ON CONFLICT (tg_id) DO UPDATE SET bot_reachable=false, updated_at=now()""",
                (row["to_tg_id"],),
            )


async def run_notifier(
    pool: AsyncConnectionPool, bot: Bot, community: Community, settings: Settings, stop: asyncio.Event,
) -> None:
    while not stop.is_set():
        row = await _claim_message(pool)
        if row is None:
            await wait_for_stop(stop, 1)
        else:
            await _deliver(pool, bot, community, row)
