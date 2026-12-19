import asyncio
from contextlib import asynccontextmanager
from datetime import date
from uuid import UUID

import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from lostfound.config import Settings
from lostfound.core import outbox
from lostfound.matching.reindex import reindex
from lostfound.matching.worker import reciprocal_rank_fusion, run_matcher


async def ticket(conn, kind, owner=1, **fields):
    values = {
        "kind": kind,
        "owner_tg_id": owner,
        "source": "channel" if owner is None else "bot",
        "item": "hat",
        "item_category": "clothing",
        "normalized_description": "blue hat",
        **fields,
    }
    for name in ("attributes", "user_corrections"):
        if name in values:
            values[name] = Jsonb(values[name])
    query = sql.SQL("INSERT INTO tickets ({}) VALUES ({}) RETURNING id").format(
        sql.SQL(", ").join(map(sql.Identifier, values)),
        sql.SQL(", ").join(sql.Placeholder() for _ in values),
    )
    return (await (await conn.execute(query, list(values.values()))).fetchone())["id"]


async def rows(conn, query, params=()):
    return await (await conn.execute(query, params)).fetchall()


async def work(pool, llm, photos, community, count=1, channel=""):
    stop = asyncio.Event()

    class BoundedPool:
        @asynccontextmanager
        async def connection(self):
            nonlocal count
            async with pool.connection() as conn:
                yield conn
            count -= 1
            if count == 0:
                stop.set()

    await asyncio.wait_for(
        run_matcher(
            BoundedPool(), llm, photos, community, Settings(telegram_channel_id=channel), stop,
        ),
        timeout=5,
    )


@pytest.mark.parametrize(
    ("lost_fields", "found_fields", "state", "reason"),
    [
        ({}, {"item_category": "keys"}, "notified", None),  # categories are left to the judge
        ({"item_category": "headphones"}, {"item_category": "charger"}, "notified", None),
        (
            {"date_from": date(2026, 10, 2), "date_status": "range"},
            {"date_to": date(2026, 10, 1), "date_status": "range"},
            "rejected_rule", "date",
        ),
        (
            {"date_from": date(2026, 10, 2), "date_status": "range"},
            {"date_to": date(2026, 10, 2), "date_status": "range"},
            "notified", None,
        ),
        ({"date_from": date(2026, 10, 2)}, {"date_to": date(2026, 10, 1)}, "notified", None),
        (
            {"attributes": {"brand": " APPLE ", "model": "Pro"}},
            {"attributes": {"brand": "эппл", "model": "pro"}}, "notified", None,
        ),
        (
            {"attributes": {"brand": "Apple"}},
            {"attributes": {"brand": "Samsung"}}, "rejected_rule", "brand",
        ),
        (
            {"attributes": {"model": "Pro"}},
            {"attributes": {"model": "Air"}}, "rejected_rule", "model",
        ),
        ({"attributes": {"brand": "Apple"}}, {}, "notified", None),
    ],
)
async def test_rules(pool, llm, photos, community, lost_fields, found_fields, state, reason):
    async with pool.connection() as conn:
        lost_id = await ticket(conn, "lost", **lost_fields)
        found_id = await ticket(conn, "found", 2, **found_fields)
        await outbox.emit(conn, "ticket.created", found_id, 1)
    await reindex(pool, llm)
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        [pair] = await rows(conn, "SELECT * FROM matches")
    assert (pair["lost_id"], pair["found_id"], pair["state"]) == (lost_id, found_id, state)
    if reason:
        assert reason in pair["reason"]
    assert len(llm.calls) == (state == "notified")


