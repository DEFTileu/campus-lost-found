import base64
import binascii
import hmac
from collections.abc import Awaitable
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from ..domain import (
    Actor,
    CloseReason,
    DateStatus,
    IntakeReply,
    Kind,
    MyTickets,
    PublicCard,
    Ticket,
)
from ..locales import texts
from ..services import Services
from . import admin
from .auth import verify_init_data
from .photos import InvalidPhoto, valid_photo_key
from .service import Conflict, Forbidden, LimitExceeded, NotFound, confirm_token

router = APIRouter(prefix="/api")


def _services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(_services)]


async def _actor(
    services: ServicesDep,
    init_data: Annotated[str | None, Header(alias="X-Telegram-Init-Data")] = None,
) -> Actor:
    try:
        return verify_init_data(init_data or "", services.settings.telegram_bot_token)
    except ValueError as exc:
        raise HTTPException(401, "Valid Telegram Mini App credentials are required.") from exc


ActorDep = Annotated[Actor, Depends(_actor)]


async def _admin(actor: ActorDep, services: ServicesDep) -> Actor:
    if actor.tg_id not in services.settings.admin_ids:
        raise HTTPException(403, "Admins only.")
    return actor


AdminDep = Annotated[Actor, Depends(_admin)]


async def _call[T](action: Awaitable[T]) -> T:
    try:
        return await action
    except Forbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except LimitExceeded as exc:
        raise HTTPException(429, str(exc)) from exc
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from exc


class DraftForm(BaseModel):
    kind: Kind
    text: str
    place_text: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    date_status: DateStatus | None = None
    photos: list[str] = Field(default_factory=list)


class DraftVersion(BaseModel):
    version: int = Field(ge=1)


class DraftSave(DraftVersion):
    confirm_token: str


class CloseTicket(BaseModel):
    reason: CloseReason
    confirmed: bool


class StillLooking(BaseModel):
    yes: bool


class ClaimResponse(BaseModel):
    accept: bool


@router.get("/texts")
async def app_texts(services: ServicesDep) -> dict:
    """Mini App texts in the community languages, default first. Public: the app shows them before sign-in."""
    return {lang: texts(lang, "webapp") for lang in services.community.languages}


@router.get("/me")
async def me(actor: ActorDep, services: ServicesDep) -> dict:
    await services.tickets.upsert_user(actor)
    community = services.community
    language = (
        actor.language_code if actor.language_code in community.languages else community.default_language
    )
    return {
        "tg_id": actor.tg_id,
        "username": actor.username,
        "language": language,
        "is_admin": actor.tg_id in services.settings.admin_ids,
        "community": community.model_dump(include={"name", "languages", "categories", "places", "channel"}),
    }


@router.get("/feed")
async def feed(
    _actor: ActorDep, services: ServicesDep, kind: Kind | None = None,
    before: AwareDatetime | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 20,
    q: Annotated[str, Query(max_length=120)] = "", offset: Annotated[int, Query(ge=0)] = 0,
) -> list[PublicCard]:
    return await _call(services.tickets.feed(kind, before, limit, q.strip(), offset))


@router.get("/tickets")
async def tickets(actor: ActorDep, services: ServicesDep, response: Response) -> MyTickets:
    response.headers["Cache-Control"] = "private, no-store"
    return await _call(services.tickets.my_tickets(actor))


@router.post("/drafts")
async def prepare_draft(body: DraftForm, actor: ActorDep, services: ServicesDep) -> IntakeReply:
    try:
        photos = [base64.b64decode(encoded, validate=True) for encoded in body.photos]
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, "Photos must be base64-encoded.") from exc
    form = body.model_dump(mode="json", exclude={"photos"})
    try:
        return await _call(services.intake.prepare_form(actor, form, photos))
    except InvalidPhoto as exc:
        raise HTTPException(422, str(exc)) from exc


async def _draft_action(
    actor: Actor, services: Services, draft_id: UUID,
    action: Literal["save", "fix"], version: int, token: str | None = None,
) -> IntakeReply:
    draft = await services.tickets.get_draft(draft_id)
    if draft is None:
        raise HTTPException(404, "Draft not found or expired.")
    if draft.owner_tg_id != actor.tg_id:
        raise HTTPException(403, "This draft belongs to another user.")
    if draft.version != version:
        raise HTTPException(409, "The draft changed. Open its latest confirmation.")
    if action == "save":
        expected = confirm_token(services.settings.app_secret, draft_id, version, actor.tg_id)
        if not hmac.compare_digest(expected.encode(), (token or "").encode()):
            raise HTTPException(403, "Invalid draft confirmation token.")
    reply = await _call(services.intake.on_action(actor, draft_id, action, version, token))
    if reply.kind == "error":
        raise HTTPException(409, reply.text)
    return reply


@router.post("/drafts/{draft_id}/save")
async def save_draft(
    draft_id: UUID, body: DraftSave, actor: ActorDep, services: ServicesDep,
) -> IntakeReply:
    return await _draft_action(actor, services, draft_id, "save", body.version, body.confirm_token)


@router.post("/drafts/{draft_id}/fix")
async def fix_draft(
    draft_id: UUID, body: DraftVersion, actor: ActorDep, services: ServicesDep,
) -> IntakeReply:
    return await _draft_action(actor, services, draft_id, "fix", body.version)


