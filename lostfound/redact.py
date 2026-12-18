"""Remove contacts and self-identifying phrases from text shown to other people."""

import re

_CONTACTS = re.compile(
    r"\b(?:https?://|www\.|t\.me/|wa\.me/|tg://)\S+"
    r"|[\w.+-]+@[\w.-]+\.[\w-]+|@[\w]+"
    r"|(?<!\w)\+?\d(?:[ ().-]*\d){6,}(?!\w)",
    re.IGNORECASE,
)
# "phone"/"телефон" alone is the most common lost item, so it counts only as a label ("телефон: ...").
_CONTACT_LABEL = (
    r"\b(?:contact(?: me)?|call me|whatsapp|связь|контакты?|звоните|номер телефона|байланыс|телефон нөмірі)\b"
    r"|\b(?:phone|телефон)\s*[:=]"
)
_NAME_CUE = r"\b(?:my name is|name|меня зовут|имя|фио|менің атым|аты-жөні)\b"
# The rest of the text goes to the model too, so a cue never takes the item story with it:
# a contact label runs to the end of its clause, a name is at most three words.
_IDENTIFYING_TEXT = re.compile(
    rf"(?:{_CONTACT_LABEL})\s*[:=]?[^.,;!?\n]*"
    rf"|(?:{_NAME_CUE})\s*[:=]?(?:\s*[^\s.,;!?\n]+){{1,3}}",
    re.IGNORECASE,
)


def redact(text: str | None) -> str:
    return _IDENTIFYING_TEXT.sub("", _CONTACTS.sub("", text or "")).strip()
