"""Real core + intake + matcher wired together; only the models are fake."""

import asyncio
import json

from lostfound.config import Settings
from lostfound.core.service import make_ticket_service
from lostfound.domain import Actor
from lostfound.intake import make_intake
from lostfound.matching.worker import run_matcher
from tests.conftest import DB_URL


class FakeLLM:
    embed_model = "fake-embed"

    async def chat_json(self, system, user, schema):
        title = schema.get("title")
        if title == "Extraction":
            kind = "found" if "нашла" in json.loads(user).get("text", "") else "lost"
            return {"kind": kind, "item": "синяя вязаная шапка", "item_category": "clothing",
                    "original_lang": "ru"}
        return {"needs_review": False, "normalized_description": "Blue knitted hat near the library."}

    async def vision_json(self, system, user, images, schema):
        if "verdict" in schema.get("properties", {}):
            return {"verdict": "match", "reason": "same blue knitted hat"}
        return {"description_en": "A blue knitted hat."}

    async def embed(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]


class NoPhotos:
    async def put(self, data):
        raise AssertionError("no photos in this test")

    async def get(self, key):
        raise AssertionError("no photos in this test")


async def _save(intake, actor, kind, text):
    reply = await intake.prepare_form(actor, {"kind": kind, "text": text, "publish_to_channel": True}, [])
    assert reply.kind == "confirm", reply.text
    saved = await intake.on_action(actor, reply.draft.id, "save", reply.draft.version, reply.confirm_token)
    assert saved.kind == "saved", saved.text
    return saved.ticket


async def test_lost_then_found_reaches_contacts_and_return(pool, community):
    settings = Settings(database_url=DB_URL, app_secret="test-secret", _env_file=None)
    tickets = make_ticket_service(pool, community, settings)
    llm = FakeLLM()
    intake = make_intake(pool, llm, tickets, NoPhotos(), community, settings)
    loser = Actor(tg_id=101, username="loser", language_code="ru")
    finder = Actor(tg_id=202, username="finder", language_code="ru")

    lost = await _save(intake, loser, "lost", "Потеряла синюю вязаную шапку у библиотеки")
    found = await _save(intake, finder, "found", "Я нашла синюю шапку в библиотеке")

    stop = asyncio.Event()
    worker = asyncio.create_task(run_matcher(pool, llm, NoPhotos(), community, settings, stop))
    try:
        async with asyncio.timeout(15):
            while True:
                async with pool.connection() as conn:
                    cur = await conn.execute(
                        "SELECT count(*) AS n FROM event_deliveries WHERE consumer='matcher' AND status<>'done'"
                    )
                    if (await cur.fetchone())["n"] == 0:
                        break
                await asyncio.sleep(0.2)
    finally:
        stop.set()
        await worker

    async with pool.connection() as conn:
        cur = await conn.execute("SELECT id, state FROM matches WHERE lost_id=%s AND found_id=%s",
                                 (lost.id, found.id))
        match = await cur.fetchone()
        cur = await conn.execute("SELECT to_tg_id, template FROM outbox_messages ORDER BY id")
        messages = [(r["to_tg_id"], r["template"]) for r in await cur.fetchall()]
    assert match["state"] == "notified"
    assert messages == [(101, "match_card")]  # only the loser hears about the match

    await tickets.claim_match(loser, match["id"])
    await tickets.respond_claim(finder, match["id"], accept=True)
    assert await tickets.close_ticket(finder, found.id, "returned") == []
    closed = await tickets.close_ticket(loser, lost.id, "returned")
    assert {t.id for t in closed} == {lost.id, found.id}

    async with pool.connection() as conn:
        cur = await conn.execute("SELECT to_tg_id, template FROM outbox_messages ORDER BY id")
        templates = [r["template"] for r in await cur.fetchall()]
        cur = await conn.execute("SELECT state FROM matches WHERE id=%s", (match["id"],))
        assert (await cur.fetchone())["state"] == "returned"
    assert templates.count("contacts") == 2 and "claim_card" in templates


async def test_found_button_targets_selected_post_before_matching(pool, community):
    settings = Settings(database_url=DB_URL, app_secret="test-secret", _env_file=None)
    tickets = make_ticket_service(pool, community, settings)
    intake = make_intake(pool, FakeLLM(), tickets, NoPhotos(), community, settings)
    finder, owner = Actor(tg_id=310), Actor(tg_id=311)
    lost = await _save(intake, owner, "lost", "Вчера в читальном зале потеряла синюю вязаную шапку")
    await tickets.set_channel_message(lost.id, 52)
    await intake.start_counter_ticket(finder, lost.id)
    prompt = await intake.on_message(finder, "Я нашла синюю вязаную шапку вчера", [])
    assert prompt.kind == "question"
    reply = await intake.on_message(finder, "Не знаю", [])
    assert reply.kind == "confirm"
    saved = await intake.on_action(finder, reply.draft.id, "save", reply.draft.version, reply.confirm_token)
    assert saved.kind == "saved"
    [(match, card)] = (await tickets.my_tickets(owner)).matches
    assert match.lost_id == lost.id and card.ticket_id == saved.ticket.id
    assert match.state == "notified"
