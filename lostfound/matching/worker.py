import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from typing import TypedDict
from uuid import UUID
from zoneinfo import ZoneInfo

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pgvector import Vector
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from lostfound.config import Community, Settings
from lostfound.contracts import Judge, LLMClient, PhotoStore
from lostfound.core import outbox
from lostfound.domain import MatchState, PublicCard, Ticket
from lostfound.intake import describe_photo

from .judge import VisionJudge
from .reindex import embedding_text, write_vector
from .rules import rejection_reason

_PROTECTED_STATES = ("declined", "connected", "returned", "claimed", "accepted")
_CONSUMER = "matcher"


class _Event(TypedDict):
    event_id: int
    entity_id: UUID
    version: int
    type: str
    attempts: int


@dataclass
class _Context:
    conn: AsyncConnection
    llm: LLMClient
    judge: Judge
    photos: PhotoStore
    community: Community
    settings: Settings


@dataclass
class _Decision:
    lost: Ticket
    found: Ticket
    state: MatchState
    reason: str


class _State(TypedDict, total=False):
    event: _Event
    ticket: Ticket
    vector: str
    candidates: list[Ticket]
    pairs: list[tuple[Ticket, Ticket]]
    eligible: list[tuple[Ticket, Ticket]]
    decisions: list[_Decision]
    errors: list[str]


def post_url(channel: str, message_id: int | None) -> str | None:
    if message_id is None:
        return None
    if re.fullmatch(r"@[A-Za-z0-9_]+", channel):
        return f"https://t.me/{channel[1:]}/{message_id}"
    if re.fullmatch(r"-100\d+", channel):  # numeric id: t.me/c/<id without -100>
        return f"https://t.me/c/{channel[4:]}/{message_id}"
    return None


async def _load(state: _State, runtime: Runtime[_Context]) -> _State:
    event = state["event"]
    if event["type"] == "ticket.closed":
        return {}

    cur = await runtime.context.conn.execute(
        "SELECT * FROM tickets WHERE id=%s AND status <> 'closed' FOR NO KEY UPDATE",
        (event["entity_id"],),
    )
    row = await cur.fetchone()
    if row is None or row["version"] > event["version"]:
        return {}
    if row["version"] != event["version"]:
        raise ValueError("Matcher event version exceeds the ticket version")
    return {"ticket": Ticket.model_validate(row)}


async def _index(state: _State, runtime: Runtime[_Context]) -> _State:
    context = runtime.context
    ticket = state["ticket"]
    if ticket.photo_status == "pending":
        # Saved while the vision model was down: finish the description here (fails → retry).
        descriptions = [
            (await describe_photo(context.llm, await context.photos.get(key))).description_en
            for key in ticket.photo_keys
        ]
        ticket.photo_description, ticket.photo_status = "\n".join(descriptions), "ok"
        await context.conn.execute(
            "UPDATE tickets SET photo_description=%s, photo_status='ok' WHERE id=%s",
            (ticket.photo_description, ticket.id),
        )
    [embedding] = await context.llm.embed([embedding_text(ticket)])
    await write_vector(context.conn, ticket, context.llm.embed_model, embedding)
    return {"vector": Vector(embedding).to_text()}


async def _search(state: _State, runtime: Runtime[_Context]) -> _State:
    context = runtime.context
    ticket = state["ticket"]
    cur = await context.conn.execute(
        """SELECT t.* FROM tickets t
           JOIN ticket_vectors v ON v.ticket_id=t.id AND v.version=t.version
           WHERE t.kind <> %s AND t.status IN ('open', 'stale_check')
             AND (t.owner_tg_id IS NULL OR %s::bigint IS NULL OR t.owner_tg_id <> %s)
             AND v.model=%s
           ORDER BY v.embedding <=> %s::vector, t.id LIMIT %s""",
        (ticket.kind, ticket.owner_tg_id, ticket.owner_tg_id, context.llm.embed_model,
         state["vector"], context.community.limits.search_top_k),
    )
    return {"candidates": [Ticket.model_validate(row) for row in await cur.fetchall()]}


def _orient(state: _State) -> _State:
    ticket = state["ticket"]
    return {"pairs": [
        (ticket, candidate) if ticket.kind == "lost" else (candidate, ticket)
        for candidate in state["candidates"]
    ]}


async def _rules(state: _State, runtime: Runtime[_Context]) -> _State:
    context = runtime.context
    eligible = []
    decisions = []
    for lost, found in state["pairs"]:
        cur = await context.conn.execute(
            "SELECT state, lost_version, found_version FROM matches WHERE lost_id=%s AND found_id=%s",
            (lost.id, found.id),
        )
        previous = await cur.fetchone()
        if previous and (
            previous["state"] in _PROTECTED_STATES or
            (previous["lost_version"], previous["found_version"]) == (lost.version, found.version)
        ):
            continue
        reason = rejection_reason(lost, found, context.community)
        if reason:
            decisions.append(_Decision(lost, found, "rejected_rule", reason))
        else:
            eligible.append((lost, found))
    return {"eligible": eligible, "decisions": decisions}