async def test_search_filters_and_public_card(pool, llm, photos, community):
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", 1)
        channel = await ticket(
            conn, "found", None, status="stale_check", channel_message_id=42, photo_keys=["photo"],
            original_text="Found this hat", user_corrections={"mark": "tag"},
        )
        await ticket(conn, "found", 1)
        await ticket(conn, "found", 2, status="closed")
        await ticket(conn, "lost", 2)
        old_version = await ticket(conn, "found", 2)
        old_model = await ticket(conn, "found", 2)
        await outbox.emit(conn, "ticket.created", lost, 1)
    await reindex(pool, llm)
    async with pool.connection() as conn:
        await conn.execute("UPDATE tickets SET version=2 WHERE id=%s", (old_version,))
        await conn.execute("UPDATE ticket_vectors SET model='old' WHERE ticket_id=%s", (old_model,))
    await work(pool, llm, photos, community, channel="@campus")
    async with pool.connection() as conn:
        [pair] = await rows(conn, "SELECT * FROM matches")
        [message] = await rows(conn, "SELECT * FROM outbox_messages")
    assert pair["found_id"] == channel
    assert message["to_tg_id"] == 1
    assert message["template"] == "match_card"
    assert message["dedupe_key"] == f"match_card:{pair['id']}"
    assert message["payload"]["post_url"] == "https://t.me/campus/42"
    assert message["payload"]["card"]["ticket_id"] == str(channel)
    assert message["payload"]["card"]["has_photo"] is True
    assert message["payload"]["card"]["claimable"] is False
    assert "owner_tg_id" not in message["payload"]["card"]
    [(data, images)] = llm.calls
    assert data["found"]["user_corrections"] == {"mark": "tag"}
    assert images == [b"photo"]


async def test_quota_and_rejudgment_do_not_duplicate_notification(pool, llm, photos, community):
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", 1)
        for owner in range(2, 8):
            await outbox.emit(conn, "ticket.created", await ticket(conn, "found", owner), 1)
    await reindex(pool, llm)
    await work(pool, llm, photos, community, count=6)
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT state, count(*) FROM matches GROUP BY state ORDER BY state") == [
            {"state": "notified", "count": 5}, {"state": "silent", "count": 1},
        ]
        [notified, *_] = await rows(conn, "SELECT found_id FROM matches WHERE state='notified'")
        await outbox.emit(conn, "ticket.updated", notified["found_id"], 1)
    await work(pool, llm, photos, community)
    assert len(llm.calls) == 6
    async with pool.connection() as conn:
        await conn.execute("UPDATE tickets SET version=2 WHERE id=%s", (notified["found_id"],))
        await outbox.emit(conn, "ticket.updated", notified["found_id"], 2)
    await work(pool, llm, photos, community)
    assert len(llm.calls) == 7
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT count(*) FROM outbox_messages") == [{"count": 5}]
        assert await rows(conn, "SELECT sent FROM alert_quota WHERE ticket_id=%s", (lost,)) == [
            {"sent": 5}
        ]
        assert await rows(conn, "SELECT state, found_version FROM matches WHERE found_id=%s",
                          (notified["found_id"],)) == [{"state": "notified", "found_version": 2}]


async def test_ownerless_loss_is_silent(pool, llm, photos, community):
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", None)
        await ticket(conn, "found", None)
        await outbox.emit(conn, "ticket.created", lost, 1)
    await reindex(pool, llm)
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT state FROM matches") == [{"state": "silent"}]
        assert await rows(conn, "SELECT * FROM outbox_messages") == []


@pytest.mark.parametrize("protected", ["accepted", "connected", "returned"])
async def test_protected_pair_is_not_rejudged(pool, llm, photos, community, protected):
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", 1, version=2)
        found = await ticket(conn, "found", 2)
        await conn.execute(
            "INSERT INTO matches (lost_id, found_id, lost_version, found_version, state) "
            "VALUES (%s, %s, 1, 1, %s)", (lost, found, protected),
        )
        await outbox.emit(conn, "ticket.updated", lost, 2)
    await reindex(pool, llm)
    await work(pool, llm, photos, community)
    assert llm.calls == []
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT state, lost_version FROM matches") == [
            {"state": protected, "lost_version": 1}
        ]


