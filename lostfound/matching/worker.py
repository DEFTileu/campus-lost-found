import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from itertools import batched, pairwise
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
from lostfound.core.service import _public_card
from lostfound.domain import DraftFields, MatchState, Ticket
from lostfound.intake import describe_photo, normalize_description

from .judge import VisionJudge
from .reindex import embedding_text, write_vector
from .rules import rejection_reason, similarity_floor

_PROTECTED_STATES = ("accepted", "connected", "returned")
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
    eligible: list[Ticket]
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
        "SELECT * FROM tickets WHERE id=%s AND moderation IN ('visible','masked') AND status <> 'closed' FOR NO KEY UPDATE",
        (event["entity_id"],),
    )
    row = await cur.fetchone()
    if row is None or row["version"] > event["version"]:
        return {}
    if row["version"] != event["version"]:
        raise ValueError("Matcher event version exceeds the ticket version")
    return {"ticket": Ticket.model_validate(row)}


# A photo the local privacy check flagged or could not read never goes to the matching model.
_PHOTO_HOLDS = {"photo_private", "photo_unchecked"}


def _shareable_photo(ticket: Ticket) -> bool:
    return bool(ticket.photo_keys) and ticket.review_reason not in _PHOTO_HOLDS


async def _index(state: _State, runtime: Runtime[_Context]) -> _State:
    context = runtime.context
    ticket = state["ticket"]
    if ticket.photo_status == "pending":
        # Saved while the vision model was down: finish the description here (fails → retry).
        descriptions = [
            (await describe_photo(context.llm, await context.photos.get(key))).description_en
            for key in ticket.photo_keys
        ] if _shareable_photo(ticket) else []
        ticket.photo_description, ticket.photo_status = "\n".join(descriptions), "ok"
        await context.conn.execute(
            "UPDATE tickets SET photo_description=%s, photo_status='ok' WHERE id=%s",
            (ticket.photo_description, ticket.id),
        )
    if ticket.norm_status == "pending" and ticket.source == "bot" and context.llm.anthropic:
        ticket.normalized_description = await normalize_description(
            context.llm, DraftFields.model_validate(ticket, from_attributes=True),
            ticket.original_text, ticket.photo_description,
        )
        ticket.norm_status = "ok"
        await context.conn.execute(
            "UPDATE tickets SET normalized_description=%s, norm_status='ok' WHERE id=%s",
            (ticket.normalized_description, ticket.id),
        )
    [embedding] = await context.llm.embed([embedding_text(ticket)])
    await write_vector(context.conn, ticket, context.llm.embed_model, embedding)
    return {"vector": Vector(embedding).to_text()}


# ---------------------------------------------------------------------------
# Hybrid search: the V3 recipe from the RAG experiment on the SDU channel.
# Two rankings of the same candidates (by meaning and by words) merged with RRF.
# ---------------------------------------------------------------------------

_RRF_K = 60  # standard RRF constant; the experiment used the same value

# Who can be a candidate: the opposite kind, visible, open, another owner, indexed by the current model.
_CANDIDATES = """
    FROM tickets t
    JOIN ticket_vectors v ON v.ticket_id=t.id AND v.version=t.version
    WHERE t.kind <> %(kind)s AND t.moderation IN ('visible','masked') AND t.status IN ('open', 'stale_check')
      AND (t.owner_tg_id IS NULL OR %(owner)s::bigint IS NULL OR t.owner_tg_id <> %(owner)s)
      AND v.model=%(model)s
"""

# The same text as embedding_text(): normalized English description plus the photo description.
_WORDS = "to_tsvector('english', coalesce(nullif(t.normalized_description, ''), t.item) || ' ' || coalesce(t.photo_description, ''))"


async def _ids_by_meaning(conn: AsyncConnection, params: dict) -> list[UUID]:
    """Ranking 1: nearest embeddings first (pgvector cosine distance)."""
    cur = await conn.execute(
        f"SELECT t.id {_CANDIDATES} ORDER BY v.embedding <=> %(vector)s::vector, t.id LIMIT %(limit)s",
        params,
    )
    return [row["id"] for row in await cur.fetchall()]


