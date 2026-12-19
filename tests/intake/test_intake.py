import asyncio
import hashlib
import hmac
import json
import os
from datetime import date, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from lostfound.config import Settings
from lostfound.domain import Actor, Draft, DraftFields, Ticket
from lostfound.intake import make_intake
from lostfound.llm import ModelError
from lostfound.llm.schema import matches_schema


class FakeLLM:
    anthropic = False
    embed_model = "fake"

    def __init__(self):
        self.offline = False
        self.vision_offline = False
        self.normalization_offline = False
        self.photo_description = {"description_en": "A red hat."}
        self.steps = []
        self.checked = []
        self.photo_check = None
        self.calls = []

    async def chat_json(self, system, user, schema):
        data = json.loads(user)
        title = schema["title"]
        self.calls.append(title)
        if self.offline and title == "Extraction":
            raise ModelError("offline")
        if title == "Extraction":
            if self.steps:
                return self.steps.pop(0)
            if data["text"] == "Campus opens at 9":
                return {"original_lang": "en"}
            return {"kind": "lost", "item": "hat", "item_category": "clothing",
                    "original_lang": "en"}
        if self.normalization_offline:
            raise ModelError("offline")
        return {"needs_review": False, "normalized_description": "Blue hat near the library."}

    async def vision_json(self, system, user, images, schema):
        self.calls.append(schema["title"])
        if schema["title"] == "PhotoCheck":
            self.checked.extend(images)
            return self.photo_check or {"same_item": True, "conflict": None}
        if self.vision_offline:
            raise ModelError("offline")
        return self.photo_description

    async def embed(self, texts):
        return [[1.0] for _ in texts]


class FakePhotos:
    def __init__(self):
        self.photos = {}

    async def put(self, data):
        key = f"photo-{len(self.photos) + 1}"
        self.photos[key] = data
        return key

    async def get(self, key):
        return self.photos[key]


class FakeTickets:
    def __init__(self):
        self.drafts = {}
        self.creates = []
        self.edits = []
        self.ingests = []
        self.others = {}

    async def upsert_user(self, actor):
        pass

    def token(self, draft):
        message = f"{draft.id}:{draft.version}:{draft.owner_tg_id}"
        return hmac.new(b"test-app-secret", message.encode(), hashlib.sha256).hexdigest()

    async def save_draft(self, draft):
        previous = self.drafts.get(draft.id)
        draft = draft.model_copy(update={"version": previous.version + 1 if previous else 1})
        self.drafts[draft.id] = draft
        return draft, self.token(draft)

    async def get_draft(self, draft_id):
        return self.drafts.get(draft_id)

    async def get_ticket(self, ticket_id):
        return self.others.get(ticket_id)

    @staticmethod
    def ticket(draft: Draft):
        now = datetime.now().astimezone()
        return Ticket.model_validate({
            **draft.model_dump(), **draft.fields.model_dump(), "id": uuid4(),
            "source": draft.channel, "date_status": draft.fields.date_status or "unknown",
            "status": "open", "norm_status": "ok", "photo_status": "none",
            "channel_message_id": None, "created_at": now, "updated_at": now,
            "last_confirmed_at": now, "closed_at": None, "close_reason": None,
        })

    async def create_ticket(self, actor, draft_id, draft_version, confirm_token):
        draft = self.drafts[draft_id]
        assert draft.owner_tg_id == actor.tg_id
        assert draft.version == draft_version
        assert confirm_token == self.token(draft)
        self.creates.append(draft_id)
        return self.ticket(draft)

    async def edit_ticket(self, actor, draft_id, draft_version, confirm_token):
        draft = self.drafts[draft_id]
        assert draft.owner_tg_id == actor.tg_id
        assert draft.version == draft_version
        assert confirm_token == self.token(draft)
        self.edits.append(draft.ticket_id)
        return self.ticket(draft).model_copy(update={"id": draft.ticket_id})

    async def ingest_channel_ticket(self, draft, external_ref):
        self.ingests.append((draft, external_ref))
        return self.ticket(draft)


@pytest.fixture
def build(pool, community):
    llm, tickets, photos = FakeLLM(), FakeTickets(), FakePhotos()
    settings = Settings(database_url=os.environ["TEST_DATABASE_URL"], app_secret="test-app-secret")

    def make():
        return make_intake(pool, llm, tickets, photos, community, settings)

    return make, llm, tickets, photos


async def test_dialog_restarts_and_questions_about_date_only_once(build):
    make, llm, tickets, _ = build
    actor = Actor(tg_id=42, language_code="ru")
    llm.steps = [
        {"item": "шапка", "item_category": "clothing", "original_lang": "ru"},
        {"kind": "lost", "item": "шапка", "item_category": "clothing", "original_lang": "ru",
         "place_text": "библиотека"},
        {"kind": None, "item": None, "item_category": None, "original_lang": "ru",
         "place_text": None, "date_from": None},
    ]
    question = await make().on_message(actor, "Синяя шапка", [])
    assert question.kind == "question"
    question = await make().on_message(actor, "Потерял в библиотеке", [])
    assert question.kind == "question" and "Когда" in question.text
    confirm = await make().on_message(actor, "Не помню", [])
    assert confirm.kind == "confirm"
    assert confirm.draft.id == question.draft.id
    assert confirm.draft.fields.date_status == "unknown"
    assert confirm.draft.fields.date_asked
    assert confirm.draft.fields.place_text == "library"
    assert "Вот что я понял" in confirm.text
    assert confirm.buttons[0].action == f"d:s:{confirm.draft.id.hex}:{confirm.draft.version}"
    assert tickets.creates == []


