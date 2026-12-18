from datetime import date

from aiogram.utils.formatting import CustomEmoji, Text, as_list

from lostfound.config import Community
from lostfound.locales import texts


def language(community: Community, code: str | None) -> str:
    return code if code in community.languages else community.default_language


def tr(lang: str, key: str) -> str:
    return texts(lang, "bot")[key]


def human_dates(lang: str, date_from: date | None, date_to: date | None) -> str:
    """9 декабря · 1–7 декабря · 30 ноября – 6 декабря (campus items: the year is implied)."""
    first, last = date_from or date_to, date_to or date_from
    if first is None or last is None:
        return ""
    months = texts(lang, "bot")["months"]
    def day(d: date) -> str:
        return f"{d.day} {months[d.month - 1]}"
    if first == last:
        return day(first)
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.day}–{day(last)}"
    return f"{day(first)} – {day(last)}"


_EMOJI = {"found": "📦", "lost": "🔎", "returned": "✅", "place": "📍", "date": "🗓"}


def badge(community: Community, lang: str, name: str) -> Text | None:
    """A word badge built from custom emoji tiles; the first tile's fallback carries the meaning."""
    tiles = community.emoji.badges.get(name, {}).get(lang)
    if not tiles:
        return None
    return Text(*(CustomEmoji(_EMOJI[name] if i == 0 else "▫️", custom_emoji_id=tile) for i, tile in enumerate(tiles)))


def item_summary(
    lang: str, community: Community, kind: str | None, item: str | None, place: str | None,
    date_from: date | None, date_to: date | None, time: str | None = None,
) -> Text:
    icons = community.emoji.icons

    def fact(name: str, value: str | None) -> Text | str | None:
        if not value:
            return None
        if name in icons:
            return Text(CustomEmoji(_EMOJI[name], custom_emoji_id=icons[name]), " ", value)
        return f"{tr(lang, name)}: {value}"

    head = badge(community, lang, kind) if kind else None
    lines = [head, item] if head else [": ".join(filter(None, (tr(lang, kind) if kind else None, item)))]
    dates = ", ".join(filter(None, (human_dates(lang, date_from, date_to), time)))
    return as_list(*filter(None, (*lines, fact("place", community.place_label(place)), fact("date", dates))))
