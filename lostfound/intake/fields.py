import re
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from lostfound.config import Community
from lostfound.domain import Actor, DraftFields

Language = Literal["ru", "kk", "en"]


class Extraction(DraftFields):
    original_lang: Language
    date_text: str | None = None


class Question(BaseModel):
    question: str | None


class Normalization(BaseModel):
    normalized_description: str = Field(min_length=1)


DATE_PHRASES = (
    (("today", "сегодня", "бүгін"), 0),
    (("yesterday", "вчера", "кеше"), 1),
    (("the day before yesterday", "позавчера", "алдыңгүні", "алдыңғы күні"), 2),
)
LAST_WEEK = {"last week", "на прошлой неделе", "прошлая неделя", "өткен аптада", "өткен апта"}
UNKNOWN_DATE = {
    "не помню", "не знаю", "не уверен", "не уверена", "есімде жоқ", "білмеймін",
    "i don't remember", "don't remember", "i do not remember", "i don't know",
    "don't know", "not sure", "no idea", "unknown",
}


def language_for(actor: Actor | None, community: Community, text: str = "") -> Language:
    if re.search(r"[әіңғүұқөһ]", text, re.IGNORECASE):
        return "kk"
    if re.search(r"[а-яё]", text, re.IGNORECASE):
        return "ru"
    if re.search(r"\b[A-Za-z]{2,}\s+[A-Za-z]{2,}\b", text):
        return "en"
    preferred = (actor.language_code or "").lower().split("-")[0] if actor else ""
    if preferred in {"en", "kk", "ru"}:
        return preferred
    fallback = community.default_language
    return fallback if fallback in {"en", "kk", "ru"} else "en"


def canonical_place(value: str | None, community: Community) -> str | None:
    if value:
        value = value.strip()
        key = " ".join(value.casefold().split())
        words = f" {re.sub(r'[^\w]+', ' ', key)} "
        for place, aliases in community.places.items():
            names = {" ".join(alias.casefold().split()) for alias in (place, *aliases)}
            # Exact name, or an alias inside a phrase: "кітапхана маңында" -> library.
            if key in names or any(f" {name} " in words for name in names):
                return place
    return value or None


def answer_is_unknown(text: str) -> bool:
    return text.casefold().replace("’", "'").strip(" .!?,…") in UNKNOWN_DATE


def set_dates(fields: DraftFields, phrase: str | None, today: date) -> None:
    phrase = (phrase or "").casefold().strip(" .!?,…")
    if phrase in LAST_WEEK:
        monday = today - timedelta(days=today.weekday())
        fields.date_from, fields.date_to = monday - timedelta(days=7), monday - timedelta(days=1)
        fields.date_status = "range"
        return
    for aliases, days in DATE_PHRASES:
        if phrase in aliases:
            fields.date_from = fields.date_to = today - timedelta(days=days)
            fields.date_status = "range"
            return
    if fields.date_status == "unknown" or answer_is_unknown(phrase):
        fields.date_status = "unknown"
        fields.date_from = fields.date_to = None
    elif fields.date_from or fields.date_to:
        fields.date_from = fields.date_from or fields.date_to
        fields.date_to = fields.date_to or fields.date_from
        if fields.date_from > fields.date_to:
            raise ValueError("Date range is reversed")
        if fields.date_status != "range" or fields.date_from != fields.date_to:
            fields.date_status = "exact" if fields.date_from == fields.date_to else "range"
    else:
        fields.date_status = None
