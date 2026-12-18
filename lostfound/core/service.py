import hmac
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal
from unicodedata import normalize
from uuid import UUID

from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from ..config import Community, Settings
from ..contracts import TicketService
from ..domain import (
    Actor,
    CloseReason,
    DirectReturn,
    Draft,
    Kind,
    Match,
    MyTickets,
    PostClaimState,
    PublicCard,
    Ticket,
)
from ..redact import redact
from . import custody, outbox


class Forbidden(PermissionError):
    pass


class NotFound(LookupError):
    pass


class Conflict(ValueError):
    pass


class LimitExceeded(Conflict):
    pass


def confirm_token(app_secret: str, draft_id: UUID, version: int, owner_tg_id: int | None) -> str:
    message = f"{draft_id}:{version}:{owner_tg_id}".encode()
    return hmac.digest(app_secret.encode(), message, "sha256").hex()


def _item_key(item: str) -> str:
    return " ".join(normalize("NFKC", item).casefold().split())


def _public_card(ticket: Ticket) -> PublicCard:
    masked = ticket.moderation != "visible" or ticket.item_category == "id_card"
    has_photo = bool(ticket.photo_keys) and not masked
    return PublicCard.model_validate({
        **ticket.model_dump(),
        "ticket_id": ticket.id,
        "has_photo": has_photo,
        # Only photos already public in a channel; a student who unticked "publish" keeps them private.
        "photo_keys": ticket.photo_keys if has_photo and (
            ticket.source == "channel" or ticket.channel_message_id is not None) else [],
        "claimable": ticket.owner_tg_id is not None,
        # Other people see this card: never their raw text with phone numbers or @usernames.
        "original_text": "" if masked else redact(ticket.original_text),
        "item": "🔒" if masked else redact(ticket.item) or ticket.item_category,
        "place_text": None if masked else redact(ticket.place_text) or None,
        "channel_message_id": None if masked else ticket.channel_message_id,
    })


# Why a request waits for an admin. The Mini App admin screen shows these codes as text.
REVIEW_REASONS = {
    "photo_private": "the photo shows a face, a document or other personal data",
    "photo_unchecked": "the photo could not be checked by the model",
    "text_private": "the text has a name, phone, document number or abuse",
    "text_unchecked": "the text could not be checked by the model",
    "not_described": "the model could not describe the item",
    "document": "the item is a document or a card",
    "phone": "the text has a phone number",
    "edited": "the owner edited an already published request",
}


def review_reason(draft: Draft) -> str | None:
    """Why this draft must wait for an admin, or None to publish it right away."""
    # A model can add a hold, never override a deterministic hold.
    text = " ".join(filter(None, (draft.original_text, draft.fields.item,
                                  draft.fields.place_text, draft.photo_description)))
    if draft.needs_review:
        return draft.review_reason or "text_unchecked"
    if draft.fields.item_category == "id_card":
        return "document"
    if draft.photo_keys and not draft.photo_description:
        return "photo_unchecked"
    if re.search(
        r"\b(?:паспорт\w*|удостоверен\w*|студенческ\w*\s+билет\w*|студак\w*|"
        r"медицинск\w*\s+(?:справк|карт|документ|бланк)\w*|справк\w*|рецепт\w*|"
        r"банковск\w*\s+карт\w*|водительск\w*|куәлі[кг]\w*|анықтама\w*|"
        r"(?:kaspi|halyk|jusan)\s*(?:gold|red|card|карт\w*)|passport|prescription|clinic\s+stamp|"
        r"medical\s+(?:certificate|record|document|form|card)|"
        r"driver['’]?s\s+licen[cs]e|student\s+id|identity\s+document|(?:bank|payment|id)\s+card)\b",
        text, re.IGNORECASE,
    ):
        return "document"
    undated = re.sub(r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b", " ", text)  # "12.12.2026 14:30" is not a phone
    if any(len(re.sub(r"\D", "", span)) >= 10 for span in re.findall(r"[\d+(). -]+", undated)):
        return "phone"
    return None



def _ticket_fields(draft: Draft) -> dict:
    fields = draft.fields
    if fields.kind is None or not fields.item or not fields.item.strip():
        raise Conflict("A ticket needs a kind and an item.")
    reason = review_reason(draft)
    return {
        "kind": fields.kind,
        "moderation": "pending" if reason else "visible",
        "review_reason": reason,
        "item": fields.item.strip(),
        "item_category": fields.item_category or "other",
        "attributes": Jsonb(fields.attributes.model_dump(mode="json")),
        "place_text": fields.place_text,
        "date_from": fields.date_from,
        "date_to": fields.date_to,
        "date_status": fields.date_status or "unknown",
        "time_text": fields.time_text,
        "original_text": draft.original_text,
        "original_lang": draft.original_lang,
        "user_corrections": Jsonb(draft.user_corrections),
        "photo_keys": draft.photo_keys,
        "photo_description": draft.photo_description,
        "normalized_description": draft.normalized_description,
        "norm_status": "ok" if draft.normalized_description else "pending",
        "photo_status": (
            ("ok" if draft.photo_description else "pending") if draft.photo_keys else "none"
        ),
        "publish_to_channel": draft.publish_to_channel,
    }


async def _upsert_user(conn: AsyncConnection, actor: Actor) -> None:
    await conn.execute(
        """INSERT INTO users (tg_id, username, language_code) VALUES (%s, %s, %s)
           ON CONFLICT (tg_id) DO UPDATE SET username=EXCLUDED.username,
               language_code=COALESCE(EXCLUDED.language_code, users.language_code),
               updated_at=now()""",
        (actor.tg_id, actor.username, actor.language_code),
    )


async def _as_actor(conn: AsyncConnection, actor: Actor | None) -> None:
    if actor is not None:
        await conn.execute("SELECT set_config('lostfound.actor', %s, true)", (str(actor.tg_id),))


async def _lock_lifecycle(conn: AsyncConnection) -> None:
    # Return, edit, contact sharing and expiry can touch overlapping sets of matches.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext('lostfound'), hashtext('ticket_lifecycle'))",
    )


async def _get_ticket(conn: AsyncConnection, ticket_id: UUID) -> Ticket:
    row = await (await conn.execute("SELECT * FROM tickets WHERE id=%s", (ticket_id,))).fetchone()
    if row is None:
        raise NotFound("Ticket not found.")
    return Ticket.model_validate(row)