async def test_concurrent_save_runs_commit_once(build):
    make, _, tickets, _ = build
    actor = Actor(tg_id=7, language_code="en")
    confirm = await make().prepare_form(actor, {"kind": "lost", "text": "Blue hat"}, [])
    draft = confirm.draft
    invalid = await make().on_action(actor, draft.id, "save", draft.version, "incorrect")
    assert invalid.kind == "error"
    foreign = await make().on_action(Actor(tg_id=8), draft.id, "save", draft.version,
                                     confirm.confirm_token)
    assert foreign.kind == "error"
    replies = await asyncio.gather(*[
        make().on_action(actor, draft.id, "save", draft.version, confirm.confirm_token)
        for _ in range(2)
    ])
    assert [r.kind for r in replies] == ["saved", "saved"]
    assert replies[0].ticket.id == replies[1].ticket.id
    assert tickets.creates == [draft.id]


async def test_fix_keeps_context_and_invalidates_old_card(build):
    make, llm, tickets, _ = build
    llm.steps = [
        {"kind": "lost", "item": "hat", "item_category": "clothing", "original_lang": "en",
         "date_text": "yesterday", "place_text": "library"},
        {"kind": "lost", "item": "blue cap", "item_category": "clothing", "original_lang": "en"},
    ]
    svc = make()
    actor = Actor(tg_id=13, language_code="en")
    first = await svc.on_message(actor, "I lost my hat yesterday in the library", [])
    assert first.kind == "confirm"
    assert first.draft.fields.date_status == "range"
    assert first.draft.fields.date_from == first.draft.fields.date_to
    fix = await svc.on_action(actor, first.draft.id, "fix", first.draft.version, None)
    assert fix.text == "What should I change?"
    second = await svc.on_message(actor, "It was a blue cap", [])
    assert second.kind == "confirm"
    assert second.draft.id == first.draft.id
    assert second.draft.version > first.draft.version
    assert second.draft.fields.item == "blue cap"
    assert second.draft.fields.date_from == first.draft.fields.date_from
    stale = await svc.on_action(actor, first.draft.id, "save", first.draft.version,
                                first.confirm_token)
    assert stale.kind == "error"
    assert tickets.creates == []


async def test_photo_conflict_and_question_limit(build, community):
    make, llm, _, photos = build
    community.limits.max_intake_questions = 1
    llm.photo_check = {"same_item": False, "conflict": "Text says blue; photo shows red."}
    fields = {"kind": "lost", "item": "hat", "item_category": "clothing", "original_lang": "en"}
    llm.steps = [fields, fields]
    svc = make()
    actor = Actor(tg_id=14, language_code="en")
    question = await svc.on_message(actor, "I lost my blue hat", [b"image"])
    assert question.kind == "question"
    confirm = await svc.on_message(actor, "It was blue", [])
    assert confirm.kind == "confirm"
    assert confirm.draft.fields.conflicts == []  # answered: no repeat, no stale warning
    assert confirm.draft.photo_description == "A red hat."
    assert [photos.photos[k] for k in confirm.draft.photo_keys] == [b"image"]


async def test_form_retains_explicit_fields_and_conflicts(build):
    make, llm, _, _ = build
    llm.photo_check = {"same_item": False, "conflict": "Мәтінде көк, суретте қызыл."}
    llm.steps = [{"kind": "lost", "item": "қалпақ", "item_category": "clothing", "original_lang": "kk"}]
    reply = await make().prepare_form(Actor(tg_id=15, language_code="kk"), {
        "kind": "found", "text": "Көк қалпақ", "place_text": "кітапхана",
        "date_from": "2026-01-01", "date_to": "2026-01-01",
    }, [b"image"])
    assert reply.kind == "confirm"
    assert "Менің түсінгенім" in reply.text
    assert "байланысыңызды бірден алады" in reply.text  # the finder learns this before posting
    assert reply.draft.fields.kind == "found"
    assert reply.draft.fields.place_text == "library"
    assert reply.draft.fields.date_from.isoformat() == "2026-01-01"
    assert reply.draft.fields.conflicts == ["Мәтінде көк, суретте қызыл."]


