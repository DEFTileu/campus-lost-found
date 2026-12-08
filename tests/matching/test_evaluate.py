import json
from pathlib import Path

from lostfound.matching.evaluate import run_eval


async def test_eval_sample_with_fake_judge(llm, monkeypatch, community):
    async def judge(system, user, images, schema):
        pair = json.loads(user)
        same_item = pair["lost"]["normalized_description"] == pair["found"]["normalized_description"]
        return {"verdict": "match" if same_item else "no_match", "reason": "Compared marks"}

    async def embed(texts):
        descriptions = list(dict.fromkeys(texts))
        return [[float(text == other) for other in descriptions] for text in texts]

    monkeypatch.setattr(llm, "vision_json", judge)
    monkeypatch.setattr(llm, "embed", embed)
    sample = Path(__file__).resolve().parents[2] / "eval" / "sample.jsonl"
    report = await run_eval(sample, llm, community)
    assert report["precision_numerator"] == report["precision_denominator"] == 10
    assert report["recall"] == report["recall_at_k"] == 1.0
    assert report["passes_70"] is True
    assert {"ru/kk", "kk/en", "en/ru"} <= report["by_language_pair"].keys()


async def test_eval_counts_quota_and_passes_photos(llm, tmp_path, community):
    (tmp_path / "found.jpg").write_bytes(b"image")
    path = tmp_path / "small.jsonl"
    lost = {"item": "wallet", "item_category": "wallet", "original_lang": "kk"}
    found = {"item": "wallet", "item_category": "wallet", "photo_keys": ["found.jpg"]}
    entries = [
        {"lost": lost, "found": {**found, "id": f"found-{i}"}, "label": True, "item_id": "one"}
        for i in range(2)
    ]
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    community.limits.alerts_per_ticket_per_day = 1
    report = await run_eval(path, llm, community)
    assert report["precision_numerator"] == report["precision_denominator"] == 1
    assert report["recall"] == 0.5
    assert report["recall_at_k"] == 1.0
    assert report["by_photo_presence"]["found_only"]["precision_numerator"] == 1
    assert [images for _, images in llm.calls] == [[b"image"], [b"image"]]


async def test_eval_precision_counts_false_positive_and_missed_top_k(llm, tmp_path, community):
    path = tmp_path / "ranked.jsonl"
    lost = {"item": "hat", "item_category": "clothing"}
    found = {**lost, "normalized_description": "actual hat"}
    decoy = {**lost, "normalized_description": "decoy hat"}
    entries = [
        {"lost": lost, "found": found, "label": True, "item_id": "one"},
        {"lost": lost, "found": decoy, "label": False, "item_id": "one"},
    ]
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")

    async def embed(texts):
        return [[0.0, 1.0] if text == "actual hat\n" else [1.0, 0.0] for text in texts]

    llm.embed = embed
    community.limits.search_top_k = 1
    report = await run_eval(path, llm, community)
    assert report["precision_numerator"] == 0
    assert report["precision_denominator"] == 1
    assert report["recall"] == report["recall_at_k"] == 0.0
    assert report["passes_70"] is False

    community.limits.search_top_k = 2
    report = await run_eval(path, llm, community)
    assert report["precision_numerator"] == 1
    assert report["precision_denominator"] == 2
    assert report["recall"] == report["recall_at_k"] == 1.0
    assert report["passes_70"] is False


async def test_eval_includes_unlabeled_notifications_in_precision_denominator(llm, tmp_path, community):
    path = tmp_path / "incomplete.jsonl"
    item = {"item": "hat", "item_category": "clothing"}
    entries = [
        {"lost": {**item, "id": f"lost-{i}"}, "found": {**item, "id": f"found-{i}"},
         "label": True, "item_id": f"object-{i}"}
        for i in range(2)
    ]
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")

    report = await run_eval(path, llm, community)

    assert report["unlabeled_notifications"] == 2
    assert report["precision_numerator"] == 2
    assert report["precision_denominator"] == 4
    assert report["precision"] == 0.5
    assert report["by_language_pair"]["en/en"]["precision"] == 0.5
    assert report["passes_70"] is False
