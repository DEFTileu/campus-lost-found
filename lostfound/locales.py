"""User-facing texts, one file per language in locales/. A text missing from a file falls back to English."""
import json
from functools import cache
from pathlib import Path

FOLDER = Path(__file__).resolve().parents[1] / "locales"


@cache
def locales() -> dict[str, dict[str, dict]]:
    """{language: {"bot" | "intake" | "webapp": {key: text}}} for every locales/<language>.json."""
    english = json.loads((FOLDER / "en.json").read_text(encoding="utf-8"))
    loaded = {}
    for path in sorted(FOLDER.glob("*.json")):
        own = json.loads(path.read_text(encoding="utf-8"))
        loaded[path.stem] = {part: {**texts, **own.get(part, {})} for part, texts in english.items()}
    return loaded


def texts(lang: str, part: str) -> dict:
    return locales().get(lang, locales()["en"])[part]