async def test_channel_posts(build):
    make, llm, tickets, _ = build
    svc = make()
    assert await svc.ingest_channel_post("Campus opens at 9", [], "ch:1") is None
    assert tickets.ingests == []
    llm.steps = [{"kind": "found", "item": "hat", "item_category": "clothing",
                  "original_lang": "en", "date_text": "last week"}]
    ticket = await svc.ingest_channel_post("Found a hat last week", [], "ch:2")
    draft, ref = tickets.ingests[0]
    assert ticket.source == "channel" and ref == "ch:2"
    assert draft.owner_tg_id is None
    assert (draft.fields.date_to - draft.fields.date_from).days == 6
    assert draft.fields.date_from.weekday() == 0
    assert draft.fields.date_to < datetime.now(ZoneInfo("Asia/Almaty")).date()


async def test_model_error_resumes_from_saved_photo(build):
    make, llm, _, photos = build
    actor = Actor(tg_id=16, language_code="ru")
    llm.offline = True
    text = "Потерял шапку вчера в библиотеке"
    failed = await make().on_message(actor, text, [b"image"])
    assert failed.kind == "error"
    assert "попробуйте через минуту" in failed.text
    llm.offline = False
    llm.steps = [{"kind": "lost", "item": "шапка", "item_category": "clothing",
                  "original_lang": "ru", "date_text": "вчера", "place_text": "библиотека"}]
    answer = await make().on_message(actor, text, [])
    assert answer.kind == "confirm"
    assert answer.draft.original_text == text
    assert [photos.photos[k] for k in answer.draft.photo_keys] == [b"image"]


async def test_counter_ticket_preserves_opposite_kind(build):
    make, llm, tickets, _ = build
    other = tickets.ticket(Draft(id=uuid4(), owner_tg_id=21, channel="bot", fields={
        "kind": "lost", "item": "hat", "item_category": "clothing",
    }))
    tickets.others[other.id] = other
    actor = Actor(tg_id=22, language_code="en")
    question = await make().start_counter_ticket(actor, other.id)
    assert question.kind == "question" and "нашли" in question.text
    llm.steps = [{"kind": "lost", "item": "hat", "item_category": "clothing",
                  "original_lang": "en", "date_text": "yesterday", "place_text": "library"}]
    reply = await make().on_message(actor, "A hat yesterday in the library", [])
    assert reply.kind == "confirm"
    assert reply.draft.fields.kind == "found"
    own = await make().start_counter_ticket(Actor(tg_id=21, language_code="en"), other.id)
    assert own.kind == "error" and own.text.startswith("This is your own request")
    tickets.others[other.id] = other.model_copy(update={"status": "closed"})
    closed = await make().start_counter_ticket(actor, other.id)
    assert closed.kind == "error" and "already closed" in closed.text


async def test_edit_after_form_confirmation(build):
    make, _, tickets, _ = build
    actor = Actor(tg_id=23, language_code="en")
    original = tickets.ticket(Draft(id=uuid4(), owner_tg_id=actor.tg_id, channel="bot", fields={
        "kind": "lost", "item": "hat", "item_category": "clothing",
    }))
    tickets.others[original.id] = original
    reply = await make().prepare_form(
        actor, {"ticket_id": str(original.id), "text": "A blue hat", "kind": "lost"}, [],
    )
    assert reply.kind == "confirm"
    assert tickets.edits == []
    saved = await make().on_action(actor, reply.draft.id, "save", reply.draft.version,
                                  reply.confirm_token)
    assert saved.kind == "saved" and saved.ticket.id == original.id
    assert tickets.edits == [original.id]
    assert tickets.creates == []


async def test_failed_vision_and_form_normalization_keep_confirmable_draft(build):
    make, llm, _, photos = build
    llm.vision_offline = llm.normalization_offline = True
    reply = await make().prepare_form(
        Actor(tg_id=25, language_code="en"), {"kind": "lost", "text": "Blue hat"}, [b"hat"],
    )
    assert reply.kind == "confirm"
    assert reply.draft.photo_description is None
    assert reply.draft.normalized_description is None
    assert reply.draft.fields.item == "hat"
    assert [photos.photos[k] for k in reply.draft.photo_keys] == [b"hat"]


async def test_photo_description_omits_identity_document_numbers(build):
    make, llm, _, _ = build
    llm.photo_description = {
        "description_en": "An ID card with the number 123456.",
        "item_guess": "student ID", "visible_text": "123456",
    }
    description = await make().describe_photo(b"identity")
    assert description.description_en == "Identity document"
    assert description.visible_text is None


@pytest.mark.parametrize("text,expected", [
    ("Потерял шапку", "Сейчас медленно думаю"),
    ("Қалпағымды жоғалттым", "Қазір баяу"),
    ("I lost my hat", "I'm thinking slowly"),
])
async def test_outage_reply_uses_student_language(build, text, expected):
    make, llm, _, _ = build
    llm.offline = True
    reply = await make().on_message(Actor(tg_id=26, language_code="ru"), text, [])
    assert reply.kind == "error"
    assert reply.text.startswith(expected)


