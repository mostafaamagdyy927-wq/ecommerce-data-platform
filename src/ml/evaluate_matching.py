"""Measure how accurate the cross-store product matching is.

Two steps, run from the repo root with PYTHONPATH=src:

1. Make a sample of pairs for you to label by hand:
       python -m ml.evaluate_matching sample

   Writes data/eval/matching_sample.csv. Open it in Excel or VS Code and fill
   the last column "label" with 1 (same product) or 0 (different product).

2. Compute the accuracy from your labels:
       python -m ml.evaluate_matching score

   Prints precision overall and per similarity band. Precision = of the pairs
   we called a match, how many really are the same product.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

from sqlalchemy import text

from extract.api_client import get_engine

ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = ROOT / "data" / "eval"
SAMPLE_FILE = EVAL_DIR / "matching_sample.csv"
SAMPLE_SIZE = 100

PAIR_SQL = text(
    """
    SELECT p.product_key_a, p.product_key_b, p.match_key, p.similarity,
           p.variant_ok,
           a.title AS title_a, b.title AS title_b
    FROM dwh.product_match_pair p
    JOIN dwh.dim_product a ON a.product_key = p.product_key_a
    JOIN dwh.dim_product b ON b.product_key = p.product_key_b
    WHERE NOT p.is_accessory
    ORDER BY random()
    LIMIT :size
    """
)

FIELDS = [
    "product_key_a", "product_key_b", "match_key", "similarity",
    "variant_ok", "title_a", "title_b", "label",
]


def make_sample():
    engine = get_engine()
    try:
        with engine.connect() as connection:
            rows = connection.execute(PAIR_SQL, {"size": SAMPLE_SIZE}).mappings().all()
    finally:
        engine.dispose()

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    with SAMPLE_FILE.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({**{k: row[k] for k in FIELDS if k != "label"}, "label": ""})
    print(f"Wrote {len(rows)} pairs to {SAMPLE_FILE}")
    print("Fill the 'label' column: 1 = same product, 0 = different product.")


def band(similarity: float) -> str:
    if similarity < 0.3:
        return "0.15-0.30"
    if similarity < 0.5:
        return "0.30-0.50"
    return "0.50+"


def score_sample():
    with SAMPLE_FILE.open("r", encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))

    labelled = [row for row in rows if (row.get("label") or "").strip() in ("0", "1")]
    if not labelled:
        raise SystemExit("No labels found. Fill the 'label' column first.")

    def is_ok(row):
        return (row["variant_ok"] or "").strip().upper() == "TRUE"

    compared = [row for row in labelled if is_ok(row)]
    blocked = [row for row in labelled if not is_ok(row)]

    print(f"Labelled pairs: {len(labelled)} of {len(rows)}")

    # Pairs with variant_ok = TRUE are the ones the dashboard compares prices on.
    if compared:
        good = sum(1 for row in compared if row["label"].strip() == "1")
        print(f"\nCompared pairs (variant_ok = TRUE): {len(compared)}")
        print(f"  Precision: {good / len(compared):.1%} ({good} correct)")

    # Pairs with variant_ok = FALSE are blocked by the variant guard.
    if blocked:
        right = sum(1 for row in blocked if row["label"].strip() == "0")
        print(f"\nBlocked pairs (variant_ok = FALSE): {len(blocked)}")
        print(f"  Guard was right: {right / len(blocked):.1%} ({right} truly different)")

    print("\nCheck these by hand (label disagrees with variant_ok):")
    found = False
    for row in labelled:
        label = row["label"].strip()
        if (is_ok(row) and label == "0") or (not is_ok(row) and label == "1"):
            found = True
            print(f"  [{row['similarity']}] ok={row['variant_ok']} label={label}")
            print(f"     {row['title_a']}")
            print(f"     {row['title_b']}")
    if not found:
        print("  none")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("sample", "score"):
        raise SystemExit("Usage: python -m ml.evaluate_matching sample|score")
    make_sample() if sys.argv[1] == "sample" else score_sample()


if __name__ == "__main__":
    main()
