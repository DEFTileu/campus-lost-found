"""Optional location QA over sanitized notices, independent of live tickets."""

import json
import math
from pathlib import Path

import httpx

EMBED = "qwen3-embedding:4b"
GEN = "qwen3:4b-instruct"
PREFIX = "Instruct: Retrieve a campus lost-and-found notice answering the question.\nQuery: "
PROMPT = (
    "Answer with only the location exactly as listed in the campus notice. "
    "Use its original spelling. If you cannot determine the answer, say Unknown."
)


def passage(doc):
    return " | ".join(filter(None, (doc["date"], doc["kind"], doc["description"], doc["place"])))


def prompt(question, contexts):
    notices = "\nUse these notices:\n" + "\n".join(contexts) if contexts else ""
    return PROMPT + notices + "\nQuestion: " + question


def unit(vector):
    size = math.hypot(*vector)
    if not size or not math.isfinite(size):
        raise ValueError("Invalid embedding")
    return [x / size for x in vector]


async def embed(client, texts):
    response = await client.post("api/embed", json={"model": EMBED, "input": texts})
    response.raise_for_status()
    vectors = response.json()["embeddings"]
    if len(vectors) != len(texts):
        raise ValueError("Incomplete batch")
    return [unit(v) for v in vectors]


async def build_index(client, documents: Path, output: Path):
    docs = json.loads(documents.read_text(encoding="utf-8"))
    vectors = []
    for i in range(0, len(docs), 8):
        vectors.extend(await embed(client, [passage(d) for d in docs[i : i + 8]]))
    output.write_text(
        json.dumps({"model": EMBED, "docs": docs, "vectors": vectors}), encoding="utf-8"
    )


async def ask(client: httpx.AsyncClient, index: dict, question: str):
    if index["model"] != EMBED:
        raise ValueError("Index model mismatch")
    if not index["docs"]:
        return None
    [query] = await embed(client, [PREFIX + question])
    scores = [
        (sum(x * y for x, y in zip(query, v, strict=True)), doc)
        for doc, v in zip(index["docs"], index["vectors"], strict=True)
    ]
    top = [doc for _, doc in sorted(scores, key=lambda pair: -pair[0])[:3]]
    response = await client.post(
        "api/generate",
        json={
            "model": GEN,
            "stream": False,
            "prompt": prompt(question, [passage(d) for d in top]),
            "options": {"temperature": 0, "seed": 42, "num_predict": 24},
        },
    )
    response.raise_for_status()
    answer = response.json()["response"].strip().casefold()
    return next((d for d in top if d["place"] and d["place"].casefold() == answer), None)


if __name__ == "__main__":
    import argparse
    import asyncio

    async def main():
        parser = argparse.ArgumentParser()
        parser.add_argument("documents", type=Path)
        parser.add_argument("index", type=Path)
        parser.add_argument("--url", default="http://127.0.0.1:11434")
        args = parser.parse_args()
        async with httpx.AsyncClient(base_url=args.url, timeout=180) as client:
            await build_index(client, args.documents, args.index)

    asyncio.run(main())
