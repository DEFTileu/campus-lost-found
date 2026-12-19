import json
import os
from itertools import batched
from pathlib import Path
from types import SimpleNamespace

import pytest
from pgvector import Vector

from lostfound.config import Settings
from lostfound.llm import make_llm
from lostfound.matching.evaluate import _ticket
from lostfound.matching.reindex import embedding_text, write_vector
from lostfound.matching.worker import _search
from tests.matching.test_worker import ticket


@pytest.mark.skipif(not os.getenv("EVAL_OLLAMA_URL"), reason="needs local qwen3-embedding:4b")
@pytest.mark.parametrize("dataset", ["dev", "cases"])
async def test_similarity_floor_keeps_retrieved_gold(pool, community, dataset):
    root = Path(__file__).resolve().parents[2] / "eval" / "defense"
    cases = json.loads((root / f"{dataset}.json").read_text())
    corpus = json.loads((root / "corpus.json").read_text())
    llm = make_llm(Settings(
        _env_file=None, llm_base_url=os.environ["EVAL_OLLAMA_URL"], llm_provider="ollama",
        embed_model="qwen3-embedding:4b",
    ))
    inventory = [
        _ticket({"id": r["id"], "item": r["id"], "item_category": r["category"],
                 "normalized_description": f'{r["title"]}. {r["description"]}'}, "found")
        for r in corpus if r["kind"] == "found" and r["status"] == "open"
    ]
    queries = [_ticket({"id": r["id"], "item": r["query"], "item_category": "other"}, "lost") for r in cases]
    vectors = {}
    for batch in batched(inventory + queries, 16):
        embeddings = await llm.embed([embedding_text(t) for t in batch])
        vectors.update((t.id, v) for t, v in zip(batch, embeddings, strict=True))

    async with pool.connection() as conn:
        for t in inventory:
            await ticket(conn, "found", 2, id=t.id, item=t.item, normalized_description=t.normalized_description)
            await write_vector(conn, t, llm.embed_model, vectors[t.id])
        runtime = SimpleNamespace(context=SimpleNamespace(conn=conn, community=community, llm=llm))
        before = after = hits = 0
        for case, query in zip(cases, queries, strict=True):
            state = {"ticket": query, "vector": Vector(vectors[query.id]).to_text()}
            sets = []
            for floor in (-1, 0.45):
                community.limits.min_similarity = floor
                result = await _search(state, runtime)
                sets.append({t.item for t in result["candidates"]})
            baseline, filtered = sets
            gold = set(case["gold"])
            assert baseline & gold == filtered & gold, case["id"]
            before += len(baseline)
            after += len(filtered)
            hits += len(filtered & gold)
        assert 0 < after < before
        print(dataset, before, after, hits)
