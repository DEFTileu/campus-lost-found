"""Shared domain types. Changing a field here changes the contract for every package."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

Kind = Literal["lost", "found"]
Source = Literal["bot", "miniapp", "channel"]
TicketStatus = Literal["open", "stale_check", "closed"]
CloseReason = Literal["returned", "owner_closed", "expired"]
DateStatus = Literal["exact", "range", "unknown"]
PostClaimState = Literal["desk", "pending", "declined", "accepted", "connected", "expired"]
MatchState = Literal[
    "rejected_rule", "judged_no", "notified", "silent", "claimed", "declined",
    "accepted", "connected", "returned", "expired", "void",
]
Lang = str  # ISO code from community.languages, e.g. "ru", "kk", "en"


class Actor(BaseModel):
    """The verified Telegram user behind a request. Never built from model output."""

    tg_id: int
    username: str | None = None
    language_code: str | None = None


class Attributes(BaseModel):
    colors: list[str] = Field(default_factory=list)
    brand: str | None = None
    model: str | None = None
    marks: list[str] = Field(default_factory=list)


class DraftFields(BaseModel):
    kind: Kind | None = None
    item: str | None = None  # short, in the student's language: "вязаная шапка"
    item_category: str | None = None  # one of community.categories
    attributes: Attributes = Field(default_factory=Attributes)
    place_text: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    date_status: DateStatus | None = None
    time_text: str | None = None  # clock time or part of the day: "12:00", "утром"
    date_asked: bool = False
    conflicts: list[str] = Field(default_factory=list)  # text vs photo, human readable


class PhotoDescription(BaseModel):
    description_en: str
    item_guess: str | None = None
    colors: list[str] = Field(default_factory=list)
    brand: str | None = None
    visible_text: str | None = None


class Draft(BaseModel):
    id: UUID
    owner_tg_id: int | None
    version: int = 1
    channel: Source
    reply_to_lost_id: UUID | None = None
    ticket_id: UUID | None = None  # set when the draft edits an existing ticket
    original_text: str = ""
    original_lang: Lang = "en"
    photo_keys: list[str] = Field(default_factory=list)
    photo_description: str | None = None
    normalized_description: str | None = None
    fields: DraftFields = Field(default_factory=DraftFields)
    user_corrections: dict[str, str] = Field(default_factory=dict)
    needs_review: bool = False
    review_reason: str | None = None  # why an admin must check it first, see core.service.REVIEW_REASONS


class Ticket(BaseModel):
    moderation: Literal["visible", "pending", "hidden", "masked"] = "visible"
    review_reason: str | None = None
    shelf: str | None = None
    contact_open: bool = False  # a claim connects both sides at once, without the finder's reply
    id: UUID
    version: int
    owner_tg_id: int | None
    source: Source
    kind: Kind
    status: TicketStatus
    item: str
    item_category: str
    attributes: Attributes
    place_text: str | None
    date_from: date | None
    date_to: date | None
    date_status: DateStatus
    time_text: str | None = None
    original_text: str
    original_lang: Lang
    user_corrections: dict[str, str]
    photo_keys: list[str]
    photo_description: str | None
    normalized_description: str | None
    norm_status: Literal["ok", "pending"]
    photo_status: Literal["ok", "pending", "none"]
    channel_message_id: int | None
    created_at: datetime
    updated_at: datetime
    last_confirmed_at: datetime
    closed_at: datetime | None
    close_reason: CloseReason | None


class PublicCard(BaseModel):
    """What another person may see: no owner id, no contacts."""

    ticket_id: UUID
    kind: Kind
    item: str
    item_category: str
    original_text: str
    place_text: str | None
    date_from: date | None
    date_to: date | None
    time_text: str | None = None
    has_photo: bool
    channel_message_id: int | None
    photo_keys: list[str] = Field(default_factory=list)  # only photos already public in a channel
    claimable: bool = True  # False for channel posts without an owner: nobody to ask


class Match(BaseModel):
    contact: str | None = None  # Only in the connected participant's MyTickets response.
    handed_at: datetime | None = None
    disputed_at: datetime | None = None
    id: UUID
    lost_id: UUID
    found_id: UUID
    lost_version: int
    found_version: int
    state: MatchState
    reason: str | None = None
    created_at: datetime
    updated_at: datetime


class Verdict(BaseModel):
    verdict: Literal["match", "no_match"]
    reason: str


class Button(BaseModel):
    text: str
    action: str  # callback action id, e.g. "draft:save:<draft_id>:<version>:<token>"


class IntakeReply(BaseModel):
    """What the intake agent wants shown to the student. The bot or Mini App renders it."""

    kind: Literal["question", "confirm", "saved", "info", "error"]
    text: str
    draft: Draft | None = None
    ticket: Ticket | None = None
    confirm_token: str | None = None  # present when kind == "confirm"
    buttons: list[Button] = Field(default_factory=list)


class DirectReturn(BaseModel):
    id: UUID
    item: str
    action: Literal["handed", "received"]


class MyTickets(BaseModel):
    direct_returns: list[DirectReturn] = Field(default_factory=list, exclude=True)
    tickets: list[Ticket]
    matches: list[tuple[Match, PublicCard]]  # my lost tickets' notified/silent/claimed/... pairs
    incoming_claims: list[tuple[Match, PublicCard]]  # claims on my found tickets
