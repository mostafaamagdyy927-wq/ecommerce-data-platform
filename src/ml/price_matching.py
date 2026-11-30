"""Cross-store product matching: brand + model blocking, TF-IDF cosine scoring.

Two stores never share a product id, so the same phone is written two ways:

    B.TECH  Samsung Galaxy A17 , 256 GB , 8 GB , 4G LTE , Dual-SIM - Light Blue
    Jumia   Samsung Galaxy A17 - 6.7" 256GB/8GB Dual SIM 4G Mobile Phone - Black

The matcher runs in two steps:

1. **Blocking** (`transform.matching`): brand + model code gives a candidate
   block, e.g. `samsung|a17`. Blocking keeps the comparison cheap and stops
   unrelated products from ever being scored against each other.
2. **Scoring** (this module): TF-IDF over the product titles, then cosine
   similarity between the two listings of a block. A pair is stored with its
   similarity, so the dashboard can show how sure the match is.

Guards that override the score, because a wrong match claims a saving that does
not exist:

* accessories ("case for ...") never match the product they are made for;
* two variants (256 GB vs 128 GB) are different products: stored, but flagged
  `variant_ok = false` and never compared.

The output is one row per candidate pair in `dwh.product_match_pair`, which
`dwh.v_price_comparison` reads.

Usage (from the repo root, with PYTHONPATH=src):
    python -m ml.price_matching
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from sqlalchemy import text

from extract.api_client import get_engine
from transform.matching import variants_compatible

log = logging.getLogger("price_matching")

CROSS_STORE_SOURCES = ("btech", "jumia")
DEFAULT_THRESHOLD = 0.15


@dataclass(frozen=True)
class Rules:
    similarity_threshold: float = DEFAULT_THRESHOLD


RULES = Rules()

SOURCE_SQL = text(
    """
    SELECT m.product_key, m.match_key, m.brand_key, m.model_key, m.variant,
           m.is_accessory, l.source_name, l.title, l.effective_price
    FROM dwh.product_match m
    JOIN dwh.v_latest_price l USING (product_key)
    WHERE l.source_name = ANY(:sources)
    ORDER BY m.match_key, l.source_name, l.effective_price
    """
)

DELETE_SQL = text("DELETE FROM dwh.product_match_pair")

INSERT_SQL = text(
    """
    INSERT INTO dwh.product_match_pair
        (product_key_a, product_key_b, match_key, similarity, variant_ok, is_accessory)
    VALUES
        (:product_key_a, :product_key_b, :match_key, :similarity, :variant_ok, :is_accessory)
    ON CONFLICT (product_key_a, product_key_b) DO UPDATE
    SET match_key    = EXCLUDED.match_key,
        similarity   = EXCLUDED.similarity,
        variant_ok   = EXCLUDED.variant_ok,
        is_accessory = EXCLUDED.is_accessory,
        matched_at   = now()
    """
)


def blocks(rows):
    """Group candidate products by match key."""
    grouped = {}
    for row in rows:
        if row["is_accessory"] or not row["match_key"]:
            continue
        grouped.setdefault(row["match_key"], []).append(row)
    return grouped


def cheapest_per_store(rows):
    """One product per (store, variant): the cheapest listing of that variant."""
    best = {}
    for row in rows:
        key = (row["source_name"], tuple(row["variant"] or ()))
        current = best.get(key)
        if current is None or row["effective_price"] < current["effective_price"]:
            best[key] = row
    return list(best.values())


def candidate_pairs(rows):
    """Cross-store pairs inside one block, cheapest variant listings only."""
    pairs = []
    by_key = blocks(rows)
    for match_key, block in by_key.items():
        chosen = cheapest_per_store(block)
        stores = {row["source_name"] for row in chosen}
        if len(stores) < 2:
            continue
        for index, left in enumerate(chosen):
            for right in chosen[index + 1:]:
                if left["source_name"] == right["source_name"]:
                    continue
                a, b = sorted((left, right), key=lambda row: row["product_key"])
                pairs.append((match_key, a, b))
    return pairs


def score_pairs(pairs, threshold: float = RULES.similarity_threshold):
    """TF-IDF cosine similarity for every candidate pair.

    The vectorizer is fitted on the candidate titles only: these are the
    listings that already share a brand and a model code, so the score measures
    how similarly the two stores *describe* the same model.
    """
    if not pairs:
        return []

    titles = []
    for _, left, right in pairs:
        titles.extend([left["title"] or "", right["title"] or ""])
    vectorizer = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1)
    matrix = vectorizer.fit_transform(titles)

    results = []
    for index, (match_key, left, right) in enumerate(pairs):
        similarity = float(cosine_similarity(matrix[2 * index], matrix[2 * index + 1])[0][0])
        results.append(
            {
                "product_key_a": left["product_key"],
                "product_key_b": right["product_key"],
                "match_key": match_key,
                "similarity": round(similarity, 4),
                "variant_ok": variants_compatible(left["variant"], right["variant"]),
                "is_accessory": bool(left["is_accessory"] or right["is_accessory"]),
                "source_a": left["source_name"],
                "source_b": right["source_name"],
                "title_a": left["title"],
                "title_b": right["title"],
                "accepted": similarity >= threshold,
            }
        )
    return results


def build_pairs(rows, threshold: float = RULES.similarity_threshold):
    """Candidate pairs, scored, and filtered by the similarity threshold."""
    scored = score_pairs(candidate_pairs(rows), threshold)
    return [pair for pair in scored if pair["accepted"] and not pair["is_accessory"]]


def refresh(conn, threshold: float = RULES.similarity_threshold) -> dict:
    rows = conn.execute(SOURCE_SQL, {"sources": list(CROSS_STORE_SOURCES)}).mappings().all()
    pairs = build_pairs(rows, threshold)
    conn.execute(DELETE_SQL)
    if pairs:
        conn.execute(
            INSERT_SQL,
            [
                {
                    "product_key_a": pair["product_key_a"],
                    "product_key_b": pair["product_key_b"],
                    "match_key": pair["match_key"],
                    "similarity": pair["similarity"],
                    "variant_ok": pair["variant_ok"],
                    "is_accessory": pair["is_accessory"],
                }
                for pair in pairs
            ],
        )
    return {
        "products": len(rows),
        "blocks": len(blocks(rows)),
        "pairs": len(pairs),
        "comparable": sum(1 for pair in pairs if pair["variant_ok"]),
    }


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    engine = get_engine()
    try:
        with engine.begin() as conn:
            result = refresh(conn)
        log.info(
            "Price matching: %s products, %s blocks, %s pairs, %s comparable",
            result["products"], result["blocks"], result["pairs"], result["comparable"],
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