async def test_judge_failure_retries_without_rolling_back_other_pairs(pool, llm, photos, community):
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost")
        await ticket(conn, "found", 2, original_text="retry me")
        await ticket(conn, "found", 3, original_text="works")
        await outbox.emit(conn, "ticket.created", lost, 1)
    await reindex(pool, llm)
    llm.fail_for = "retry me"
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT state FROM matches") == [{"state": "notified"}]
        assert await rows(conn, "SELECT count(*) FROM outbox_messages") == [{"count": 1}]
        assert await rows(
            conn, "SELECT status, attempts, available_at > now() AS delayed FROM event_deliveries "
            "WHERE consumer='matcher'"
        ) == [{"status": "pending", "attempts": 1, "delayed": True}]
        await conn.execute("UPDATE event_deliveries SET available_at=now() WHERE consumer='matcher'")
    llm.fail_for = None
    await work(pool, llm, photos, community)
    assert [p["found"]["original_text"] for p, _ in llm.calls].count("works") == 1
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT count(*) FROM outbox_messages") == [{"count": 2}]
        assert await rows(conn, "SELECT status FROM event_deliveries WHERE consumer='matcher'") == [
            {"status": "done"}
        ]


async def test_worker_skips_stale_and_closed_and_finishes_pending(pool, llm, photos, community):
    async with pool.connection() as conn:
        old = await ticket(conn, "lost", version=2)
        closed = await ticket(conn, "lost", status="closed")
        norm = await ticket(conn, "lost", norm_status="pending", normalized_description=None)
        photo = await ticket(conn, "lost", photo_status="pending", photo_keys=["ab"])
        await outbox.emit(conn, "ticket.updated", old, 1)
        await outbox.emit(conn, "ticket.updated", closed, 1)
        await outbox.emit(conn, "ticket.closed", closed, 1)
        await outbox.emit(conn, "ticket.updated", norm, 1)
        await outbox.emit(conn, "ticket.updated", photo, 1)
    await work(pool, llm, photos, community, count=5)
    assert llm.embedded == ["hat\n", "blue hat\nred bottle"]
    async with pool.connection() as conn:
        assert await rows(
            conn, "SELECT status, attempts FROM event_deliveries WHERE consumer='matcher' ORDER BY event_id"
        ) == [{"status": "done", "attempts": 0}] * 5
        assert await rows(
            conn, "SELECT photo_status, photo_description FROM tickets WHERE id=%s", (photo,),
        ) == [{"photo_status": "ok", "photo_description": "red bottle"}]


async def test_reindex_replaces_model_and_version_for_open_tickets(pool, llm):
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", photo_description="blue fabric")
        await ticket(conn, "found", 2, status="closed")
        await ticket(conn, "found", 3, status="stale_check")
    assert await reindex(pool, llm) == 2
    assert "blue hat\nblue fabric" in llm.embedded
    llm.embed_model = "new-model"
    async with pool.connection() as conn:
        await conn.execute("UPDATE tickets SET version=2 WHERE id=%s", (lost,))
    assert await reindex(pool, llm) == 2
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT model, version FROM ticket_vectors ORDER BY version") == [
            {"model": "new-model", "version": 1}, {"model": "new-model", "version": 2},
        ]


async def test_search_uses_cosine_and_top_k(pool, llm, photos, community, monkeypatch):
    async def embed(texts):
        vectors = {
            "lost\n": [1.0, 0.0],
            "nearest\n": [0.01, 0.0],
            "orthogonal\n": [0.0, 3.0],
        }
        return [vectors[text] for text in texts]

    monkeypatch.setattr(llm, "embed", embed)
    community.limits.search_top_k = 1
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", normalized_description="lost")
        await ticket(conn, "found", 2, normalized_description="orthogonal")
        nearest = await ticket(conn, "found", 3, normalized_description="nearest")
        await outbox.emit(conn, "ticket.created", lost, 1)
    await reindex(pool, llm)
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT found_id FROM matches") == [{"found_id": nearest}]