def test_canonical_place_finds_alias_inside_phrase(community):
    from lostfound.intake.fields import canonical_place

    assert canonical_place("кітапхана маңында", community) == "library"
    assert canonical_place("возле библиотеки", community) == "library"
    assert canonical_place("Кеше асханада", community) == "canteen"
    assert canonical_place("в столовой", community) == "canteen"
    assert canonical_place("E301", community) == "E301"
    assert canonical_place("у фонтана", community) == "у фонтана"
    assert canonical_place("спорт кешені", community) == "спорт кешені"


@pytest.mark.parametrize(("phrase", "days"), [
    ("Кеше асханада", 1), ("вчерашний зонт", 1), ("позавчера", 2),
    ("the day before yesterday", 2), ("сегодня нашёл", 0), ("кешегі", 1),
])
def test_relative_date_inside_phrase(phrase, days):
    from datetime import date, timedelta

    from lostfound.intake.fields import set_dates

    fields = DraftFields(date_from=date(2026, 11, 30), date_to=date(2026, 12, 6), date_status="range")
    set_dates(fields, phrase, date(2026, 12, 9))
    assert fields.date_from == fields.date_to == date(2026, 12, 9) - timedelta(days=days)


@pytest.mark.parametrize(("phrase", "expected"), [
    ("кажись в сду лайфе потерял в 14:00", date(2026, 12, 9)),
    ("вчера в 14:00", date(2026, 12, 8)),
    ("lost it this morning", date(2026, 12, 9)),
])
def test_clock_time_without_a_date_means_today(phrase, expected):
    from lostfound.intake.fields import set_dates

    fields = DraftFields()
    set_dates(fields, phrase, date(2026, 12, 9))
    assert fields.date_from == fields.date_to == expected


def test_clock_time_keeps_a_date_the_model_found():
    from lostfound.intake.fields import set_dates

    fields = DraftFields(date_from=date(2026, 12, 5), date_to=date(2026, 12, 5), date_status="exact")
    set_dates(fields, "5 декабря в 14:00", date(2026, 12, 9))
    assert (fields.date_from, fields.date_to, fields.date_status) == (date(2026, 12, 5), date(2026, 12, 5), "exact")


@pytest.mark.parametrize("phrase", [
    "5 декабря в 14:00", "last Friday at 14:00", "өткен жұмада сағат 14:00-де", "12.11 в 14:00",
    "99:99", "не помню когда, могу забрать в 14:00",
])
def test_clock_time_is_not_today_when_a_date_is_unread_or_unknown(phrase):
    from lostfound.intake.fields import set_dates

    fields = DraftFields()
    set_dates(fields, phrase, date(2026, 12, 9))
    assert fields.date_from is None and fields.date_status in {None, "unknown"}


async def test_clock_time_message_skips_the_date_question(build, community):
    make, llm, _, _ = build
    text = "похоже я потерял свои наушники помоги найти их кажись в сду лайфе потерял в 14:00"
    llm.steps = [{"kind": "lost", "item": "наушники", "item_category": "headphones",
                  "original_lang": "ru", "place_text": "сду лайфе", "date_status": "unknown"}]
    reply = await make().on_message(Actor(tg_id=61, language_code="en"), text, [])
    today = datetime.now(ZoneInfo(community.timezone)).date()
    assert reply.kind == "confirm" and not reply.draft.fields.date_asked
    assert reply.draft.fields.date_from == reply.draft.fields.date_to == today


@pytest.mark.parametrize("text,kept", [
    ("Кроссовки нашел, в сду лайфе, кеше сағат он екілерде", True),
    ("Кроссовки нашел в сду лайфе", False),  # no time in the text: the model made it up
])
async def test_time_is_kept_only_when_the_student_names_one(build, text, kept):
    make, llm, _, _ = build
    llm.steps = [{"kind": "found", "item": "кроссовки", "item_category": "clothing",
                  "original_lang": "ru", "place_text": "сду лайфе", "time_text": "12:00"}]
    reply = await make().on_message(Actor(tg_id=63, language_code="ru"), text, [])
    assert reply.draft.fields.time_text == ("12:00" if kept else None)


async def test_explicit_date_the_model_missed_is_asked_not_guessed(build):
    make, llm, _, _ = build
    llm.steps = [{"kind": "lost", "item": "наушники", "item_category": "headphones",
                  "original_lang": "ru", "place_text": "библиотека"}]
    reply = await make().on_message(Actor(tg_id=62, language_code="ru"),
                                    "Потерял наушники 5 декабря в 14:00 в библиотеке", [])
    assert reply.kind == "question" and "Когда" in reply.text


async def test_photo_left_undescribed_is_described_on_next_message(build):
    make, llm, _, _ = build
    actor = Actor(tg_id=26, language_code="en")
    llm.vision_offline = True
    llm.steps = [{"item": "hat", "item_category": "clothing", "original_lang": "en"}]
    question = await make().on_message(actor, "Red hat", [b"hat"])
    assert question.kind == "question" and question.draft.photo_description is None
    llm.vision_offline = False
    confirm = await make().on_message(actor, "I lost it", [])
    assert confirm.draft.photo_description == "A red hat."


