import re
from datetime import date, timedelta

from pydantic import BaseModel, Field

from lostfound.config import Community
from lostfound.domain import Actor, DraftFields, Kind


class Extraction(DraftFields):
    original_lang: str  # one of community.languages, enforced by the extraction schema
    date_text: str | None = None
    place_quote: str | None = None


class PhotoCheck(BaseModel):
    same_item: bool
    conflict: str | None = None


class PhotoIntake(PhotoCheck):
    description_en: str
    item_guess: str | None = None
    facts: Extraction


class Normalization(BaseModel):
    normalized_description: str = Field(min_length=1)


# Searched as whole words inside the phrase: "Кеше асханада", "вчерашний зонт".
# Longer spans first: "the day before yesterday" must not read as "yesterday".
DATE_PHRASES = (
    (r"the day before yesterday|позавчера\w*|алдыңгүні|алдыңғы күні", 2),
    (r"yesterday|вчера|вчерашн\w*|кеше|кешегі", 1),
    (r"today|сегодня\w*|бүгін\w*", 0),
)
# A clock time or part of the day with no date ("в 14:00", "утром") means today,
# unless the phrase names a date the rules can't read ("5 декабря", "last Friday", "12.11").
CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d"
TODAY_TIME = (
    CLOCK + r"|утром|днём|днем|вечером|this morning|this afternoon|this evening"
    r"|таңертең|түсте|кешке"
)
EXPLICIT_DATE = (
    r"\d{1,2}[./]\d{1,2}|\d{4}-\d{2}-\d{2}|январ\w*|феврал\w*|март\w*|апрел\w*|ма[йяе]|июн\w*"
    r"|июл\w*|август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*|понедельник\w*|вторник\w*"
    r"|сред[аеуы]|четверг\w*|пятниц\w*|суббот\w*|воскресень\w*|прошл\w*|назад|неделю"
    r"|january|february|march|april|may|june|july|august|september|october|november|december"
    r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday|last|ago"
    r"|қаңтар\w*|ақпан\w*|наурыз\w*|сәуір\w*|мамыр\w*|маусым\w*|шілде\w*|тамыз\w*|қыркүйек\w*"
    r"|қазан\w*|қараша\w*|желтоқсан\w*|дүйсенбі\w*|сейсенбі\w*|сәрсенбі\w*|бейсенбі\w*|жұма\w*"
    r"|сенбі\w*|жексенбі\w*|өткен\w*|бұрын"
)
LAST_WEEK = r"last week|на прошлой неделе|прошлая неделя|прошлой неделе|өткен апта\w*"
UNKNOWN_DATE = {
    "не помню", "не знаю", "не уверен", "не уверена", "есімде жоқ", "білмеймін",
    "i don't remember", "don't remember", "i do not remember", "i don't know",
    "don't know", "not sure", "no idea", "unknown",
}


# Letters that give a language away, checked in order: Kazakh text also has Russian letters.
_SCRIPTS = (("kk", r"[әіңғүұқөһ]"), ("ru", r"[а-яё]"), ("en", r"\b[A-Za-z]{2,}\s+[A-Za-z]{2,}\b"))


def language_for(actor: Actor | None, community: Community, text: str = "") -> str:
    """The text's own letters first, then the Telegram language, then the community default."""
    written = next((lang for lang, letters in _SCRIPTS if re.search(letters, text, re.IGNORECASE)), None)
    preferred = (actor.language_code or "").lower().split("-")[0] if actor else ""
    for lang in (written, preferred):
        if lang in community.languages:
            return lang
    return community.default_language


def _alias(name: str) -> str:
    # Long names may change their last two letters (столовая -> столовой); short codes may not.
    return rf" {re.escape(name[:-2])}\w* " if len(name) >= 6 else f" {re.escape(name)} "


def _names(place: str, community: Community) -> set[str]:
    return {" ".join(name.casefold().split()) for name in (place, *community.places[place])}


def canonical_place(value: str | None, community: Community) -> str | None:
    if value:
        value = value.strip()
        key = " ".join(value.casefold().split())
        words = f" {re.sub(r'[^\w]+', ' ', key)} "
        for place in community.places:
            names = _names(place, community)
            # Exact name, or an alias inside a phrase with a case ending:
            # "кітапхана маңында", "асханада", "в столовой" -> the place.
            if key in names or any(re.search(_alias(name), words) for name in names):
                return place
    return value or None


def _has(pattern: str, phrase: str) -> bool:
    return re.search(rf"(?<!\w)(?:{pattern})(?!\w)", phrase) is not None


PLACEHOLDER_ITEMS = {
    "item", "thing", "object", "something", "unknown", "unknown item", "нечто", "что-то",
    "вещь", "предмет", "зат", "бірдеңе", "нәрсе",
}
_KIND_WORDS = (
    r"(?<!\w)(?:потер|утер|утрат|забыл|оставил|нашл|нашё|нашел|найд|находк|жоғал|ұмыт|тап|тау"
    r"|lost|lose|losing|found|find|left)"
)


# The student's verb, not the item: «Нашел», «потеряла», «found», «таптым».
_KIND_VERB = r"(?:нашл|нашё|нашел|найд|потеря|утеря|забыл|оставил|lost|found|жоғалт|ұмыт|тапты|тауып)\w*"


def is_kind_verb(item: str) -> bool:
    return re.fullmatch(rf"{_KIND_VERB}(?:\s+{_KIND_VERB})*", item.casefold().strip()) is not None