async def _judge(state: _State, runtime: Runtime[_Context]) -> _State:
    context = runtime.context
    decisions = list(state["decisions"])
    errors = []
    for lost, found in state["eligible"]:
        try:
            lost_photo = await context.photos.get(lost.photo_keys[0]) if lost.photo_keys else None
            found_photo = await context.photos.get(found.photo_keys[0]) if found.photo_keys else None
            verdict = await context.judge.judge(lost, found, lost_photo, found_photo)
        # A failure in either external provider must leave the other pairs eligible.
        except Exception as error:  # noqa: BLE001
            errors.append(f"{lost.id}/{found.id}: {type(error).__name__}: {error}")
            continue
        new_state = "silent" if verdict.verdict == "match" else "judged_no"
        decisions.append(_Decision(lost, found, new_state, verdict.reason))
    return {"decisions": decisions, "errors": errors}


async def _notify(state: _State, runtime: Runtime[_Context]) -> _State:
    context = runtime.context
    conn = context.conn
    day = datetime.now(ZoneInfo(context.community.timezone)).date()
    for decision in state["decisions"]:
        lost, found = decision.lost, decision.found
        other = found if state["ticket"].kind == "lost" else lost
        # A candidate may have changed while the judge was working.
        current = await conn.execute(
            """SELECT channel_message_id FROM tickets
               WHERE id=%s AND version=%s AND status IN ('open', 'stale_check')
               FOR NO KEY UPDATE""",
            (other.id, other.version),
        )
        row = await current.fetchone()
        if row is None:
            continue
        cur = await conn.execute(
            """INSERT INTO matches (lost_id, found_id, lost_version, found_version, state, reason)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (lost_id, found_id) DO UPDATE
               SET lost_version=excluded.lost_version, found_version=excluded.found_version,
                   state=excluded.state, reason=excluded.reason, updated_at=now()
               WHERE matches.state <> ALL(%s)
                 AND (matches.lost_version, matches.found_version)
                     <> (excluded.lost_version, excluded.found_version)
               RETURNING id""",
            (lost.id, found.id, lost.version, found.version, decision.state, decision.reason,
             list(_PROTECTED_STATES)),
        )
        pair = await cur.fetchone()
        limit = context.community.limits.alerts_per_ticket_per_day
        if pair is None or decision.state != "silent" or lost.owner_tg_id is None:
            continue

        dedupe_key = f"match_card:{pair['id']}"
        queued = await conn.execute(
            "SELECT 1 FROM outbox_messages WHERE dedupe_key=%s", (dedupe_key,),
        )
        if await queued.fetchone() is None:
            if limit <= 0 or not await outbox.take_alert_quota(conn, lost.id, day, limit):
                continue
            if other.id == found.id:
                found = found.model_copy(update={"channel_message_id": row["channel_message_id"]})
            card = PublicCard(
                ticket_id=found.id, kind=found.kind, item=found.item, item_category=found.item_category,
                original_text=found.original_text, place_text=found.place_text,
                date_from=found.date_from, date_to=found.date_to,
                has_photo=bool(found.photo_keys) and found.item_category != "id_card",
                channel_message_id=found.channel_message_id,
                claimable=found.owner_tg_id is not None,
            )
            payload = {"match_id": str(pair["id"]), "card": card.model_dump(mode="json")}
            channel = context.settings.telegram_channel_id
            if found.owner_tg_id is None and (url := post_url(channel, found.channel_message_id)):
                payload["post_url"] = url
            await outbox.send_msg(conn, lost.owner_tg_id, "match_card", payload, dedupe_key)
        await conn.execute("UPDATE matches SET state='notified' WHERE id=%s", (pair["id"],))
    return {}


def _build_graph():
    graph = StateGraph(_State, context_schema=_Context)
    graph.add_node("load", _load)
    graph.add_node("index", _index)
    graph.add_node("search", _search)
    graph.add_node("orient", _orient)
    graph.add_node("rules", _rules)
    graph.add_node("judge", _judge)
    graph.add_node("notify", _notify)
    graph.add_edge(START, "load")
    graph.add_conditional_edges("load", lambda state: "ticket" in state, {True: "index", False: END})
    stages = ("index", "search", "orient", "rules", "judge", "notify", END)
    for source, target in pairwise(stages):
        graph.add_edge(source, target)
    return graph.compile()


async def run_matcher(
    pool: AsyncConnectionPool,
    llm: LLMClient,
    photos: PhotoStore,
    community: Community,
    settings: Settings,
    stop: asyncio.Event,
) -> None:
    graph = _build_graph()
    judge = VisionJudge(llm, community.brand_synonyms)
    while not stop.is_set():
        async with pool.connection() as conn, conn.transaction():
            event = await outbox.claim_next(conn, _CONSUMER)
            if event is not None:
                # Concurrent workers must see each other's vectors before searching.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('lostfound'), hashtext('matcher'))",
                )
                try:
                    async with conn.transaction():
                        result = await graph.ainvoke(
                            {"event": event},
                            context=_Context(conn, llm, judge, photos, community, settings),
                        )
                except Exception as error:  # noqa: BLE001
                    errors = [f"{type(error).__name__}: {error}"]
                else:
                    errors = result.get("errors", [])

                if errors:
                    await outbox.fail(
                        conn, event["event_id"], _CONSUMER, event["attempts"], "; ".join(errors),
                    )
                else:
                    await outbox.done(conn, event["event_id"], _CONSUMER)
        if event is None:
            try:
                await asyncio.wait_for(stop.wait(), timeout=1)
            except TimeoutError:
                pass