async def test_model_guessed_unknown_date_still_asks_once(build):
    make, llm, _, _ = build
    actor = Actor(tg_id=27, language_code="ru")
    llm.steps = [{"kind": "lost", "item": "ключи", "item_category": "keys", "original_lang": "ru",
                  "date_status": "unknown", "place_text": "библиотека"}]
    question = await make().on_message(actor, "Потерял ключи в библиотеке", [])
    assert question.kind == "question" and "Когда" in question.text
    confirm = await make().on_message(actor, "Дату не помню", [])
    assert confirm.kind == "confirm" and confirm.draft.fields.date_status == "unknown"


async def test_place_question_once_and_invented_facts_dropped(build):
    make, llm, _, _ = build
    actor = Actor(tg_id=28, language_code="ru")
    invented = {"kind": "lost", "item": "ключи", "item_category": "keys", "original_lang": "ru",
                "date_text": "вчера", "place_text": "library"}
    llm.steps = [invented, invented]
    question = await make().on_message(actor, "Потерял ключи позавчера", [])
    assert question.kind == "question" and question.text.startswith("Где примерно")
    assert question.draft.fields.place_text is None  # "library" is not in the text
    assert question.draft.fields.date_from == question.draft.fields.date_to  # "позавчера", not "вчера"
    confirm = await make().on_message(actor, "Не знаю", [])
    assert confirm.kind == "confirm" and confirm.draft.fields.place_text is None
    llm.steps = [{"kind": "lost", "item": "нечто", "item_category": "other", "original_lang": "ru"}]
    vague = await make().on_message(Actor(tg_id=31, language_code="ru"), "Вчера возле библиотеки", [])
    assert vague.draft.fields.item is None and vague.draft.fields.kind is None
    assert vague.text == "Вы потеряли или нашли вещь?"
    llm.steps = [{"kind": "lost", "item": "синий рюкзак", "item_category": "bag", "original_lang": "ru"},
                 {"kind": "lost", "item": "синий рю", "item_category": "bag", "original_lang": "ru"}]
    actor = Actor(tg_id=32, language_code="ru")
    await make().on_message(actor, "Потерял синий рюкзак", [])
    retyped = await make().on_message(actor, "Не помню", [])
    assert retyped.draft.fields.item == "синий рюкзак"
    # "Нашел" is the student's verb, not the item: the agent asks what was found.
    llm.steps = [{"kind": "found", "item": "Нашел", "item_category": "clothing", "original_lang": "ru"}]
    verb = await make().on_message(Actor(tg_id=33, language_code="ru"), "Нашел", [])
    assert verb.kind == "question" and verb.draft.fields.item is None



async def test_photo_of_another_item_raises_a_conflict(build):
    make, llm, _, _ = build
    llm.photo_check = {"same_item": False, "conflict": "В тексте красная тетрадь, на фото термос."}
    llm.steps = [{"kind": "lost", "item": "тетрадь", "item_category": "stationery", "original_lang": "ru"}] * 2
    reply = await make().prepare_form(
        Actor(tg_id=29, language_code="ru"), {"kind": "lost", "text": "Красная тетрадь"}, [b"thermos"],
    )
    assert reply.draft.fields.conflicts == ["В тексте красная тетрадь, на фото термос."]
    question = await make().on_message(Actor(tg_id=30, language_code="ru"), "Потерял красную тетрадь", [b"x"])
    assert question.kind == "question"
    assert question.text == "В тексте красная тетрадь, на фото термос. Что точнее описывает вещь: текст или фото?"
    assert llm.checked[-1] == b"x"  # the check looks at the photo, not its one-line description


@pytest.mark.parametrize(("item", "verb"), [
    ("Нашел", True), ("нашла", True), ("потеряла", True), ("found", True), ("таптым", True),
    ("тапочки", False), ("розовая шапка", False), ("found wallet", False), ("потертый кошелек", False),
])
def test_kind_verb_is_not_an_item(item, verb):
    from lostfound.intake.fields import is_kind_verb

    assert is_kind_verb(item) is verb


async def test_only_the_photo_check_raises_a_conflict(build):
    make, llm, _, _ = build
    llm.photo_check = {"same_item": True, "conflict": None}
    llm.steps = [{"kind": "found", "item": "кроссовки", "item_category": "clothing", "original_lang": "ru",
                  "conflicts": ["На фото зарядное устройство."]}]  # extraction read only the description
    reply = await make().on_message(Actor(tg_id=34, language_code="ru"), "Нашел кроссовки", [b"sneaker"])
    assert reply.draft.fields.conflicts == []


async def test_contacts_never_reach_the_model(build):
    make, llm, _, _ = build
    sent = []
    vision, chat = llm.vision_json, llm.chat_json

    async def watch_vision(system, user, images, schema):
        sent.append(user)
        return await vision(system, user, images, schema)

    async def watch_chat(system, user, schema):
        sent.append(user)
        return await chat(system, user, schema)

    llm.vision_json, llm.chat_json = watch_vision, watch_chat
    reply = await make().prepare_form(Actor(tg_id=36, language_code="en"), {
        "kind": "lost", "text": "Blue hat, call me +7 701 123 45 67", "place_text": "library",
        "date_from": "2026-01-01", "date_to": "2026-01-01",
    }, [b"hat"])
    assert sent and not any("701" in str(part) for part in sent)
    assert reply.kind == "confirm"


