import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, StrictBool

from lostfound.config import Community
from lostfound.contracts import Judge, LLMClient
from lostfound.domain import Kind, Ticket

from .judge import VisionJudge
from .reindex import embedding_text
from .rules import rejection_reason, similarity_floor

_PhotoPresence = Literal["neither", "lost_only", "found_only", "both"]
_Pair = tuple[UUID, UUID]


class _Row(BaseModel):
    lost: dict
    found: dict
    label: StrictBool
    item_id: str


@dataclass
class _Metrics:
    precision_numerator: int = 0
    precision_denominator: int = 0
    recall_denominator: int = 0
    recall_at_k_numerator: int = 0

    def record(self, label: bool, retrieved: bool, notified: bool) -> None:
        self.precision_numerator += label and notified
        self.precision_denominator += notified
        self.recall_denominator += label
        self.recall_at_k_numerator += label and retrieved

    def report(self) -> dict:
        return {
            **asdict(self),
            "precision": self.precision_numerator / (self.precision_denominator or 1),
            "recall": self.precision_numerator / (self.recall_denominator or 1),
            "recall_at_k": self.recall_at_k_numerator / (self.recall_denominator or 1),
        }


def _ticket(fields: dict, kind: Kind) -> Ticket:
    identity = fields.get("id", json.dumps(fields, sort_keys=True, ensure_ascii=False))
    ticket_id = uuid5(NAMESPACE_URL, f"lostfound/eval/{kind}/{identity}")
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    owner = fields.get("owner_tg_id", 1 if kind == "lost" else 2)
    values = {
        "version": 1, "owner_tg_id": owner, "source": "channel" if owner is None else "bot",
        "status": "open", "attributes": {}, "place_text": None, "date_from": None, "date_to": None,
        "date_status": "range" if fields.get("date_from") or fields.get("date_to") else "unknown",
        "original_text": "", "original_lang": "en", "user_corrections": {}, "photo_keys": [],
        "photo_description": None, "normalized_description": None, "norm_status": "ok",
        "photo_status": "ok" if fields.get("photo_keys") else "none",
        "channel_message_id": None, "created_at": epoch, "updated_at": epoch,
        "last_confirmed_at": epoch, "closed_at": None, "close_reason": None,
        **fields, "id": ticket_id, "kind": kind,
    }
    if fields.get("kind", kind) != kind:
        raise ValueError(f"Expected a {kind} ticket")
    return Ticket.model_validate(values)


def _unit(vector: list[float]) -> list[float]:
    norm = math.hypot(*vector)
    if not norm or not math.isfinite(norm):
        raise ValueError("Expected a finite, nonzero embedding")
    return [value / norm for value in vector]


def _similarity(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


def _searchable(ticket: Ticket) -> bool:
    return ticket.status != "closed" and "pending" not in (ticket.norm_status, ticket.photo_status)


def _photo(ticket: Ticket, root: Path) -> bytes | None:
    if not ticket.photo_keys:
        return None
    path = (root / ticket.photo_keys[0]).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Eval photo paths must stay inside the dataset directory")
    return path.read_bytes()


def _photo_presence(lost: Ticket, found: Ticket) -> _PhotoPresence:
    if lost.photo_keys and found.photo_keys:
        return "both"
    if lost.photo_keys:
        return "lost_only"
    return "found_only" if found.photo_keys else "neither"


async def run_eval(path: str | Path, llm: LLMClient, community: Community) -> dict:
    dataset = Path(path).resolve()
    tickets: dict[UUID, Ticket] = {}
    labels: dict[_Pair, bool] = {}
    with dataset.open(encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            if not line.strip():
                continue
            try:
                row = _Row.model_validate_json(line)
                lost, found = _ticket(row.lost, "lost"), _ticket(row.found, "found")
                for ticket in (lost, found):
                    if tickets.setdefault(ticket.id, ticket) != ticket:
                        raise ValueError("Conflicting reports with the same ticket ID")
                if labels.setdefault((lost.id, found.id), row.label) != row.label:
                    raise ValueError("Conflicting labels for the same pair")
            except ValueError as error:
                raise ValueError(f"{dataset}:{number}: {error}") from error

    searchable = [ticket for ticket in tickets.values() if _searchable(ticket)]
    vectors = {}
    # Keep embedding requests bounded on larger evaluation datasets.
    for offset in range(0, len(searchable), 64):
        batch = searchable[offset:offset + 64]
        embeddings = await llm.embed([embedding_text(ticket) for ticket in batch])
        vectors.update((ticket.id, _unit(vector)) for ticket, vector in zip(batch, embeddings, strict=True))

    judge: Judge = VisionJudge(llm, community.brand_synonyms)
    found_tickets = [ticket for ticket in searchable if ticket.kind == "found"]
    retrieved: set[_Pair] = set()
    notified: set[_Pair] = set()
    k = community.limits.search_top_k
    floor = similarity_floor(llm, community)
    for lost in (ticket for ticket in searchable if ticket.kind == "lost"):
        candidates = [
            found for found in found_tickets
            if lost.owner_tg_id is None or found.owner_tg_id != lost.owner_tg_id
        ]
        candidates.sort(key=lambda found: (-_similarity(vectors[lost.id], vectors[found.id]), found.id))
        sent = 0
        eligible = []
        for found in candidates[:k]:
            if floor > -1 and _similarity(vectors[lost.id], vectors[found.id]) < floor:
                continue
            pair = (lost.id, found.id)
            retrieved.add(pair)
            if rejection_reason(lost, found, community):
                continue
            eligible.append((found, _photo(found, dataset.parent)))
        for group in batched(eligible, judge.group_size):
            results = await judge.judge_group(lost, _photo(lost, dataset.parent), list(group))
            for (found, _), verdict in zip(group, results, strict=True):
                if (
                    verdict.verdict == "match" and lost.owner_tg_id is not None
                    and sent < community.limits.alerts_per_ticket_per_day
                ):
                    notified.add((lost.id, found.id))
                    sent += 1

    metrics = _Metrics()
    languages: dict[str, _Metrics] = {}
    photos: dict[_PhotoPresence, _Metrics] = {}
    for pair in sorted(labels.keys() | notified):
        label = labels.get(pair, False)
        lost, found = (tickets[ticket_id] for ticket_id in pair)
        lang_pair = f"{lost.original_lang}/{found.original_lang}"
        for group in (
            metrics, languages.setdefault(lang_pair, _Metrics()),
            photos.setdefault(_photo_presence(lost, found), _Metrics()),
        ):
            group.record(label, pair in retrieved, pair in notified)

    report = metrics.report()
    return {
        **report,
        "k": k,
        "passes_70": report["precision"] >= 0.7,
        "unlabeled_notifications": len(notified.difference(labels)),
        "by_language_pair": {key: group.report() for key, group in languages.items()},
        "by_photo_presence": {key: group.report() for key, group in photos.items()},
    }