@router.post("/tickets/{ticket_id}/close")
async def close_ticket(
    ticket_id: UUID, body: CloseTicket, actor: ActorDep, services: ServicesDep,
) -> list[Ticket]:
    if not body.confirmed:
        raise HTTPException(409, "Confirm before closing this ticket.")
    return await _call(services.tickets.close_ticket(actor, ticket_id, body.reason))


@router.post("/tickets/{ticket_id}/still-looking")
async def still_looking(
    ticket_id: UUID, body: StillLooking, actor: ActorDep, services: ServicesDep,
) -> Ticket:
    return await _call(services.tickets.answer_still_looking(actor, ticket_id, body.yes))


@router.post("/matches/{match_id}/claim")
async def claim_match(match_id: UUID, actor: ActorDep, services: ServicesDep) -> dict:
    await _call(services.tickets.claim_match(actor, match_id))
    return {}


@router.post("/matches/{match_id}/respond")
async def respond_claim(
    match_id: UUID, body: ClaimResponse, actor: ActorDep, services: ServicesDep,
) -> dict:
    await _call(services.tickets.respond_claim(actor, match_id, body.accept))
    return {}


@router.post("/matches/{match_id}/dispute")
async def dispute(match_id: UUID, actor: ActorDep, services: ServicesDep):
    await _call(services.tickets.dispute(actor, match_id))
    return {}


@router.get("/photos/{key}")
async def photo(key: str, actor: ActorDep, services: ServicesDep) -> Response:
    if not valid_photo_key(key):
        raise HTTPException(404, "Photo not found.")
    async with services.pool.connection() as conn:
        row = await (await conn.execute(
            """SELECT bool_or(allowed) AS allowed FROM (
                   SELECT COALESCE(owner_tg_id=%s, false)
                          OR %s
                          OR (status='open' AND moderation='visible' AND item_category <> 'id_card'
                              AND (source='channel' OR channel_message_id IS NOT NULL)) AS allowed
                   FROM tickets WHERE %s = ANY(photo_keys)
                   UNION ALL
                   SELECT COALESCE(owner_tg_id=%s, false) AS allowed FROM drafts
                   WHERE expires_at > now() AND (body->'photo_keys') ? %s
               ) refs""",
            (actor.tg_id, actor.tg_id in services.settings.admin_ids, key, actor.tg_id, key),
        )).fetchone()
    if row["allowed"] is None:
        raise HTTPException(404, "Photo not found.")
    if not row["allowed"]:
        raise HTTPException(403, "This photo is private.")
    try:
        data = await services.photos.get(key)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Photo not found.") from exc
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


@router.get("/admin/stats")
async def admin_stats(
    _: AdminDep, services: ServicesDep, days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> dict:
    return await admin.stats(services.pool, days)


@router.get("/admin/logs")
async def admin_logs(
    _: AdminDep,
    services: ServicesDep,
    before: int | None = None,
    action: Annotated[str | None, Query(max_length=40)] = None,
    actor: int | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[dict]:
    return await admin.logs(services.pool, before=before, limit=limit, action=action, actor_tg_id=actor)


class DeskCommand(BaseModel):
    version: int = Field(ge=1)
    action: Literal["visible", "masked", "hidden", "receive", "release", "resolve"]
    resolution: Literal["returned", "undo"] | None = None
    match_id: UUID | None = None
    handed_at: AwareDatetime | None = None
    disputed_at: AwareDatetime | None = None
    reason: str = Field(default="", max_length=300)
    shelf: str = Field(default="", max_length=60)
    previous_shelf: str | None = None


class Announcement(BaseModel):
    id: UUID
    target: Literal["users", "channel"]
    text: str = Field(min_length=1, max_length=4000)
    confirmed: Literal[True]

    @field_validator("text")
    @classmethod
    def telegram_length(cls, text: str) -> str:
        if len(text.encode("utf-16-le")) > 8000:
            raise ValueError("Broadcast exceeds 4000 UTF-16 units.")
        return text


@router.get("/admin/work")
async def work(
    _: AdminDep, services: ServicesDep, section: Literal["queue", "records", "desk"],
    include_closed: bool = False,
    q: Annotated[str, Query(max_length=120)] = "", offset: Annotated[int, Query(ge=0)] = 0,
):
    return await admin.workspace(services.pool, section, q, offset, include_closed)


@router.get("/admin/tickets/{ticket_id}")
async def inspect_ticket(ticket_id: UUID, _: AdminDep, services: ServicesDep):
    ticket = await services.tickets.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(404)
    return ticket.model_dump(include={"original_text", "photo_keys", "item_category", "version"})


@router.post("/admin/tickets/{ticket_id}")
async def manage_ticket(ticket_id: UUID, body: DeskCommand, actor: AdminDep, services: ServicesDep):
    await _call(admin.manage(services.pool, actor, ticket_id, body, services.settings.admin_ids))
    return {}


@router.get("/admin/access")
async def access(_: AdminDep, services: ServicesDep):
    async with services.pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT count(*) AS audience FROM users WHERE bot_reachable AND tg_id>0"
        )).fetchone()
    return {**row, "admins": sorted(services.settings.admin_ids),
            "channel": services.settings.telegram_channel_id}


@router.post("/admin/broadcast")
async def broadcast(body: Announcement, actor: AdminDep, services: ServicesDep):
    return await _call(admin.broadcast(services.pool, actor, body, services.settings.telegram_channel_id))