async def test_cancel_drops_the_open_draft(build):
    make, _, _, _ = build
    actor = Actor(tg_id=40, language_code="en")
    assert await make().cancel(actor) is False  # nothing open yet
    question = await make().on_message(actor, "Lost a blue hat", [])
    assert question.kind == "question"
    assert await make().cancel(actor) is True
    fresh = await make().on_message(actor, "Lost a red scarf", [])
    assert fresh.draft.id != question.draft.id and "blue hat" not in fresh.draft.original_text
    assert await make().cancel(actor) is True and await make().cancel(actor) is False


@pytest.mark.parametrize(("lang", "details", "comparison"), [
    ("ru", "цвет", "объявлен"),
    ("kk", "түс", "хабарландыру"),
    ("en", "colour", "post"),
])
async def test_channel_prompt_explains_comparison_in_button_language(build, community, lang, details, comparison):
    make, _, tickets, _ = build
    community.languages = [lang, *[code for code in community.languages if code != lang]]
    other = tickets.ticket(Draft(id=uuid4(), owner_tg_id=80, channel="bot", fields={
        "kind": "lost", "item": "watch", "item_category": "other",
    }))
    tickets.others[other.id] = other
    reply = await make().start_counter_ticket(Actor(tg_id=81, language_code="en"), other.id)
    assert reply.draft.original_lang == lang
    assert details in reply.text.lower() and comparison in reply.text.lower()


async def test_intake_recovers_explicit_kind_and_block(build):
    make, llm, _, _ = build
    llm.steps = [{"item": "gloves", "original_lang": "en"}]
    reply = await make().on_message(Actor(tg_id=82), "Yesterday I lost my gloves near B block.", [])
    assert reply.kind == "confirm"
    assert reply.draft.fields.kind == "lost"
    assert reply.draft.fields.place_text == "B block"


async def test_room_before_item_survives_followups(build):
    make, llm, _, _ = build
    actor = Actor(tg_id=83)
    llm.steps = [{"original_lang": "en"}, {"original_lang": "en", "kind": "found"},
                 {"original_lang": "en", "item": "scarf"}]
    await make().on_message(actor, "D407", [])
    question = await make().on_message(actor, "I found it", [])
    assert "found" in question.text
    reply = await make().on_message(actor, "A scarf yesterday", [])
    assert reply.kind == "confirm" and reply.draft.fields.place_text == "D407"


async def test_place_quote_keeps_unconfigured_nickname(build):
    make, llm, _, _ = build
    llm.steps = [{"original_lang": "ru", "kind": "found", "item": "шарф",
                  "place_text": "library", "place_quote": "у читалки"}]
    reply = await make().on_message(Actor(tg_id=84), "Нашла шарф вчера у читалки", [])
    assert reply.kind == "confirm" and reply.draft.fields.place_text == "у читалки"


async def test_date_question_and_clock_answer(build):
    make, llm, _, _ = build
    actor = Actor(tg_id=85)
    llm.steps = [{"original_lang": "ru", "kind": "found", "item": "чехол",
                  "place_text": "library", "place_quote": "на крыше"}, {"original_lang": "ru"}]
    question = await make().on_message(actor, "Нашла чехол", [])
    assert "нашли" in question.text and "потеряли" not in question.text
    reply = await make().on_message(actor, "Вчера в 16:37", [])
    assert reply.draft.fields.time_text == "16:37"
    assert reply.draft.fields.place_text is None


@pytest.mark.parametrize(("text", "place"), [
    ("Потеряла варежки, H216, вчера", "H216"),
    ("Потеряла варежки между B block и D block", None),
    ("Потеряла планшет модели T710", None),
])
async def test_room_codes_need_location_context(build, text, place):
    make, llm, _, _ = build
    llm.steps = [{"original_lang": "ru", "kind": "lost"}]
    reply = await make().on_message(Actor(tg_id=86), text, [])
    assert reply.draft.fields.place_text == place


async def test_unknown_loss_time_does_not_use_pickup_time(build):
    make, llm, _, _ = build
    llm.steps = [{"original_lang": "en", "item": "gloves", "kind": "lost", "date_status": "unknown"}]
    reply = await make().on_message(
        Actor(tg_id=87), "I lost my gloves. No idea when. I can collect them at 16:35.", [],
    )
    assert reply.draft.fields.time_text is None


class FakeClaude(FakeLLM):
    anthropic = True

    def __init__(self):
        super().__init__()
        self.intake = {}
        self.requests = []

    async def vision_json(self, system, user, images, schema):
        if schema["title"] != "PhotoIntake":
            return await super().vision_json(system, user, images, schema)
        self.calls.append("PhotoIntake")
        self.requests.append((user, images))
        if self.vision_offline:
            raise ModelError("offline")
        answer = {"description_en": "A red hat.", "item_guess": "hat", "same_item": True, "conflict": None,
                  **self.intake}
        assert matches_schema(answer, schema, schema)
        return answer