async def _insert_ticket(
    conn: AsyncConnection, draft: Draft, external_ref: str | None = None,
) -> Ticket | None:
    data = _ticket_fields(draft)
    data.update(owner_tg_id=draft.owner_tg_id, source=draft.channel, external_ref=external_ref)
    # Telegram's channel reference carries the message id before the created event is delivered.
    if external_ref and (ref := re.fullmatch(r"-?[0-9]+:([1-9][0-9]{0,9})", external_ref)):
        data["channel_message_id"] = int(ref[1])
    row = await (await conn.execute(
        sql.SQL("""INSERT INTO tickets ({}) VALUES ({})
                   ON CONFLICT (external_ref) DO NOTHING RETURNING *""").format(
            sql.SQL(", ").join(map(sql.Identifier, data)),
            sql.SQL(", ").join(map(sql.Placeholder, data)),
        ),
        data,
    )).fetchone()
    if row is None:
        return None
    ticket = Ticket.model_validate(row)
    await outbox.emit(conn, "ticket.created", ticket.id, ticket.version)
    return ticket


async def _offer_found(conn: AsyncConnection, lost_id: UUID, found: Ticket) -> None:
    lost = await _get_ticket(conn, lost_id)
    if (lost.kind != "lost" or not lost.owner_tg_id or lost.owner_tg_id == found.owner_tg_id
            or not lost.channel_message_id or lost.status == "closed"
            or any(t.moderation not in ("visible", "masked") for t in (lost, found))):
        return
    pair = await (await conn.execute(
        """INSERT INTO matches(lost_id,found_id,lost_version,found_version,state,reason)
           VALUES (%s,%s,%s,%s,'notified','channel_reply') RETURNING id""",
        (lost.id, found.id, lost.version, found.version),
    )).fetchone()
    await outbox.send_msg(conn, lost.owner_tg_id, "match_card", {
        "match_id": pair["id"], "card": _public_card(found).model_dump(mode="json"),
    }, f"match_card:{pair['id']}")


async def _confirmed_draft(
    conn: AsyncConnection, actor: Actor, draft_id: UUID, version: int, token: str, secret: str,
) -> tuple[Draft, UUID | None]:
    row = await (await conn.execute(
        """SELECT *, expires_at > clock_timestamp() AS active
           FROM drafts WHERE id=%s FOR UPDATE""",
        (draft_id,),
    )).fetchone()
    if row is None or not row["active"]:
        raise NotFound("Draft not found or expired.")
    if row["owner_tg_id"] != actor.tg_id:
        raise Forbidden("This draft belongs to another user.")
    if row["version"] != version:
        raise Conflict("The draft changed. Open its latest confirmation.")
    expected = confirm_token(secret, draft_id, version, actor.tg_id).encode()
    given = token.encode()
    if not hmac.compare_digest(expected, given) or not hmac.compare_digest(
        row["confirm_token_hash"] or "", sha256(given).hexdigest(),
    ):
        raise Forbidden("Invalid draft confirmation token.")
    return Draft.model_validate(row["body"]), row["ticket_id"]


async def record_handoff(conn: AsyncConnection, match_id: UUID, lost: Ticket) -> None:
    if lost.owner_tg_id is None:
        raise Conflict("No owner to confirm receipt.")
    pair = await (await conn.execute("SELECT found_id FROM matches WHERE id=%s", (match_id,))).fetchone()
    await _ensure_available(conn, pair["found_id"], match_id)
    changed = await conn.execute(
        """UPDATE matches SET handed_at=now(), updated_at=now()
           WHERE id=%s AND state='connected' AND handed_at IS NULL RETURNING handed_at""", (match_id,),
    )
    if handover := await changed.fetchone():
        await conn.execute("""UPDATE tickets SET status='open',stale_since=NULL,last_confirmed_at=now()
            WHERE id IN (SELECT lost_id FROM matches WHERE id=%s UNION SELECT found_id FROM matches WHERE id=%s)
            AND status='stale_check'""", (match_id, match_id))
        await outbox.send_msg(conn, lost.owner_tg_id, "confirm_receipt",
                              {"ticket_id": lost.id, "item": lost.item, "match_id": match_id},
                              f"receipt:{match_id}:{handover['handed_at'].isoformat()}")
        await conn.execute(
            "INSERT INTO audit_log(actor_tg_id,action,entity_id) VALUES(lf_actor(),'match.handed',%s)",
            (match_id,),
        )


async def _close_tickets(
    conn: AsyncConnection, ids: list[UUID], reason: CloseReason, now: datetime,
) -> list[Ticket]:
    rows = await (await conn.execute(
        """UPDATE tickets SET status='closed', close_reason=%s, closed_at=%s,
               updated_at=%s, stale_since=NULL
           WHERE id=ANY(%s) AND status <> 'closed' RETURNING *""",
        (reason, now, now, ids),
    )).fetchall()
    if rows:
        closed = [row["id"] for row in rows]
        await conn.execute(
            """UPDATE matches SET state='void', updated_at=%s
               WHERE (lost_id=ANY(%s) OR found_id=ANY(%s))
                 AND state IN ('notified', 'silent', 'claimed', 'accepted', 'connected')""",
            (now, closed, closed),
        )
    tickets = {row["id"]: Ticket.model_validate(row) for row in rows}
    for ticket in tickets.values():
        await outbox.emit(conn, "ticket.closed", ticket.id, ticket.version)
    return [tickets[ticket_id] for ticket_id in ids if ticket_id in tickets]


async def confirm_return(conn: AsyncConnection, pair: dict, now: datetime) -> list[Ticket]:
    changed = await conn.execute(
        "UPDATE matches SET state='returned', updated_at=%s WHERE id=%s AND state='connected' AND handed_at IS NOT NULL",
        (now, pair["id"]),
    )
    if not changed.rowcount:
        return []
    return await _close_tickets(conn, [pair["lost_id"], pair["found_id"]], "returned", now)


async def _get_match(
    conn: AsyncConnection, match_id: UUID,
) -> tuple[dict, Ticket, Ticket]:
    row = await (await conn.execute(
        "SELECT * FROM matches WHERE id=%s FOR UPDATE", (match_id,),
    )).fetchone()
    if row is None:
        raise NotFound("Match not found.")
    return row, await _get_ticket(conn, row["lost_id"]), await _get_ticket(conn, row["found_id"])


def _require_active_match(lost: Ticket, found: Ticket) -> None:
    if any(t.moderation in ("hidden", "pending") for t in (lost, found)):
        raise Conflict("This report is not available.")
    if lost.status == "closed" or found.status == "closed" or found.owner_tg_id is None:
        raise Conflict("This match is no longer available for claims.")


