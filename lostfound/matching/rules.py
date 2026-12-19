from lostfound.config import Community
from lostfound.contracts import LLMClient
from lostfound.domain import Ticket


def similarity_floor(llm: LLMClient, community: Community) -> float:
    configured = community.limits.min_similarity
    if configured is not None:
        return configured
    if llm.anthropic and llm.embed_model == "qwen3-embedding:4b":
        return 0.45
    return -1


def _canonical(value: str | None, synonyms: dict[str, list[str]]) -> str:
    normalized = " ".join((value or "").casefold().split())
    for key, aliases in synonyms.items():
        if normalized in {" ".join(alias.casefold().split()) for alias in (key, *aliases)}:
            return " ".join(key.casefold().split())
    return normalized


def rejection_reason(lost: Ticket, found: Ticket, community: Community) -> str | None:
    # No category rule: the small model often picks the wrong category; the judge sees the item.
    if (
        lost.date_status != "unknown"
        and found.date_status != "unknown"
        and lost.date_from is not None
        and found.date_to is not None
        and found.date_to < lost.date_from
    ):
        return "found date precedes lost date"

    for field in ("brand", "model"):
        left = _canonical(getattr(lost.attributes, field), community.brand_synonyms)
        right = _canonical(getattr(found.attributes, field), community.brand_synonyms)
        if left and right and left != right:
            return f"{field} differs"
    return None
