import base64
from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from lostfound.config import Settings
from lostfound.core.api import router
from lostfound.core.photos import make_photo_store
from lostfound.core.service import (
    Conflict,
    Forbidden,
    LimitExceeded,
    NotFound,
    confirm_token,
    make_ticket_service,
)
from lostfound.domain import Actor, Draft, DraftFields, IntakeReply, MyTickets
from lostfound.services import Services

from .test_auth_photos import BOT_TOKEN, init_data


def headers(tg_id=10, language_code="kk"):
    return {"X-Telegram-Init-Data": init_data(tg_id, language_code=language_code)}


class FakeTickets:
    def __init__(self, draft):
        self.draft = draft
        self.user = None
        self.feed_args = None

    async def upsert_user(self, actor):
        self.user = actor

    async def get_draft(self, draft_id):
        return self.draft if draft_id == self.draft.id else None

    async def my_tickets(self, actor):
        return MyTickets(tickets=[], matches=[], incoming_claims=[])

    async def feed(self, kind, before, limit, q="", offset=0):
        self.feed_args = kind, before, limit
        return []

    async def close_ticket(self, actor, ticket_id, reason):
        if actor.tg_id == 10:
            return []
        raise Forbidden("Only the owner can close this ticket.")

    async def answer_still_looking(self, actor, ticket_id, yes):
        raise NotFound("Ticket not found.")

    async def finish_match(self, actor, match_id):
        if actor.tg_id != 10:
            raise Forbidden("Only a participant can finish this match.")
        return []

    async def claim_match(self, actor, match_id):
        if actor.tg_id == 10:
            raise Conflict("This match is not available for claims.")


class FakeIntake:
    def __init__(self, draft):
        self.draft = draft
        self.token = confirm_token("app-test", draft.id, draft.version, draft.owner_tg_id)
        self.save_error = None
        self.forms = []
        self.actions = []

    async def prepare_form(self, actor, form, photos):
        self.forms.append((actor, form, photos))
        return IntakeReply(kind="confirm", text="Confirm", draft=self.draft, confirm_token=self.token)

    async def on_action(self, actor, draft_id, action, draft_version, confirm_token):
        self.actions.append((actor.tg_id, draft_id, action, draft_version, confirm_token))
        if self.save_error is not None:
            raise self.save_error
        return IntakeReply(kind="saved" if action == "save" else "question", text="Done")


def create_app(services):
    app = FastAPI()
    app.state.services = services
    app.include_router(router)
    return app


def test_api_reads_draft_actions_and_error_statuses(community):
    draft = Draft(id=uuid4(), owner_tg_id=10, channel="miniapp", version=2)
    intake, tickets = FakeIntake(draft), FakeTickets(draft)
    services = Services(
        pool=None, settings=Settings(telegram_bot_token=BOT_TOKEN, app_secret="app-test"), community=community,
        llm=None, photos=None, tickets=tickets, intake=intake,
    )
    with TestClient(create_app(services)) as client:
        assert client.get("/api/me").status_code == 401
        app_texts = client.get("/api/texts").json()
        assert list(app_texts) == ["ru", "kk", "en"] and app_texts["kk"]["back"] == "Артқа"
        auth = headers()
        profile = client.get("/api/me", headers=auth).json()
        assert profile == {
            "tg_id": 10, "username": "student", "language": "kk", "is_admin": False,
            "community": community.model_dump(include={"name", "languages", "categories", "places", "channel"}),
        }
        assert tickets.user.tg_id == 10
        assert client.get("/api/me", headers=headers(language_code="de")).json()["language"] == "ru"
        assert client.get("/api/tickets", headers=auth).json() == {
            "tickets": [], "matches": [], "incoming_claims": [],
        }
        before = datetime(2026, 1, 2, tzinfo=UTC)
        assert client.get(
            "/api/feed", headers=auth, params={"kind": "lost", "before": before.isoformat(), "limit": 3},
        ).json() == []
        assert tickets.feed_args == ("lost", before, 3)

        form = {
            "kind": "lost", "text": "Lost hat",
            "date_from": "2026-01-02", "photos": [base64.b64encode(b"image").decode()],
        }
        reply = client.post("/api/drafts", headers=auth, json=form)
        assert reply.status_code == 200 and reply.json()["confirm_token"] == intake.token
        assert intake.forms[0][0].tg_id == 10
        assert intake.forms[0][1]["date_from"] == "2026-01-02"
        assert intake.forms[0][2] == [b"image"]
        bad_form = {**form, "photos": ["?"]}
        assert client.post("/api/drafts", headers=auth, json=bad_form).status_code == 422
        save_url = f"/api/drafts/{draft.id}/save"
        save = {"version": 2, "confirm_token": intake.token}
        assert client.post(save_url, headers=auth, json=save).json()["kind"] == "saved"
        fix_url = f"/api/drafts/{draft.id}/fix"
        assert client.post(fix_url, headers=auth, json={"version": 2}).json()["kind"] == "question"
        assert intake.actions == [
            (10, draft.id, "save", 2, intake.token), (10, draft.id, "fix", 2, None),
        ]
        assert client.post(save_url, headers=headers(20), json=save).status_code == 403
        assert client.post(save_url, headers=auth, json={**save, "version": 1}).status_code == 409
        assert client.post(f"/api/drafts/{uuid4()}/save", headers=auth, json=save).status_code == 404
        assert client.post(
            save_url, headers=auth, json={**save, "confirm_token": "invalid"},
        ).status_code == 403
        intake.save_error = LimitExceeded("You can have at most five open tickets.")
        limited = client.post(save_url, headers=auth, json=save)
        assert limited.status_code == 429 and "five" in limited.json()["detail"]

        ticket = f"/api/tickets/{uuid4()}"
        close = {"reason": "returned", "confirmed": True}
        assert client.post(f"{ticket}/close", headers=auth, json=close).json() == []
        assert client.post(f"{ticket}/close", headers=headers(20), json=close).status_code == 403
        assert client.post(
            f"{ticket}/close", headers=auth, json={**close, "confirmed": False},
        ).status_code == 409
        assert client.post(
            f"{ticket}/still-looking", headers=auth, json={"yes": True},
        ).status_code == 404
        match = f"/api/matches/{uuid4()}"
        assert client.post(f"{match}/claim", headers=auth).status_code == 409
        assert client.post(f"{match}/claim", headers=headers(20)).json() == {}
        assert client.post(f"{match}/finish", headers=auth).json() == {}
        assert client.post(f"{match}/finish", headers=headers(20)).status_code == 403