# The bot answers in the language the student wrote their latest request in, not Telegram's UI language.
_STUDENT_LANGUAGE = """
    SELECT lang FROM (
        SELECT original_lang AS lang, created_at FROM tickets WHERE owner_tg_id = %(tg_id)s
        UNION ALL
        SELECT body->>'original_lang', created_at FROM drafts WHERE owner_tg_id = %(tg_id)s
    ) requests ORDER BY created_at DESC LIMIT 1
"""


def _claim_status(state: str, found: Ticket) -> PostClaimState:
    if state in ("declined", "expired"):
        return state
    if found.shelf:
        return "desk"
    return "connected" if state == "connected" else "pending"


async def _post_claim(conn: AsyncConnection, claim_id: UUID) -> tuple[dict, Ticket]:
    claim = await (await conn.execute(
        "SELECT * FROM post_claims WHERE id=%s FOR UPDATE", (claim_id,),
    )).fetchone()
    if not claim:
        raise NotFound("No such request.")
    found = await _get_ticket(conn, claim["found_id"])
    if (found.status == "closed" or found.version != claim["found_version"]
            or found.moderation in ("pending", "hidden")):
        raise Conflict("Stale claim.")
    return claim, found


async def _answer_post(conn: AsyncConnection, claim: dict, accept: bool) -> bool:
    state = "connected" if accept else "declined"
    if claim["state"] == state:
        return False
    if claim["state"] != "pending":
        raise Conflict("This request is no longer active.")
    if claim["match_id"]:
        pair, lost, found = await _get_match(conn, claim["match_id"])
        _require_active_match(lost, found)
        if pair["state"] not in ("silent", "notified"):
            raise Conflict("Stale pair.")
        await conn.execute("UPDATE matches SET state=%s,updated_at=now() WHERE id=%s", (state, pair["id"]))
    await conn.execute("UPDATE post_claims SET state=%s WHERE id=%s", (state, claim["id"]))
    return True


async def _ensure_available(conn: AsyncConnection, found_id: UUID, current: UUID | None, reserve: bool = False) -> None:
    other = await (await conn.execute(
        """SELECT id FROM matches WHERE found_id=%s AND id IS DISTINCT FROM %s AND state='connected'
             AND (%s OR handed_at IS NOT NULL)
           UNION ALL SELECT id FROM post_claims WHERE found_id=%s AND id IS DISTINCT FROM %s AND state='connected'
             AND match_id IS NULL AND (%s OR handed_at IS NOT NULL)""",
        (found_id, current, reserve, found_id, current, reserve),
    )).fetchone()
    if other:
        raise Conflict("This item already has a recipient.")


def _can_claim_post(ticket: Ticket) -> bool:
    return (
        ticket.kind == "found" and ticket.status != "closed" and ticket.owner_tg_id is not None
        and ticket.publish_to_channel and ticket.channel_message_id is not None
        and ticket.moderation in ("visible", "masked")
    )


async def _posted_find(conn: AsyncConnection, ticket_id: UUID) -> Ticket:
    row = await (await conn.execute(
        "SELECT * FROM tickets WHERE id=%s FOR UPDATE", (ticket_id,),
    )).fetchone()
    if not row:
        raise NotFound("No such find.")
    found = Ticket.model_validate(row)
    if not _can_claim_post(found):
        raise Conflict("This find is no longer published.")
    return found


async def _notify_finder(conn: AsyncConnection, found: Ticket, claim_id: UUID, template: str) -> None:
    await outbox.send_msg(conn, found.owner_tg_id, template, {
        "claim_id": claim_id, "item": _public_card(found).item,
        "channel_message_id": found.channel_message_id,
    }, f"{template}:{claim_id}")


def _message_key(match: dict, to: int, template: str) -> str:
    # A claim opened again after an edit needs its own notifications.
    claimed_at = match["claimed_at"] or match["created_at"]
    return f"{template}:{match['id']}:{claimed_at.isoformat()}:{to}"


async def _match_message(
    conn: AsyncConnection, match: dict, to: int | None, template: str, **payload,
) -> None:
    if to is not None:
        key = _message_key(match, to, template)
        await outbox.send_msg(conn, to, template, {"match_id": match["id"], **payload}, key)


def _contact(row: dict) -> dict:
    if row["username"]:
        return {"username": row["username"]}
    return {"phone": row["phone"]} if row["phone"] else {}


async def _connect_match(
    conn: AsyncConnection, match: dict, lost: Ticket, found: Ticket, *, ask: bool,
) -> None:
    if found.shelf or found.status == "closed":
        return
    contacts = dict.fromkeys((lost.owner_tg_id, found.owner_tg_id), None)
    rows = await (await conn.execute(
        "SELECT tg_id, username, phone FROM users WHERE tg_id=ANY(%s)",
        (list(contacts),),
    )).fetchall()
    contacts.update((r["tg_id"], _contact(r)) for r in rows)
    lost_contact, found_contact = contacts[lost.owner_tg_id], contacts[found.owner_tg_id]
    if lost_contact and found_contact:
        await conn.execute(
            "UPDATE matches SET state='connected', updated_at=clock_timestamp() WHERE id=%s",
            (match["id"],),
        )
        await _match_message(conn, match, lost.owner_tg_id, "contacts", **found_contact)
        await _match_message(conn, match, found.owner_tg_id, "contacts", **lost_contact)
    elif ask:
        for owner, contact in contacts.items():
            if not contact:
                await _match_message(conn, match, owner, "ask_phone")


