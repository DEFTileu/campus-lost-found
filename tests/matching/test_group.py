import json

import pytest

from lostfound.llm import ModelError, _parse
from lostfound.matching.evaluate import _ticket
from lostfound.matching.judge import VisionJudge


@pytest.mark.parametrize("kind", ["lost", "found"])
async def test_group_shares_photo_and_verdict_only_for_identical_evidence(llm, kind):
    llm.anthropic = True
    anchor = _ticket({"item": "hat", "item_category": "clothing"}, kind)
    other = "lost" if kind == "found" else "found"
    tickets = [_ticket({"id": i, "item": "hat", "item_category": "clothing"}, other) for i in range(5)]
    inputs = list(zip(tickets, [b"red", b"blue", b"red", None, None], strict=True))

    async def respond(system, user, images, schema):
        llm.calls.append((json.loads(user), images))
        return _parse(json.dumps({
            "c3": {"verdict": "no_match", "reason": "unknown"},
            "c2": {"verdict": "no_match", "reason": "blue"},
            "c1": {"verdict": "match", "reason": "red"},
        }), schema)

    llm.vision_json = respond
    results = await VisionJudge(llm).judge_group(anchor, b"main", inputs)
    assert [v.reason for v in results] == ["red", "blue", "red", "unknown", "unknown"]
    [(payload, images)] = llm.calls
    assert images == [b"main", b"red", b"blue"]
    assert payload["anchor"]["kind"] == kind
    assert payload["anchor"]["image"] == 1
    assert [row["image"] for row in payload["candidates"].values()] == [2, 3, None]


async def test_incomplete_group_never_guesses_a_verdict(llm):
    llm.anthropic = True
    lost = _ticket({"item": "hat", "item_category": "clothing"}, "lost")
    found = _ticket({"item": "hat", "item_category": "clothing"}, "found")

    async def respond(system, user, images, schema):
        return _parse('{"c1":{"verdict":"match","reason":"red"}}', schema)

    llm.vision_json = respond
    with pytest.raises(ModelError):
        await VisionJudge(llm).judge_group(lost, None, [(found, b"red"), (found, b"blue")])