def names_kind(text: str) -> bool:
    return re.search(_KIND_WORDS, text.casefold()) is not None


def explicit_kind(text: str) -> Kind | None:
    verbs = re.findall(r"\bi (lost|found)\b", text.casefold())
    if len(verbs) == 1:
        return "lost" if verbs[0] == "lost" else "found"
    return None


def clock_time(text: str) -> str | None:
    if mentions_unknown(text):
        return None
    times = re.findall(rf"\b{CLOCK}\b(?!\s*(?:am|pm)\b)", text.casefold())
    return times[0] if len(times) == 1 else None


def campus_place(text: str) -> str | None:
    places = re.findall(
        r"(?:^|[,;\n])\s*([a-z]\d{3})\s*(?=$|[,;\n.!?])", text, re.IGNORECASE,
    )
    places.extend(re.findall(
        r"\b(?:[a-z] block|блок[еа]? [a-z]|(?:room|in|at|в|аудитории) [a-z]\d{3})\b",
        text, re.IGNORECASE,
    ))
    return places[0] if len(places) == 1 else None


def is_grounded(value: str | None, text: str) -> bool:
    """The model's phrase shares a word stem or number with the student's text (сумка ~ сумку)."""
    text = text.casefold()
    return bool(value) and any(
        token[:max(3, len(token) - 2)] in text for token in re.findall(r"\w{3,}|\d+", value.casefold())
    )


def keep_words_from_text(value: str | None, text: str) -> str | None:
    spoken = re.findall(r"\w+", text.casefold())

    def written(token: str) -> bool:
        if token.isdigit():
            return token in spoken
        return any(word.startswith(token[:max(3, len(token) - 2)]) for word in spoken)

    return " ".join(
        word for word in (value or "").split()
        if all(written(token) for token in re.findall(r"\w+", word.casefold()))
    ) or None


def place_is_grounded(place: str | None, text: str, community: Community) -> bool:
    if not place:
        return True
    if place in community.places:  # canonical: one of its names must be in the text
        words = f" {re.sub(r'[^\w]+', ' ', text.casefold())} "
        return any(re.search(_alias(name), words) for name in _names(place, community))
    return is_grounded(place, text)


# A clock time or part of the day; "кеше" (yesterday) must not match "кешке" (in the evening).
_TIME_CUE = (
    r"\d{1,2}[:.]\d{2}|\d{1,2}\s*(?:am|pm)|час\w*|сағат\w*|утр\w*|дн[её]м|вечер\w*|ноч\w*|полдень|обед\w*"
    r"|таңертең\w*|таңғы|түсте|түстен|кешке|түнде|morning|afternoon|evening|night|noon|o'clock"
)


def mentions_time(text: str) -> bool:
    return re.search(rf"(?<!\w)(?:{_TIME_CUE})(?!\w)", text.casefold()) is not None


def mentions_unknown(text: str) -> bool:
    text = text.casefold().replace("’", "'")
    return any(_has(re.escape(phrase), text) for phrase in UNKNOWN_DATE)


def answer_is_unknown(text: str) -> bool:
    return text.casefold().replace("’", "'").strip(" .!?,…") in UNKNOWN_DATE


def set_dates(fields: DraftFields, phrase: str | None, today: date) -> None:
    phrase = (phrase or "").casefold().strip(" .!?,…")
    if _has(LAST_WEEK, phrase):
        monday = today - timedelta(days=today.weekday())
        fields.date_from, fields.date_to = monday - timedelta(days=7), monday - timedelta(days=1)
        fields.date_status = "range"
        return
    for pattern, days in DATE_PHRASES:
        if _has(pattern, phrase):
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
    elif _has(TODAY_TIME, phrase) and not _has(EXPLICIT_DATE, phrase) and not mentions_unknown(phrase):
        fields.date_from = fields.date_to = today
        fields.date_status = "exact"
    else:
        fields.date_status = None


_DAY = (
    r"the day before yesterday|yesterday|today|last week|позавчера|вчера|сегодня|на прошлой неделе"
    r"|алдыңгүні|алдыңғы күні|кеше|бүгін|өткен аптада"
)
_PART = CLOCK + r"|утром|дн[её]м|вечером|таңертең|түсте|кешке|morning|afternoon|evening"
_TIME = rf"(?:(?:at|this|in the|в|сағат) )?(?:{_PART})"
_DATE_ANSWER = re.compile(rf"(?:{_DAY})(?:,? {_TIME})?|{_TIME}(?:,? (?:{_DAY}))?")


def try_local_answer(
    topic: str, text: str, fields: DraftFields, today: date, community: Community,
) -> DraftFields | None:
    phrase = " ".join(text.casefold().split()).strip(" .!?,…")
    answer = fields.model_copy()
    if topic == "where":
        places = [place for place in community.places if phrase in _names(place, community)]
        if len(places) == 1:
            answer.place_text = places[0]
            return answer
        return answer if answer_is_unknown(phrase) else None
    if topic != "date" or not (answer_is_unknown(phrase) or _DATE_ANSWER.fullmatch(phrase)):
        return None
    set_dates(answer, phrase, today)
    part = re.search(rf"(?<!\w)(?:{_PART})(?!\w)", phrase)
    if part:
        answer.time_text = part[0]
    return answer if answer.date_status else None
