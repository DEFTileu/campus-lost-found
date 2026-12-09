import io
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from PIL import Image

from lostfound.domain import Attributes, Ticket
from lostfound.matching import judge


def candidate(kind):
    now = datetime.now(UTC)
    return Ticket(
        id=uuid4(), version=1, owner_tg_id=1, source="bot", kind=kind, status="open",
        item="hat", item_category="clothing", attributes=Attributes(), place_text=None,
        date_from=None, date_to=None, date_status="unknown", original_text=kind, original_lang="en",
        user_corrections={"mark": "tag"}, photo_keys=[], photo_description="blue hat",
        normalized_description="navy hat with tag", norm_status="ok", photo_status="ok",
        publish_to_channel=False, channel_message_id=None, created_at=now, updated_at=now,
        last_confirmed_at=now, closed_at=None, close_reason=None,
    )


def photo(color):
    buffer = io.BytesIO()
    Image.new("RGB", (64, 32), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize("single_image", [False, True])
async def test_judge_passes_two_photos_or_one_labeled_collage(llm, monkeypatch, single_image):
    monkeypatch.setattr(judge, "SINGLE_IMAGE_ONLY", single_image)
    lost, found = photo("red"), photo("blue")
    result = await judge.VisionJudge(llm).judge(candidate("lost"), candidate("found"), lost, found)
    assert result.verdict == "match"
    [(pair, images)] = llm.calls
    assert pair["lost"]["photo_description"] == "blue hat"
    assert pair["found"]["normalized_description"] == "navy hat with tag"
    if not single_image:
        assert images == [lost, found]
    else:
        [combined] = images
        with Image.open(io.BytesIO(combined)) as collage:
            middle = collage.width // 2
            assert collage.getpixel((middle // 2, collage.height // 2))[0] > 200
            assert collage.getpixel((middle + middle // 2, collage.height // 2))[2] > 200
            for left, right in ((0, middle), (middle, collage.width)):
                band = collage.crop((left, 0, right, 24)).convert("L")
                assert band.getextrema()[0] < 64


async def test_judge_rejects_response_outside_verdict_schema(llm, monkeypatch):
    async def bad_response(*args):
        return {"verdict": "match", "reason": "plausible", "confidence": 99}

    monkeypatch.setattr(llm, "vision_json", bad_response)
    with pytest.raises(ValueError):
        await judge.VisionJudge(llm).judge(candidate("lost"), candidate("found"), None, None)


def test_brand_family_maps_sub_brands_and_other_languages(community):
    from lostfound.matching.judge import _brand_family

    lost = candidate("lost").model_copy(update={"original_text": "Қара Xiaomi телефонымды жоғалттым"})
    found = candidate("found").model_copy(update={"original_text": "Нашла чёрный телефон Redmi",
                                                  "normalized_description": "Black Redmi phone"})
    other = candidate("found").model_copy(update={"original_text": "Нашла самсунг",
                                                  "normalized_description": "Samsung phone"})
    synonyms = community.brand_synonyms
    assert _brand_family(lost, synonyms) == _brand_family(found, synonyms) == "xiaomi"
    assert _brand_family(other, synonyms) == "samsung"


def test_colour_groups_merge_near_dark_shades():
    from lostfound.domain import Attributes
    from lostfound.matching.judge import _colour_groups

    navy = candidate("lost").model_copy(update={"attributes": Attributes(colors=["Navy"]),
                                                "normalized_description": "Navy knitted hat"})
    black = candidate("found").model_copy(update={"attributes": Attributes(colors=["black", "white"]),
                                                  "normalized_description": "Black hat, white tag"})
    assert _colour_groups(navy) == ["dark"]
    assert _colour_groups(black) == ["dark", "white"]
