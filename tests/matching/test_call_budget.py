import pytest

from lostfound.config import Settings
from lostfound.core.service import make_ticket_service
from lostfound.domain import Actor
from lostfound.intake import make_intake
from lostfound.matching.reindex import reindex
from tests.conftest import DB_URL
from tests.intake.test_intake import FakePhotos
from tests.matching.test_worker import rows, ticket, work


@pytest.mark.parametrize("item", ["charger", "headphones"])
async def test_call_budget(pool, community, llm, item):
    calls = []
    llm.anthropic = True
    photos = FakePhotos()
    settings = Settings(database_url=DB_URL, app_secret="test-secret", _env_file=None)
    tickets = make_ticket_service(pool, community, settings)
    intake = make_intake(pool, llm, tickets, photos, community, settings)
    actor = Actor(tg_id=7, language_code="en")
    charger = item == "charger"
    fields = {"kind": "found", "item": item, "item_category": item, "original_lang": "en"}
    if charger:
        fields["place_text"] = "library"

    async def reply(system, user, images, schema):
        title = schema["title"]
        calls.append(title)
        if title == "PhotoIntake":
            return {"description_en": item, "item_guess": item, "same_item": True, "facts": fields}
        if title == "Extraction":
            return fields
        if title == "Normalization":
            return {"normalized_description": item}
        if title == "CandidateVerdicts":
            assert images == [b"image"]
            return {k: {"verdict": "no_match", "reason": "different"} for k in schema["properties"]}
        raise AssertionError(title)

    llm.vision_json = reply
    llm.chat_json = lambda system, user, schema: reply(system, user, [], schema)
    async with pool.connection() as conn:
        for i in range(5):
            await ticket(conn, "lost", 10 + i, original_text=f"lost {i}")
    await reindex(pool, llm)
    text = "Found charger in library" if charger else "Found headphones yesterday"
    question = await intake.on_message(actor, text, [b"image"])
    assert question.kind == "question"
    confirm = await intake.on_message(actor, "yesterday" if charger else "library", [])
    assert confirm.kind == "confirm"
    if charger:
        await intake.on_action(actor, confirm.draft.id, "fix", confirm.draft.version, None)
        confirm = await intake.on_message(actor, "It was a white charger", [])
        assert confirm.kind == "confirm"
    draft = confirm.draft
    assert draft.normalized_description is None
    assert draft.fields.place_text == "library" and draft.fields.date_from
    result = await intake.on_action(actor, draft.id, "save", draft.version, confirm.confirm_token)
    assert result.kind == "saved"
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        assert len(await rows(conn, "SELECT * FROM matches WHERE state='judged_no'")) == 5
    expected = ["PhotoIntake", "Extraction"] if charger else ["PhotoIntake"]
    assert calls == [*expected, "Normalization", "CandidateVerdicts"]
