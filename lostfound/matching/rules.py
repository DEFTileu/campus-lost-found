from lostfound.config import Community
from lostfound.domain import Ticket


def _canonical(value: str | None, synonyms: dict[str, list[str]]) -> str:
    normalized = " ".join((value or "").casefold().split())
    for key, aliases in synonyms.items():
        if normalized in {" ".join(alias.casefold().split()) for alias in (key, *aliases)}:
            return " ".join(key.casefold().split())
    return normalized


def rejection_reason(lost: Ticket, found: Ticket, community: Community) -> str | None:
    categories = {lost.item_category, found.item_category}
    if len(categories) > 1 and not any(categories == set(group) for group in community.compatible):
        return "item category differs"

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