async def test_search_merges_meaning_and_words(pool, llm, photos, community, monkeypatch):
    async def embed(texts):
        vectors = {
            "black wallet\n": [1.0, 0.0],
            "blue hat\n": [1.0, 0.0],  # nearest by meaning, no shared words
            "black leather wallet\n": [0.5, 0.5],  # further by meaning, shares two words
        }
        return [vectors[text] for text in texts]

    monkeypatch.setattr(llm, "embed", embed)
    community.limits.search_top_k = 1
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", normalized_description="black wallet")
        await ticket(conn, "found", 2, normalized_description="blue hat")
        wallet = await ticket(conn, "found", 3, normalized_description="black leather wallet")
        await outbox.emit(conn, "ticket.created", lost, 1)
    await reindex(pool, llm)
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT found_id FROM matches") == [{"found_id": wallet}]


def test_reciprocal_rank_fusion_prefers_tickets_in_both_lists():
    a, b, c = (UUID(int=n) for n in (1, 2, 3))
    assert reciprocal_rank_fusion([[a, b], [c, b]], 2) == [b, a]
    assert reciprocal_rank_fusion([[], []], 5) == []


async def test_two_matchers_find_both_new_tickets(pool, llm, photos, community, monkeypatch):
    embed = llm.embed

    async def slow_embed(texts):
        await asyncio.sleep(0.05)
        return await embed(texts)

    monkeypatch.setattr(llm, "embed", slow_embed)
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", 1)
        found = await ticket(conn, "found", 2)
        await outbox.emit(conn, "ticket.created", lost, 1)
        await outbox.emit(conn, "ticket.created", found, 1)

    await asyncio.gather(work(pool, llm, photos, community), work(pool, llm, photos, community))
    assert len(llm.calls) == 1
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT state FROM matches") == [{"state": "notified"}]
        assert await rows(conn, "SELECT count(*) FROM outbox_messages") == [{"count": 1}]


async def test_sql_failure_leaves_no_partial_match_or_quota(pool, llm, photos, community):
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", 1)
        await outbox.emit(conn, "ticket.created", lost, 1)
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        found = await ticket(conn, "found", 2)
        await outbox.emit(conn, "ticket.created", found, 1)
        await conn.execute(
            "ALTER TABLE outbox_messages ADD CONSTRAINT unsendable CHECK (template <> 'match_card')"
        )
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        for table in ("matches", "alert_quota", "outbox_messages"):
            assert await rows(conn, sql.SQL("SELECT * FROM {}").format(sql.Identifier(table))) == []
        assert await rows(conn, "SELECT ticket_id FROM ticket_vectors") == [{"ticket_id": lost}]
        assert await rows(
            conn, "SELECT status, attempts FROM event_deliveries WHERE consumer='matcher' ORDER BY event_id"
        ) == [{"status": "done", "attempts": 0}, {"status": "pending", "attempts": 1}]
        await conn.execute("ALTER TABLE outbox_messages DROP CONSTRAINT unsendable")
        await conn.execute("UPDATE event_deliveries SET available_at=now() WHERE consumer='matcher'")
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT state FROM matches") == [{"state": "notified"}]


async def test_matcher_discards_a_candidate_closed_during_judgment(
    pool, llm, photos, community, monkeypatch,
):
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", 1)
        found = await ticket(conn, "found", 2)
        await outbox.emit(conn, "ticket.created", lost, 1)
    await reindex(pool, llm)
    judge = llm.vision_json

    async def close_while_judging(*args):
        async with pool.connection() as conn:
            await conn.execute("UPDATE tickets SET status='closed' WHERE id=%s", (found,))
        return await judge(*args)

    monkeypatch.setattr(llm, "vision_json", close_while_judging)
    await work(pool, llm, photos, community)
    assert len(llm.calls) == 1
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT * FROM matches") == []
        assert await rows(conn, "SELECT * FROM outbox_messages") == []


