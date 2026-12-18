import json
import re

import pytest
from pydantic import ValidationError

from lostfound.config import Community
from lostfound.locales import FOLDER, locales, texts

_PLACEHOLDER = re.compile(r"\{\w+\}|\$\{\w+\}")


@pytest.mark.parametrize("lang", sorted(path.stem for path in FOLDER.glob("*.json")))
def test_each_language_file_matches_english(lang):
    own, english = json.loads((FOLDER / f"{lang}.json").read_text()), json.loads((FOLDER / "en.json").read_text())
    for part, texts_ in english.items():
        assert set(own[part]) == set(texts_), part
        for key, text in texts_.items():
            if isinstance(text, str):
                assert set(_PLACEHOLDER.findall(own[part][key])) == set(_PLACEHOLDER.findall(text)), key
    assert len(own["bot"]["months"]) == 12


def test_a_missing_text_falls_back_to_english(tmp_path, monkeypatch):
    (tmp_path / "en.json").write_text('{"bot": {"hi": "Hello", "bye": "Bye"}}')
    (tmp_path / "xx.json").write_text('{"bot": {"hi": "Salut"}}')
    monkeypatch.setattr("lostfound.locales.FOLDER", tmp_path)
    locales.cache_clear()
    try:
        assert texts("xx", "bot") == {"hi": "Salut", "bye": "Bye"}
        assert texts("zz", "bot")["hi"] == "Hello"
    finally:
        locales.cache_clear()


def test_community_needs_a_file_for_each_language():
    assert Community(languages=["kk", "en"]).default_language == "kk"
    with pytest.raises(ValidationError, match="copy locales/en.json"):
        Community(languages=["en", "xx"])
