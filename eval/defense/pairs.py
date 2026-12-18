"""Export the frozen defense tasks as JSONL for lostfound eval."""

import json
from pathlib import Path

from lostfound.config import load_community
from lostfound.intake.fields import language_for

ROOT = Path(__file__).resolve().parent


def main():
    community = load_community(ROOT.parents[1] / "community.example.yaml")
    cases = json.loads((ROOT / "cases.json").read_text(encoding="utf-8"))
    corpus = json.loads((ROOT / "corpus.json").read_text(encoding="utf-8"))

    def ticket(row, title, description, category):
        return {
            "id": row["id"],
            "item": title,
            "item_category": category,
            "original_text": description,
            "normalized_description": description,
            "original_lang": language_for(None, community, title),
            "place_text": row["place"],
            "date_from": row["date"],
            "date_to": row["date"],
        }

    inventory = {
        r["id"]: ticket(r, r["title"], f"{r['title']}. {r['description']}", r["category"])
        for r in corpus
        if r["kind"] == "found" and r["status"] == "open"
    }
    for case in cases:
        gold = set(case["gold"])
        if not gold <= inventory.keys():
            raise ValueError(f"Unavailable reference in {case['id']}")
        lost = ticket(case, case["query"], case["query"], "other")
        for rid, found in inventory.items():
            print(
                json.dumps(
                    {
                        "item_id": rid,
                        "lost": lost,
                        "found": found,
                        "label": rid in gold,
                    },
                    ensure_ascii=False,
                )
            )


if __name__ == "__main__":
    main()