def test_post_url_for_username_and_numeric_channel():
    from lostfound.matching.worker import post_url

    assert post_url("@campus", 42) == "https://t.me/campus/42"
    assert post_url("-1005824576485", 7) == "https://t.me/c/5824576485/7"
    assert post_url("", 7) is None and post_url("@campus", None) is None


@pytest.mark.parametrize(("keys", "reason", "shared"), [
    (["p1"], None, True), (["p1"], "text_private", True), ([], None, False),
    (["p1"], "photo_private", False), (["p1"], "photo_unchecked", False),
])
def test_held_photos_stay_on_the_server(keys, reason, shared):
    from lostfound.domain import Ticket
    from lostfound.matching.worker import _shareable_photo

    assert _shareable_photo(Ticket.model_construct(photo_keys=keys, review_reason=reason)) is shared


@pytest.mark.parametrize("floor, calls", [(None, 0), (-1, 1)])
async def test_weak_keyword_hit_can_skip_claude(pool, llm, photos, community, floor, calls):
    llm.anthropic = True
    llm.embed_model = "qwen3-embedding:4b"
    community.limits.min_similarity = floor

    async def embed(texts):
        return [[1., 0.] if "hat" in text else [0., 1.] for text in texts]

    llm.embed = embed
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", normalized_description="blue hat")
        await ticket(conn, "found", 2, normalized_description="blue charger")
        await outbox.emit(conn, "ticket.created", lost, 1)
    await reindex(pool, llm)
    await work(pool, llm, photos, community)
    assert len(llm.calls) == calls
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT status FROM event_deliveries WHERE consumer='matcher'") == [{"status": "done"}]


async def test_confirmed_bot_ticket_normalized_once_before_search(pool, llm, photos, community):
    llm.anthropic = True
    stages = []

    async def normalize(system, user, schema):
        stages.append(schema["title"])
        assert "blue cap" in user
        return {"normalized_description": "Blue baseball cap"}

    llm.chat_json = normalize
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost", norm_status="pending", normalized_description=None, original_text="blue cap")
        await outbox.emit(conn, "ticket.created", lost, 1)
    await work(pool, llm, photos, community)
    assert stages == ["Normalization"]
    assert llm.embedded == ["Blue baseball cap\n"]
    async with pool.connection() as conn:
        assert await rows(conn, "SELECT norm_status FROM tickets") == [{"norm_status": "ok"}]


async def test_group_retry_keeps_completed_pairs_and_sends_once(pool, llm, photos, community):
    from lostfound.llm import ModelError

    llm.anthropic = True
    community.limits.search_top_k = 6
    community.limits.alerts_per_ticket_per_day = 6
    stages = []

    async def respond(system, user, images, schema):
        stages.append(schema["title"])
        verdict = {"verdict": "match", "reason": "same hat"}
        if schema["title"] == "_StrictVerdict":
            return verdict
        if len(stages) == 1:
            raise ModelError("offline")
        return {key: verdict for key in schema["properties"]}

    llm.vision_json = respond
    async with pool.connection() as conn:
        lost = await ticket(conn, "lost")
        for owner in range(2, 8):
            await ticket(conn, "found", owner, original_text=f"hat {owner}")
        await outbox.emit(conn, "ticket.created", lost, 1)
    await reindex(pool, llm)
    await work(pool, llm, photos, community)
    async with pool.connection() as conn:
        assert len(await rows(conn, "SELECT id FROM outbox_messages")) == 1
        await conn.execute("UPDATE event_deliveries SET available_at=now() WHERE consumer='matcher'")
    await work(pool, llm, photos, community)
    assert stages == ["CandidateVerdicts", "_StrictVerdict", "CandidateVerdicts"]
    async with pool.connection() as conn:
        assert len(await rows(conn, "SELECT id FROM matches WHERE state='notified'")) == 6
        assert len(await rows(conn, "SELECT id FROM outbox_messages")) == 6
