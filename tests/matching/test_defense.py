import json
import subprocess
import sys
from pathlib import Path
from statistics import mean

import pytest

from lostfound.matching.evaluate import run_eval

ROOT = Path(__file__).resolve().parents[2] / "eval" / "defense"


def read(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def test_archived_scores():
    cases = {c["id"]: c for c in read("cases.json")}
    assert len(cases) == 104
    assert not {c["query"] for c in cases.values()} & {c["query"] for c in read("dev.json")}
    predictions = [
        json.loads(line)
        for line in (ROOT / "history/predictions.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    summary = read("history/summary.json")
    assert [s["solved"] for s in summary["agent"]] == [33, 44, 46]
    for setup in summary["agent"]:
        runs = [p for p in predictions if p["mode"] == setup["mode"]]
        assert len(runs) == len(cases) == setup["total"]
        assert {p["case"] for p in runs} == cases.keys()
        failures = set()
        for p in runs:
            gold = cases[p["case"]]["gold"]
            if set(p["ids"]) != set(gold) or bool(p["question"]) != bool(gold):
                failures.add(p["case"])
        assert len(cases) - len(failures) == setup["solved"]
        assert round(mean(p["steps"] for p in runs), 2) == setup["steps"]
        assert round(mean(p["llm_calls"] for p in runs), 2) == setup["calls"]
        if setup["mode"] == "full":
            assert failures == {e["case"] for e in read("history/errors.json")}


@pytest.fixture
def defense_pairs(tmp_path):
    path = tmp_path / "pairs.jsonl"
    with path.open("wb") as output:
        subprocess.run([sys.executable, ROOT / "pairs.py"], stdout=output, check=True)
    return path


async def test_defense_pairs(defense_pairs, llm, community, monkeypatch):
    expected = {c["id"]: set(c["gold"]) for c in read("cases.json")}
    inventory = {
        r["id"] for r in read("corpus.json") if r["kind"] == "found" and r["status"] == "open"
    }
    pairs = set()
    with defense_pairs.open(encoding="utf-8") as rows:
        for line in rows:
            row = json.loads(line)
            query, found = row["lost"]["id"], row["found"]["id"]
            assert row["label"] == (found in expected[query])
            pairs.add((query, found))
    assert pairs == {(q, f) for q in expected for f in inventory}
    assert len(pairs) == 5408

    async def no_match(system, user, images, schema):
        return {"verdict": "no_match", "reason": "Different items"}

    monkeypatch.setattr(llm, "vision_json", no_match)
    report = await run_eval(defense_pairs, llm, community)
    assert report["recall_denominator"] == 104
    assert report["precision_denominator"] == 0