async def test_photo_access_for_owner_open_ticket_and_document(pool, community, tmp_path):
    settings = Settings(telegram_bot_token=BOT_TOKEN, app_secret="photos", photo_dir=tmp_path,
                        admin_tg_ids="30", _env_file=None)
    store = make_photo_store(settings)
    tickets = make_ticket_service(pool, community, settings)
    actor = Actor(tg_id=10)
    services = Services(
        pool=pool, settings=settings, community=community, llm=None, photos=store,
        tickets=tickets, intake=None,
    )
    with BytesIO() as source, Image.new("RGB", (10, 10)) as image:
        image.save(source, format="PNG")
        data = source.getvalue()

    public = await store.put(data)
    document = await store.put(data)
    pending = await store.put(data)
    public_ticket = None
    for key, category in [(public, "clothing"), (document, "id_card"), (pending, "clothing")]:
        saved, token = await tickets.save_draft(Draft(
            id=uuid4(), owner_tg_id=actor.tg_id, channel="miniapp", photo_keys=[key], photo_description="A hat",
            fields=DraftFields(kind="found", item="item", item_category=category),
        ))
        if key != pending:
            ticket = await tickets.create_ticket(actor, saved.id, saved.version, token)
            if key == public:
                public_ticket = ticket

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(services)), base_url="http://test",
    ) as client:
        for key in [public, document, pending]:
            result = await client.get(f"/api/photos/{key}", headers=headers())
            assert result.status_code == 200
            assert result.headers["content-type"] == "image/jpeg"
            assert result.content.startswith(b"\xff\xd8")

        admin = headers(30)
        queue = await client.get("/api/admin/work?section=queue", headers=admin)
        report, = queue.json()
        assert report["review_reason"] == "document"
        assert report["cover_key"] == document
        cover = await client.get(f"/api/photos/{document}", headers=admin)
        assert cover.status_code == 200 and cover.content == await store.get(document)

        guest = headers(20)
        assert (await client.get("/api/admin/work?section=queue", headers=guest)).status_code == 403
        assert (await client.get(f"/api/photos/{public}", headers=guest)).status_code == 403
        await tickets.set_channel_message(public_ticket.id, 123)
        assert (await client.get(f"/api/photos/{public}", headers=guest)).status_code == 200
        assert (await client.get(f"/api/photos/{document}", headers=guest)).status_code == 403
        assert (await client.get(f"/api/photos/{pending}", headers=guest)).status_code == 403
        assert (await client.get(f"/api/photos/{'0' * 32}", headers=guest)).status_code == 404
        await tickets.close_ticket(actor, public_ticket.id, "owner_closed")
        assert (await client.get(f"/api/photos/{public}", headers=guest)).status_code == 403
        assert (await client.get(f"/api/photos/{public}")).status_code == 401