@pytest.fixture
def claude(pool, community):
    llm, photos = FakeClaude(), FakePhotos()
    settings = Settings(database_url=os.environ["TEST_DATABASE_URL"], app_secret="test-app-secret")
    return make_intake(pool, llm, FakeTickets(), photos, community, settings), llm


HAT = {"kind": "lost", "item": "шапку", "item_category": "clothing", "original_lang": "ru",
       "date_text": "вчера", "place_text": "library"}


async def test_claude_reads_photo_and_text_can_combine_photo_and_text(claude):
    svc, llm = claude
    llm.intake = {"facts": {**HAT, "attributes": {"colors": ["красный"], "brand": None, "model": None, "marks": []}}}
    reply = await svc.on_message(
        Actor(tg_id=90), "Потерял шапку вчера в библиотеке, звоните +7 701 123 45 67", [b"hat"],
    )
    assert llm.calls == ["PhotoIntake"]
    (user, images), = llm.requests
    assert images == [b"hat"] and "701" not in user
    assert reply.kind == "confirm" and not reply.draft.needs_review
    assert reply.draft.photo_description == "A red hat."
    fields = reply.draft.fields
    assert (fields.kind, fields.item, fields.place_text, fields.date_status) == ("lost", "шапку", "library", "range")
    assert fields.attributes.colors == ["красный"] and fields.conflicts == []


async def test_claude_request_stays_inside_the_structured_output_limit(claude):
    svc, _ = claude
    assert json.dumps(svc._photo_intake_schema).count('"anyOf"') <= 16


async def test_claude_photo_of_another_item_raises_a_conflict(claude):
    svc, llm = claude
    llm.intake = {"facts": HAT, "same_item": False, "conflict": "В тексте шапка, на фото термос."}
    actor = Actor(tg_id=91)
    question = await svc.on_message(actor, "Потерял шапку вчера в библиотеке", [b"thermos"])
    assert llm.calls == ["PhotoIntake"]
    assert question.text.startswith("В тексте шапка, на фото термос. ")
    llm.steps = [{"original_lang": "ru"}]
    confirm = await svc.on_message(actor, "Верно описано в тексте", [])
    assert confirm.kind == "confirm" and confirm.draft.fields.conflicts == []
    assert llm.calls == ["PhotoIntake", "Extraction"]


async def test_claude_keeps_text_read_off_the_photo_out_of_the_card(claude):
    svc, llm = claude
    llm.intake = {
        "description_en": "A student ID card of Ali Ivanov, 123456.", "item_guess": "student ID",
        "facts": {**HAT, "kind": "found", "item": "студенческий билет Али Иванова 123456", "item_category": "id_card",
                  "place_text": "у фонтана Иванова",
                  "attributes": {"colors": ["Ivanov", "синий 123456", "синий"], "brand": "Ivanov", "model": "123456",
                                 "marks": ["Али Иванов", "царапина"]}},
    }
    reply = await svc.on_message(
        Actor(tg_id=92), "Вчера нашла потерянный синий студенческий билет у фонтана, на нём царапина", [b"id"],
    )
    draft = reply.draft
    assert reply.kind == "confirm"
    assert draft.photo_description == "Identity document"
    assert draft.fields.item == "студенческий билет" and draft.fields.place_text == "у фонтана"
    assert draft.fields.attributes.model_dump() == {
        "colors": ["синий"], "brand": None, "model": None, "marks": ["царапина"],
    }


@pytest.mark.parametrize("broken", [None, {"original_lang": "ru", "kind": "lost", "date_from": "2026-13-45"}],
                         ids=["offline", "invalid_date"])
async def test_claude_photo_failure_falls_back_to_the_text_and_holds(claude, broken):
    svc, llm = claude
    llm.vision_offline = broken is None
    llm.steps = [{**HAT, "place_text": None}]
    if broken:
        async def invalid(system, user, images, schema):
            llm.calls.append(schema["title"])
            return {"description_en": "A red hat.", "same_item": True, "facts": broken}

        working, llm.vision_json = llm.vision_json, invalid
    actor = Actor(tg_id=93)
    question = await svc.on_message(actor, "Потерял шапку вчера", [b"hat"])
    assert llm.calls == ["PhotoIntake", "Extraction"]
    assert question.kind == "question" and question.draft.fields.item == "шапку"
    assert question.draft.photo_description is None
    assert question.draft.review_reason == "photo_unchecked"
    llm.vision_offline = False
    if broken:
        llm.vision_json = working
    confirm = await svc.on_message(actor, "библиотека", [])
    assert confirm.kind == "confirm" and confirm.draft.photo_description == "A red hat."