async def _ids_by_words(conn: AsyncConnection, params: dict) -> list[UUID]:
    """Ranking 2: Postgres full-text search, tickets sharing more words with ours first."""
    if not params["words"]:
        return []
    # shortcut: the text vector is computed per query; add a GIN index on it when a community has 10k+ open tickets.
    cur = await conn.execute(
        f"""SELECT t.id {_CANDIDATES}
              AND {_WORDS} @@ to_tsquery('english', %(words)s)
            ORDER BY ts_rank({_WORDS}, to_tsquery('english', %(words)s)) DESC, t.id
            LIMIT %(limit)s""",
        params,
    )
    return [row["id"] for row in await cur.fetchall()]


def reciprocal_rank_fusion(rankings: list[list[UUID]], limit: int) -> list[UUID]:
    """Merge rankings: score = sum of 1 / (60 + place). A ticket found by both methods rises to the top."""
    scores: dict[UUID, float] = {}
    for ranking in rankings:
        for place, ticket_id in enumerate(ranking, start=1):
            scores[ticket_id] = scores.get(ticket_id, 0.0) + 1 / (_RRF_K + place)
    return sorted(scores, key=lambda ticket_id: (-scores[ticket_id], ticket_id))[:limit]


async def _search(state: _State, runtime: Runtime[_Context]) -> _State:
    context = runtime.context
    ticket = state["ticket"]
    top_k = context.community.limits.search_top_k

    # Block 1: what we search with.
    params = {
        "kind": ticket.kind,
        "owner": ticket.owner_tg_id,
        "model": context.llm.embed_model,
        "vector": state["vector"],
        "words": " | ".join(re.findall(r"\w+", embedding_text(ticket))),  # any word may match
        # Each list looks deeper than the final cut, so a ticket found by both methods can climb into it.
        "limit": 2 * top_k,
    }

    # Block 2: two rankings of the same candidates.
    by_meaning = await _ids_by_meaning(context.conn, params)
    by_words = await _ids_by_words(context.conn, params)

    # Block 3: merge them and keep the best top_k.
    ids = reciprocal_rank_fusion([by_meaning, by_words], top_k)

    # Block 4: load the tickets in the merged order.
    floor = similarity_floor(context.llm, context.community)
    cur = await context.conn.execute(
        """SELECT t.* FROM tickets t JOIN ticket_vectors v ON v.ticket_id=t.id AND v.version=t.version
           WHERE t.id = ANY(%s) AND v.model=%s
             AND (%s::float8 <= -1 OR 1 - (v.embedding <=> %s::vector) >= %s)""",
        (ids, context.llm.embed_model, floor, state["vector"], floor),
    )
    tickets = {row["id"]: Ticket.model_validate(row) for row in await cur.fetchall()}
    return {"candidates": [tickets[ticket_id] for ticket_id in ids if ticket_id in tickets]}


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
            eligible.append(found if state["ticket"].kind == "lost" else lost)
    return {"eligible": eligible, "decisions": decisions}


async def _judge(state: _State, runtime: Runtime[_Context]) -> _State:
    context = runtime.context
    decisions = list(state["decisions"])
    errors = []
    anchor = state["ticket"]

    async def photo(ticket: Ticket) -> bytes | None:
        return await context.photos.get(ticket.photo_keys[0]) if _shareable_photo(ticket) else None

    anchor_photo = await photo(anchor) if state["eligible"] else None
    candidates = []
    for other in state["eligible"]:
        try:
            candidates.append((other, await photo(other)))
        except (OSError, ValueError) as error:
            errors.append(f"{other.id}: {type(error).__name__}: {error}")
    for group in batched(candidates, context.judge.group_size):
        try:
            results = await context.judge.judge_group(anchor, anchor_photo, list(group))
        except Exception as error:  # noqa: BLE001
            errors.append(f"{anchor.id}: {type(error).__name__}: {error}")
            continue
        for (other, _), verdict in zip(group, results, strict=True):
            lost, found = (anchor, other) if anchor.kind == "lost" else (other, anchor)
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
               WHERE id=%s AND version=%s AND moderation IN ('visible','masked') AND status IN ('open', 'stale_check')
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
            card = _public_card(found)
            payload = {"match_id": str(pair["id"]), "card": card.model_dump(mode="json")}
            channel = context.settings.telegram_channel_id
            if url := post_url(channel, card.channel_message_id):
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