class _TicketService:
    def __init__(self, pool: AsyncConnectionPool, community: Community, settings: Settings):
        self.pool = pool
        self.community = community
        self.limits = community.limits
        self.secret = settings.app_secret
        self.admins = settings.admin_ids

    async def upsert_user(self, actor: Actor) -> None:
        async with self.pool.connection() as conn:
            await _upsert_user(conn, actor)

    async def student_language(self, tg_id: int) -> str | None:
        """Language of the student's latest ticket or draft; None for a student with no requests yet."""
        async with self.pool.connection() as conn:
            row = await (await conn.execute(f"SELECT ({_STUDENT_LANGUAGE}) AS lang", {"tg_id": tg_id})).fetchone()
        return row["lang"]

    async def save_draft(self, draft: Draft) -> tuple[Draft, str]:
        version = 1
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                """INSERT INTO drafts (id, owner_tg_id, body, expires_at)
                   VALUES (%s, %s, %s, now() + interval '24 hours') ON CONFLICT (id) DO NOTHING""",
                (draft.id, draft.owner_tg_id, Jsonb({})),
            )
            row = await (await conn.execute(
                "SELECT owner_tg_id, version, body, ticket_id FROM drafts WHERE id=%s FOR UPDATE",
                (draft.id,),
            )).fetchone()
            if row["owner_tg_id"] != draft.owner_tg_id:
                raise Forbidden("This draft belongs to another user.")
            if row["ticket_id"] is not None:
                raise Conflict("This draft has already been saved as a ticket.")
            if row["body"]:
                version = row["version"] + 1
            saved = draft.model_copy(update={"version": version})
            token = confirm_token(self.secret, saved.id, version, saved.owner_tg_id)
            await conn.execute(
                """UPDATE drafts SET version=%s, body=%s, confirm_token_hash=%s,
                       expires_at=clock_timestamp() + interval '24 hours' WHERE id=%s""",
                (version, Jsonb(saved.model_dump(mode="json")), sha256(token.encode()).hexdigest(),
                 saved.id),
            )
        return saved, token

    async def get_draft(self, draft_id: UUID) -> Draft | None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT body FROM drafts WHERE id=%s AND expires_at > now()", (draft_id,),
            )).fetchone()
        return Draft.model_validate(row["body"]) if row else None

    async def create_ticket(
        self, actor: Actor, draft_id: UUID, draft_version: int, confirm_token: str,
    ) -> Ticket:
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            draft, committed_id = await _confirmed_draft(
                conn, actor, draft_id, draft_version, confirm_token, self.secret,
            )
            if draft.ticket_id is not None or draft.channel == "channel":
                raise Conflict("This draft cannot create a personal ticket.")
            if committed_id is not None:
                return await _get_ticket(conn, committed_id)

            data = _ticket_fields(draft)
            await _upsert_user(conn, actor)
            await conn.execute("SELECT tg_id FROM users WHERE tg_id=%s FOR UPDATE", (actor.tg_id,))
            active = await (await conn.execute(
                "SELECT count(*) AS total FROM tickets WHERE owner_tg_id=%s AND status <> 'closed'",
                (actor.tg_id,),
            )).fetchone()
            if active["total"] >= self.limits.open_tickets_per_user:
                raise LimitExceeded(
                    f"You can have at most {self.limits.open_tickets_per_user} open tickets.",
                )
            cooldown = timedelta(hours=self.limits.recreate_cooldown_hours)
            recent = await (await conn.execute(
                """SELECT item FROM tickets WHERE owner_tg_id=%s AND kind=%s AND item_category=%s
                   AND status='closed' AND closed_at > clock_timestamp() - %s""",
                (actor.tg_id, data["kind"], data["item_category"], cooldown),
            )).fetchall()
            if any(_item_key(row["item"]) == _item_key(data["item"]) for row in recent):
                raise LimitExceeded(
                    "Wait until the cooldown ends before recreating this ticket "
                    f"({self.limits.recreate_cooldown_hours} hours after closing).",
                )
            ticket = await _insert_ticket(conn, draft)
            assert ticket is not None
            if draft.reply_to_lost_id and ticket.kind == "found":
                await _offer_found(conn, draft.reply_to_lost_id, ticket)
            await conn.execute("UPDATE drafts SET ticket_id=%s WHERE id=%s", (ticket.id, draft_id))
            return ticket

    async def edit_ticket(
        self, actor: Actor, draft_id: UUID, draft_version: int, confirm_token: str,
    ) -> Ticket:
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            draft, committed_id = await _confirmed_draft(
                conn, actor, draft_id, draft_version, confirm_token, self.secret,
            )
            if draft.ticket_id is None:
                raise Conflict("An edit draft needs a target ticket.")
            ticket = await _get_ticket(conn, draft.ticket_id)
            if ticket.owner_tg_id != actor.tg_id:
                raise Forbidden("Only the owner can edit this ticket.")
            if committed_id is not None:
                return ticket
            if ticket.status == "closed" or ticket.shelf:
                raise Conflict("This ticket is closed or held at the desk.")
            if await (await conn.execute(
                "SELECT 1 FROM post_claims WHERE found_id=%s AND handed_at IS NOT NULL", (ticket.id,),
            )).fetchone():
                raise Conflict("Wait for the recipient to confirm.")
            data = _ticket_fields(draft)
            if ticket.kind != data["kind"]:
                raise Conflict("An edit cannot change a lost ticket into a found ticket or vice versa.")
            if ticket.moderation != "visible" or ticket.channel_message_id:
                data["moderation"] = "hidden" if ticket.moderation == "hidden" else "pending"
                data["review_reason"] = data["review_reason"] or "edited"
            current = ticket.model_dump()
            changes = {
                key: value for key, value in data.items()
                if current[key] != (value.obj if isinstance(value, Jsonb) else value)
            }
            if changes:
                row = await (await conn.execute(
                    sql.SQL("""UPDATE tickets SET {}, version=version+1, updated_at=clock_timestamp()
                               WHERE id=%s RETURNING *""").format(
                        sql.SQL(", ").join(
                            sql.SQL("{}=%s").format(sql.Identifier(key)) for key in changes
                        ),
                    ),
                    (*changes.values(), ticket.id),
                )).fetchone()
                ticket = Ticket.model_validate(row)
                if changes.keys() - {"publish_to_channel", "original_lang"}:
                    await self._reset_claims(conn, ticket.id)
                await outbox.emit(conn, "ticket.updated", ticket.id, ticket.version)
            await conn.execute("UPDATE drafts SET ticket_id=%s WHERE id=%s", (ticket.id, draft_id))
            return ticket

    async def _reset_claims(self, conn: AsyncConnection, ticket_id: UUID) -> None:
        rows = await (await conn.execute(
            """WITH reset AS (
                   UPDATE matches SET state='notified', reminded_at=NULL, accepted_at=NULL,
                       updated_at=clock_timestamp()
                   WHERE state IN ('claimed','accepted') AND (lost_id=%s OR found_id=%s)
                   RETURNING id, lost_id, found_id, claimed_at, created_at
               )
               SELECT reset.*, l.owner_tg_id AS lost_owner, f.owner_tg_id AS found_owner
               FROM reset JOIN tickets l ON l.id=reset.lost_id
                          JOIN tickets f ON f.id=reset.found_id""",
            (ticket_id, ticket_id),
        )).fetchall()
        for row in rows:
            await _match_message(conn, row, row["lost_owner"], "claim_reset")
            await _match_message(conn, row, row["found_owner"], "claim_reset")

    async def ingest_channel_ticket(self, draft: Draft, external_ref: str) -> Ticket | None:
        draft = draft.model_copy(update={
            "owner_tg_id": None, "channel": "channel", "publish_to_channel": False,
        })
        async with self.pool.connection() as conn, conn.transaction():
            return await _insert_ticket(conn, draft, external_ref)

    async def get_ticket(self, ticket_id: UUID) -> Ticket | None:
        async with self.pool.connection() as conn:
            try:
                return await _get_ticket(conn, ticket_id)
            except NotFound:
                return None

    async def my_tickets(self, actor: Actor) -> MyTickets:
        async with self.pool.connection() as conn:
            rows = await (await conn.execute(
                "SELECT * FROM tickets WHERE owner_tg_id=%s ORDER BY created_at DESC, id DESC",
                (actor.tg_id,),
            )).fetchall()
            pairs = await (await conn.execute(
                """SELECT m.*, l.owner_tg_id AS lost_owner, to_jsonb(l) AS lost_ticket,
                              to_jsonb(f) AS found_ticket
                   FROM matches m JOIN tickets l ON l.id=m.lost_id
                                  JOIN tickets f ON f.id=m.found_id
                   WHERE (m.state='connected' OR (l.moderation IN ('visible','masked')
                          AND f.moderation IN ('visible','masked')))
                     AND ((l.owner_tg_id=%s AND m.state NOT IN ('rejected_rule','judged_no','void'))
                      OR (f.owner_tg_id=%s AND (f.shelf IS NULL OR m.state NOT IN ('claimed','accepted'))
                          AND m.state IN
                          ('claimed','accepted','connected','declined','returned','expired')))
                   ORDER BY m.updated_at DESC, m.id""",
                (actor.tg_id, actor.tg_id),
            )).fetchall()

            direct = await (await conn.execute(
                """SELECT c.id,t.item,CASE WHEN c.handed_at IS NULL THEN 'handed' ELSE 'received' END AS action
                   FROM post_claims c JOIN tickets t ON t.id=c.found_id
                   WHERE c.state='connected' AND c.match_id IS NULL AND t.status <> 'closed'
                     AND t.shelf IS NULL AND c.found_version=t.version
                     AND ((t.owner_tg_id=%s AND c.handed_at IS NULL)
                       OR (c.claimant_id=%s AND c.handed_at IS NOT NULL))""", (actor.tg_id, actor.tg_id),
            )).fetchall()
            # Show only the contact shared for this claim, never a later profile or phone.
            keys = [_message_key(row, actor.tg_id, "contacts") for row in pairs if row["state"] == "connected"]
            contacts = {}
            if keys:
                shared = await (await conn.execute(
                    """SELECT dedupe_key, payload FROM outbox_messages
                       WHERE to_tg_id=%s AND template='contacts' AND dedupe_key=ANY(%s)""",
                    (actor.tg_id, keys),
                )).fetchall()
                for message in shared:
                    payload = message["payload"]
                    contacts[message["dedupe_key"]] = (
                        "@" + payload["username"] if payload.get("username") else payload.get("phone")
                    )

        matches, incoming = [], []
        for row in pairs:
            match = Match.model_validate(row).model_copy(update={"reason": None})
            if match.state == "connected":
                match.contact = contacts.get(_message_key(row, actor.tg_id, "contacts"))
            if row["lost_owner"] == actor.tg_id:
                matches.append((match, _public_card(Ticket.model_validate(row["found_ticket"]))))
            else:
                incoming.append((match, _public_card(Ticket.model_validate(row["lost_ticket"]))))
        return MyTickets(
            direct_returns=[DirectReturn.model_validate(row) for row in direct],
            tickets=[Ticket.model_validate(row) for row in rows],
            matches=matches,
            incoming_claims=incoming,
        )

    async def feed(self, kind: Kind | None, before: datetime | None, limit: int,
                   q: str = "", offset: int = 0) -> list[PublicCard]:
        async with self.pool.connection() as conn:
            # Search the same redacted values the caller sees. A private substring must
            # not change the result set, even when it occurs in a matching raw row.
            params = (kind, kind, before, before)
            sql_text = """SELECT * FROM tickets WHERE status='open' AND moderation IN ('visible','masked')
                          AND (%s::text IS NULL OR kind=%s)
                          AND (%s::timestamptz IS NULL OR created_at < %s)
                          ORDER BY created_at DESC, id DESC"""
            if not q:
                rows = await (await conn.execute(
                    sql_text + " LIMIT %s OFFSET %s", (*params, limit, offset),
                )).fetchall()
                return [_public_card(Ticket.model_validate(row)) for row in rows]
            cards = []
            needle = q.casefold()
            async with conn.cursor(name="feed_search") as cursor:
                await cursor.execute(sql_text, params)
                async for row in cursor:
                    card = _public_card(Ticket.model_validate(row))
                    location = self.community.place_label(card.place_text) if card.place_text else ""
                    if needle not in f"{card.item} {location} {card.original_text}".casefold():
                        continue
                    if offset:
                        offset -= 1
                        continue
                    cards.append(card)
                    if len(cards) == limit:
                        break
            return cards

    async def close_ticket(
        self, actor: Actor | None, ticket_id: UUID, reason: CloseReason,
    ) -> list[Ticket]:
        if (actor is None) != (reason == "expired"):
            raise Forbidden("Expiration is a system action.")
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            ticket = await _get_ticket(conn, ticket_id)
            now = datetime.now(UTC)
            if actor is not None:
                pairs = await (await conn.execute(
                    """SELECT m.id, m.handed_at, m.lost_id, m.found_id FROM matches m
                       JOIN tickets peer ON peer.id = CASE
                           WHEN m.lost_id=%s THEN m.found_id ELSE m.lost_id END
                       WHERE (m.lost_id=%s OR m.found_id=%s)
                         AND (m.state='connected' OR (%s AND m.state='returned'))
                         AND (%s OR peer.owner_tg_id=%s)
                       FOR UPDATE OF m""",
                    (ticket_id, ticket_id, ticket_id, ticket.status == "closed",
                     ticket.owner_tg_id == actor.tg_id, actor.tg_id),
                )).fetchall()
                if ticket.owner_tg_id != actor.tg_id and not pairs:
                    raise Forbidden("Only the owner or a connected participant can close this ticket.")
                if ticket.status == "closed":
                    return []
                if reason == "owner_closed" and (
                    any(p["handed_at"] for p in pairs) or actor.tg_id != ticket.owner_tg_id
                ):
                    raise Conflict("Cannot close this ticket.")
                handing = await (await conn.execute(
                    "SELECT 1 FROM post_claims WHERE found_id=%s AND handed_at IS NOT NULL",
                    (ticket.id,),
                )).fetchone()
                if ticket.shelf or handing:
                    raise Conflict("This item is held or awaiting confirmation.")
                if reason == "returned":
                    if not pairs:
                        raise Conflict("A connected match is required.")
                    if len(pairs) > 1:
                        raise Conflict("Several connected matches exist for this ticket.")
                    pair = pairs[0]
                    found = await _get_ticket(conn, pair["found_id"])
                    lost = await _get_ticket(conn, pair["lost_id"])
                    if found.shelf:
                        raise Conflict("Release at the desk first.")
                    if actor.tg_id == found.owner_tg_id:
                        await record_handoff(conn, pair["id"], lost)
                        return []
                    if actor.tg_id != lost.owner_tg_id or not pair["handed_at"]:
                        raise Conflict("Wait for the finder to hand over the item.")
                    return await confirm_return(conn, pair, now)
            return await _close_tickets(conn, [ticket_id], reason, now)

    async def dispute(self, actor: Actor, match_id: UUID) -> None:
        async with self.pool.connection() as conn, conn.transaction():
            await _lock_lifecycle(conn)
            await _as_actor(conn, actor)
            match, lost, _ = await _get_match(conn, match_id)
            if lost.owner_tg_id != actor.tg_id:
                raise Forbidden("Owner only.")
            if match["state"] != "connected" or not match["handed_at"]:
                raise Conflict("No handover pending.")
            if not match["disputed_at"]:
                await conn.execute("UPDATE matches SET disputed_at=now() WHERE id=%s", (match_id,))
                await conn.execute("""INSERT INTO audit_log(actor_tg_id,action,entity_id)
                    VALUES(lf_actor(),'match.disputed',%s)""", (match_id,))

    async def answer_still_looking(self, actor: Actor, ticket_id: UUID, yes: bool) -> Ticket:
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            ticket = await _get_ticket(conn, ticket_id)
            if ticket.owner_tg_id != actor.tg_id:
                raise Forbidden("Only the owner can answer for this ticket.")
            if ticket.status != "stale_check":
                raise Conflict("This ticket is not waiting for confirmation.")
            now = datetime.now(UTC)
            if not yes:
                return (await _close_tickets(conn, [ticket_id], "owner_closed", now))[0]
            row = await (await conn.execute(
                """UPDATE tickets SET status='open', stale_since=NULL, last_confirmed_at=%s,
                       updated_at=%s WHERE id=%s RETURNING *""",
                (now, now, ticket_id),
            )).fetchone()
            return Ticket.model_validate(row)

    async def claim_post(self, actor: Actor, ticket_id: UUID) -> PostClaimState:
        async with self.pool.connection() as conn, conn.transaction():
            await _lock_lifecycle(conn)
            await _as_actor(conn, actor)
            found = await _posted_find(conn, ticket_id)
            if actor.tg_id == found.owner_tg_id:
                raise Forbidden("Cannot claim your own find.")
            await _ensure_available(conn, found.id, None)
            await _upsert_user(conn, actor)
            previous = await (await conn.execute(
                """SELECT m.state FROM matches m JOIN tickets l ON l.id=m.lost_id
                   WHERE m.found_id=%s AND l.owner_tg_id=%s AND m.found_version=%s
                     AND m.state IN ('claimed','accepted','connected','declined','expired')
                   ORDER BY m.updated_at DESC LIMIT 1""", (found.id, actor.tg_id, found.version),
            )).fetchone()
            if previous:
                return _claim_status(previous["state"], found)
            key = (found.id, found.version, actor.tg_id)
            existing = await (await conn.execute(
                """SELECT state FROM post_claims
                   WHERE found_id=%s AND found_version=%s AND claimant_id=%s""", key,
            )).fetchone()
            if existing:
                return _claim_status(existing["state"], found)
            claim = await (await conn.execute(
                """INSERT INTO post_claims (found_id, found_version, claimant_id)
                   VALUES (%s, %s, %s) RETURNING id""", key,
            )).fetchone()
            if found.shelf:
                if not self.admins:
                    raise Conflict("The desk is unavailable.")
                await custody.request(conn, found, claim["id"], True, self.admins)
                return "desk"
            await _notify_finder(conn, found, claim["id"], "direct_request")
            return "pending"

    async def respond_post_claim(self, actor: Actor, claim_id: UUID, accept: bool) -> None:
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            claim, found = await _post_claim(conn, claim_id)
            if found.owner_tg_id != actor.tg_id or found.shelf:
                raise Forbidden("Only the current custodian can answer.")
            if not _can_claim_post(found):
                raise Conflict("This post is no longer active.")
            await _ensure_available(conn, found.id, claim["id"])
            if not await _answer_post(conn, claim, accept):
                return
            owner = claim["claimant_id"]
            if not accept:
                await outbox.send_msg(conn, owner, "claim_declined", {}, f"direct_declined:{claim_id}")
                return
            claimant = await (await conn.execute(
                "SELECT username FROM users WHERE tg_id=%s", (owner,),
            )).fetchone()
            for recipient, peer, username in (
                (owner, actor.tg_id, actor.username), (actor.tg_id, owner, claimant["username"]),
            ):
                profile = {"username": username} if username else {"tg_id": peer}
                details = {"item": _public_card(found).item, **profile}
                if recipient == actor.tg_id and not claim["match_id"]:
                    details["claim_id"] = claim["id"]
                await outbox.send_msg(conn, recipient, "direct_contact", details,
                                      f"direct_contact:{claim_id}:{recipient}")

    async def finish_post_claim(
        self, actor: Actor, claim_id: UUID, action: Literal["handed", "received", "dispute"],
    ) -> None:
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            claim, found = await _post_claim(conn, claim_id)
            if found.shelf or claim["state"] != "connected" or claim["match_id"]:
                raise Conflict("Use the current handover.")
            if action == "handed":
                if actor.tg_id != found.owner_tg_id:
                    raise Forbidden("Only the finder can hand over this item.")
                await _ensure_available(conn, found.id, claim["id"])
                await custody.handoff(conn, claim, found)
                return
            if actor.tg_id != claim["claimant_id"]:
                raise Forbidden("Only the recipient can confirm.")
            if not claim["handed_at"]:
                raise Conflict("Wait for handover.")
            if action == "received":
                await _close_tickets(conn, [found.id], "returned", datetime.now(UTC))
            elif action == "dispute":
                await conn.execute(
                    "UPDATE post_claims SET disputed_at=coalesce(disputed_at,now()) WHERE id=%s", (claim_id,),
                )
            else:
                raise Conflict("Unknown action.")

    async def answer_desk_claim(self, actor: Actor, claim_id: UUID, direct: bool, accept: bool) -> None:
        if actor.tg_id not in self.admins:
            raise Forbidden("Desk staff only.")
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            if direct:
                claim, found = await _post_claim(conn, claim_id)
                owner = claim["claimant_id"]
            else:
                claim, lost, found = await _get_match(conn, claim_id)
                _require_active_match(lost, found)
                owner = lost.owner_tg_id
            if not found.shelf or not owner or owner == actor.tg_id:
                raise Conflict("Not a current desk request.")
            if accept:
                await _ensure_available(conn, found.id, claim["id"], reserve=True)
            if direct:
                if not await _answer_post(conn, claim, accept):
                    return
            else:
                if claim["state"] != "claimed":
                    raise Conflict("Already answered.")
                await conn.execute(
                    "UPDATE matches SET state=%s,updated_at=now() WHERE id=%s",
                    ("connected" if accept else "declined", claim_id),
                )
            await outbox.send_msg(
                conn, owner, "desk_ready" if accept else "desk_declined",
                {"ticket": found.id.hex[:8], "code": claim["id"].hex[:6]},
                f"desk_answer:{claim_id}:{claim.get('claimed_at') or claim['created_at']}",
            )

    async def claim_match(self, actor: Actor, match_id: UUID) -> PostClaimState:
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            match, lost, found = await _get_match(conn, match_id)
            if lost.owner_tg_id != actor.tg_id:
                raise Forbidden("Only the owner of the lost ticket can claim this match.")
            _require_active_match(lost, found)
            if match["state"] in ("claimed", "accepted", "connected"):
                return _claim_status(match["state"], found)
            await _ensure_available(conn, found.id, match["id"])
            if match["state"] not in ("notified", "silent"):
                raise Conflict("This match is not available for claims.")
            direct = await (await conn.execute(
                """SELECT * FROM post_claims WHERE found_id=%s AND found_version=%s AND claimant_id=%s
                   FOR UPDATE""", (found.id, found.version, actor.tg_id),
            )).fetchone()
            if direct:
                if direct["match_id"] is None and not direct["handed_at"]:
                    await conn.execute("UPDATE post_claims SET match_id=%s WHERE id=%s", (match_id, direct["id"]))
                    if direct["state"] != "pending":
                        await conn.execute("UPDATE matches SET state=%s,updated_at=now() WHERE id=%s",
                                           (direct["state"], match_id))
                return _claim_status(direct["state"], found)
            await _upsert_user(conn, actor)
            match = await (await conn.execute(
                """UPDATE matches SET state='claimed', claimed_at=clock_timestamp(),
                       reminded_at=NULL, accepted_at=NULL, updated_at=clock_timestamp()
                   WHERE id=%s RETURNING *""", (match_id,),
            )).fetchone()
            if found.shelf:
                if not self.admins:
                    raise Conflict("The desk is unavailable.")
                await custody.request(conn, found, match["id"], False, self.admins)
                return "desk"
            await _match_message(
                conn, match, found.owner_tg_id, "claim_card", card=_public_card(lost).model_dump(mode="json"),
            )
            return "pending"

    async def respond_claim(
        self, actor: Actor, match_id: UUID, accept: bool, reason: Literal["wrong", "returned", "desk"] | None = None,
    ) -> None:
        """The finder shares contact or declines; a decline reason goes to the owner."""
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            match, lost, found = await _get_match(conn, match_id)
            if found.shelf or found.owner_tg_id != actor.tg_id:
                raise Forbidden("Only the owner of the found ticket can answer this claim.")
            _require_active_match(lost, found)
            if (accept and match["state"] in ("accepted", "connected")) or (
                not accept and match["state"] == "declined"
            ):
                return
            if match["state"] != "claimed":
                raise Conflict("This match is not waiting for a claim response.")
            await _ensure_available(conn, found.id, match["id"])
            await _upsert_user(conn, actor)
            if not accept:
                await conn.execute(
                    "UPDATE matches SET state='declined', updated_at=clock_timestamp() WHERE id=%s",
                    (match_id,),
                )
                await _match_message(conn, match, lost.owner_tg_id, "claim_declined", reason=reason)
                return
            await conn.execute(
                """UPDATE matches SET state='accepted', accepted_at=clock_timestamp(),
                       updated_at=clock_timestamp() WHERE id=%s""",
                (match_id,),
            )
            await _connect_match(conn, match, lost, found, ask=True)

    async def share_contact(
        self, actor: Actor, match_id: UUID | None, phone: str, contact_user_id: int,
    ) -> None:
        if actor.tg_id != contact_user_id:
            raise Forbidden("Share your own Telegram contact.")
        if not phone.strip():
            raise Conflict("The shared contact needs a phone number.")
        async with self.pool.connection() as conn, conn.transaction():
            await _as_actor(conn, actor)
            await _lock_lifecycle(conn)
            if match_id is not None:
                match, lost, found = await _get_match(conn, match_id)
                if actor.tg_id not in (lost.owner_tg_id, found.owner_tg_id):
                    raise Forbidden("Only a participant can share a contact for this match.")
            await _upsert_user(conn, actor)
            await conn.execute(
                "UPDATE users SET phone=%s, updated_at=clock_timestamp() WHERE tg_id=%s",
                (phone.strip(), actor.tg_id),
            )
            if match_id is not None and match["state"] == "accepted":
                await _connect_match(conn, match, lost, found, ask=False)
            elif match_id is None:
                rows = await (await conn.execute(
                    """SELECT m.id FROM matches m JOIN tickets l ON l.id=m.lost_id
                                                  JOIN tickets f ON f.id=m.found_id
                       WHERE m.state='accepted' AND %s IN (l.owner_tg_id, f.owner_tg_id)""",
                    (actor.tg_id,),
                )).fetchall()
                for row in rows:
                    match, lost, found = await _get_match(conn, row["id"])
                    await _connect_match(conn, match, lost, found, ask=False)

    async def set_channel_message(self, ticket_id: UUID, message_id: int) -> None:
        async with self.pool.connection() as conn:
            result = await conn.execute(
                """UPDATE tickets SET channel_message_id=%s, updated_at=clock_timestamp()
                   WHERE id=%s""",
                (message_id, ticket_id),
            )
            if not result.rowcount:
                raise NotFound("Ticket not found.")

    async def mark_unreachable(self, tg_id: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                """INSERT INTO users (tg_id, bot_reachable) VALUES (%s, false)
                   ON CONFLICT (tg_id) DO UPDATE SET bot_reachable=false, updated_at=now()""",
                (tg_id,),
            )

    async def run_timeouts(self, now: datetime) -> int:
        async with self.pool.connection() as conn, conn.transaction():
            await _lock_lifecycle(conn)
            due = await (await conn.execute(
                """SELECT id,lost_id,found_id FROM matches WHERE state='connected'
                   AND disputed_at IS NULL AND handed_at <= %s FOR UPDATE""",
                (now - timedelta(days=self.limits.receipt_confirm_days),),
            )).fetchall()
            confirmed = 0
            for pair in due:
                if await confirm_return(conn, pair, now):
                    confirmed += 1
            direct = await (await conn.execute(
                """SELECT c.found_id FROM post_claims c JOIN tickets t ON t.id=c.found_id
                   WHERE c.state='connected' AND c.match_id IS NULL AND c.disputed_at IS NULL
                     AND c.handed_at <= %s AND t.status <> 'closed' AND t.shelf IS NULL""",
                (now - timedelta(days=self.limits.receipt_confirm_days),),
            )).fetchall()
            if direct:
                confirmed += len(await _close_tickets(conn, [r["found_id"] for r in direct], "returned", now))
            stale = await (await conn.execute(
                """UPDATE tickets SET status='stale_check', stale_since=%s, updated_at=%s
                   WHERE status='open' AND shelf IS NULL AND NOT EXISTS (
                   SELECT 1 FROM matches WHERE state='connected' AND handed_at IS NOT NULL
                     AND tickets.id IN (lost_id,found_id))
                   AND NOT EXISTS (SELECT 1 FROM post_claims WHERE found_id=tickets.id AND handed_at IS NOT NULL)
                   AND last_confirmed_at <= %s RETURNING id, item, owner_tg_id""",
                (now, now, now - timedelta(days=self.limits.ttl_days)),
            )).fetchall()
            for ticket in stale:
                if ticket["owner_tg_id"] is not None:
                    await outbox.send_msg(
                        conn, ticket["owner_tg_id"], "still_looking",
                        {"ticket_id": ticket["id"], "item": ticket["item"]},
                        f"still_looking:{ticket['id']}:{now.isoformat()}",
                    )
            expired = await (await conn.execute(
                """SELECT id FROM tickets WHERE status='stale_check' AND stale_since <= %s
                   AND NOT EXISTS (SELECT 1 FROM matches WHERE state='connected'
                       AND handed_at IS NOT NULL AND tickets.id IN (lost_id,found_id))""",
                (now - timedelta(days=self.limits.stale_answer_days),),
            )).fetchall()
            closed = await _close_tickets(conn, [row["id"] for row in expired], "expired", now)
            return confirmed + len(stale) + len(closed) + await self._claim_timeouts(conn, now)

    async def _claim_timeouts(self, conn: AsyncConnection, now: datetime) -> int:
        reminded = await (await conn.execute(
            """WITH due AS (
                   UPDATE matches SET reminded_at=%s, updated_at=%s
                   WHERE state='claimed' AND reminded_at IS NULL AND claimed_at <= %s
                   RETURNING *
               )
               SELECT due.*, to_jsonb(f) AS found_ticket, to_jsonb(l) AS lost_ticket
               FROM due JOIN tickets l ON l.id=due.lost_id JOIN tickets f ON f.id=due.found_id""",
            (now, now, now - timedelta(hours=self.limits.claim_reminder_hours)),
        )).fetchall()
        for match in reminded:
            found = Ticket.model_validate(match["found_ticket"])
            if found.shelf:
                await custody.request(conn, found, match["id"], False, self.admins, reminder=True)
                continue
            card = _public_card(Ticket.model_validate(match["lost_ticket"]))
            await _match_message(
                conn, match, found.owner_tg_id, "claim_reminder", card=card.model_dump(mode="json"),
            )
        expired = await (await conn.execute(
            """UPDATE matches m SET state='expired', updated_at=%s
               FROM tickets l WHERE l.id=m.lost_id
                  AND ((m.state='claimed' AND m.reminded_at <= %s)
                    OR (m.state='accepted' AND m.accepted_at <= %s))
               RETURNING m.*, l.owner_tg_id AS lost_owner""",
            (now, now - timedelta(hours=self.limits.claim_expire_after_reminder_hours),
             now - timedelta(hours=self.limits.phone_wait_hours)),
        )).fetchall()
        for match in expired:
            if match["reminded_at"] is not None and match["accepted_at"] is None:
                await _match_message(conn, match, match["lost_owner"], "claim_expired")
        return len(reminded) + len(expired) + await self._post_claim_timeouts(conn, now)

    async def _post_claim_timeouts(self, conn: AsyncConnection, now: datetime) -> int:
        due = await (await conn.execute(
            """SELECT c.*, to_jsonb(t) AS ticket FROM post_claims c JOIN tickets t ON t.id=c.found_id
               WHERE c.state='pending' AND (
                   (c.reminded_at IS NULL AND c.created_at <= %s) OR c.reminded_at <= %s)
               FOR UPDATE OF c""",
            (now - timedelta(hours=self.limits.claim_reminder_hours),
             now - timedelta(hours=self.limits.claim_expire_after_reminder_hours)),
        )).fetchall()
        for claim in due:
            found = Ticket.model_validate(claim["ticket"])
            if (
                claim["reminded_at"] is None and found.version == claim["found_version"]
                and _can_claim_post(found)
            ):
                await conn.execute("UPDATE post_claims SET reminded_at=%s WHERE id=%s", (now, claim["id"]))
                if found.shelf:
                    await custody.request(conn, found, claim["id"], True, self.admins, reminder=True)
                else:
                    await _notify_finder(conn, found, claim["id"], "direct_reminder")
            else:
                await conn.execute("UPDATE post_claims SET state='expired' WHERE id=%s", (claim["id"],))
                await outbox.send_msg(conn, claim["claimant_id"], "claim_expired", {},
                                      f"direct_expired:{claim['id']}")
        return len(due)


def make_ticket_service(
    pool: AsyncConnectionPool, community: Community, settings: Settings,
) -> TicketService:
    return _TicketService(pool, community, settings)