async def test_claude_outage_resumes_with_the_saved_photo(claude):
    svc, llm = claude
    actor, text = Actor(tg_id=94), "Потерял шапку вчера в библиотеке"
    llm.offline = llm.vision_offline = True
    assert (await svc.on_message(actor, text, [b"hat"])).kind == "error"
    llm.offline = llm.vision_offline = False
    llm.calls.clear()
    llm.intake = {"facts": HAT}
    reply = await svc.on_message(actor, text, [])
    assert reply.kind == "confirm" and not reply.draft.needs_review
    assert llm.requests[-1][1] == [b"hat"]
    assert llm.calls == ["PhotoIntake"]


async def test_only_one_bot_photo_with_text_is_combined(claude, build):
    svc, llm = claude
    await svc.on_message(Actor(tg_id=95), "Lost a hat", [b"one", b"two"])
    await svc.on_message(Actor(tg_id=96), None, [b"one"])
    await svc.prepare_form(Actor(tg_id=97), {"kind": "lost", "text": "Blue hat"}, [b"one"])
    await svc.ingest_channel_post("Lost a hat", [b"one"], "ch:9")
    assert "PhotoIntake" not in llm.calls
    make, other, _, _ = build
    await make().on_message(Actor(tg_id=98), "Lost a hat", [b"one"])
    assert other.calls == ["PhotoDescription", "Extraction", "PhotoCheck"]


@pytest.mark.parametrize(("text", "days", "time", "status"), [
    ("Вчера", 1, None, "range"), ("позавчера.", 2, None, "range"), ("кеше", 1, None, "range"),
    ("Бүгін", 0, None, "range"), ("the day before yesterday", 2, None, "range"),
    ("Вчера в 16:37", 1, "16:37", "range"), ("кеше, кешке", 1, "кешке", "range"),
    ("yesterday morning", 1, "morning", "range"), ("утром", 0, "утром", "exact"),
    ("сағат 14:00", 0, "14:00", "exact"), ("Есімде жоқ", None, None, "unknown"),
    ("I don’t know", None, None, "unknown"), ("не знаю...", None, None, "unknown"),
])
def test_plain_date_answer_is_read_locally(community, text, days, time, status):
    from datetime import timedelta

    from lostfound.intake.fields import try_local_answer

    today = date(2026, 12, 9)
    fields = try_local_answer("date", text, DraftFields(item="hat", date_asked=True), today, community)
    assert fields.item == "hat" and fields.time_text == time
    assert fields.date_from == fields.date_to == (None if days is None else today - timedelta(days=days))
    assert fields.date_status == status


def test_last_week_is_read_locally(community):
    from lostfound.intake.fields import try_local_answer

    fields = try_local_answer("date", "на прошлой неделе", DraftFields(), date(2026, 12, 9), community)
    assert (fields.date_from, fields.date_to) == (date(2026, 11, 30), date(2026, 12, 6))


@pytest.mark.parametrize(("text", "place"), [
    ("Библиотека", "library"), ("кітапхана.", "library"), ("e 301", "E301"), ("Не знаю", None),
])
def test_plain_place_answer_is_read_locally(community, text, place):
    from lostfound.intake.fields import try_local_answer

    assert try_local_answer("where", text, DraftFields(), date(2026, 12, 9), community).place_text == place


@pytest.mark.parametrize(("topic", "text"), [
    ("date", "вчера, и это была не шапка, а кепка"), ("date", "вчера в библиотеке"), ("date", "вчера или позавчера"),
    ("date", "не вчера"), ("date", "не помню, вчера"), ("date", "5 декабря"), ("date", "at 5:30 pm"),
    ("date", "morning"), ("date", "библиотека"), ("date", ""),
    ("where", "библиотека или столовая"), ("where", "не в библиотеке"), ("where", "библиотека, шапка синяя"),
    ("where", "не знаю, может библиотека"), ("where", "у фонтана"), ("where", "вчера"), ("where", ""),
    ("fix", "вчера"), ("conflicts", "не знаю"), ("item", "библиотека"), ("", "вчера"),
])
def test_other_answers_are_left_to_the_model(community, topic, text):
    from lostfound.intake.fields import try_local_answer

    assert try_local_answer(topic, text, DraftFields(), date(2026, 12, 9), community) is None


async def test_plain_answers_skip_extraction_and_keep_the_language(build):
    make, llm, _, _ = build
    actor = Actor(tg_id=99, language_code="kk")
    llm.steps = [{"kind": "lost", "item": "қалпақ", "item_category": "clothing", "original_lang": "kk"}]
    question = await make().on_message(actor, "Қалпағымды жоғалттым", [])
    assert question.kind == "question"
    question = await make().on_message(actor, "кеше", [])
    assert question.kind == "question" and question.draft.original_lang == "kk"
    confirm = await make().on_message(actor, "библиотека", [])
    assert confirm.kind == "confirm" and confirm.draft.original_lang == "kk"
    assert confirm.draft.fields.place_text == "library" and confirm.draft.fields.date_status == "range"
    assert confirm.draft.original_text == "Қалпағымды жоғалттым\nкеше\nбиблиотека"
    assert llm.calls == ["Extraction", "Normalization"]
