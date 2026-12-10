"""Remove contacts and self-identifying phrases from text shown to other people."""

import re

_CONTACTS = re.compile(
    r"\b(?:https?://|www\.|t\.me/|wa\.me/|tg://)\S+"
    r"|[\w.+-]+@[\w.-]+\.[\w-]+|@[\w]+"
    r"|(?<!\w)\+?\d(?:[ ().-]*\d){6,}(?!\w)",
    re.IGNORECASE,
)
# "phone"/"телефон" alone is the most common lost item, so it counts only as a label ("телефон: ...").
_IDENTIFYING_TEXT = re.compile(
    r"(?:\b(?:contact(?: me)?|call me|whatsapp|my name is|name"
    r"|связь|контакты?|звоните|номер телефона|меня зовут|имя|фио"
    r"|байланыс|телефон нөмірі|менің атым|аты-жөні)\b|\b(?:phone|телефон)\s*[:=])\s*[:=]?[^.!?\n]*",
    re.IGNORECASE,
)


def redact(text: str | None) -> str:
    return _IDENTIFYING_TEXT.sub("", _CONTACTS.sub("", text or "")).strip()
