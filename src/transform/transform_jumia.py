"""Transform raw Jumia products into the dwh layer.

Jumia publishes the current price and a discount percentage but **not** the old
price, so `price_after_discount` equals `price` and the claimed discount stays
unverifiable: it is stored as claimed, and `src/ml/price_intelligence.py` marks
it `discount_unverifiable` instead of pretending to check it.

The scraped `product_brand` column is sometimes a word from the title ("Case",
"Silicone"), so a brand is only accepted when it is a real brand name; otherwise
it is read from the title, and "Unknown" is kept as the last resort.

Idempotent: re-running a batch updates the same rows.
"""

from __future__ import annotations

import json
import logging
import os
import re

from sqlalchemy import text

from extract.api_client import get_engine
from transform.matching import build_match_key
from transform.transform_products import (
    INSERT_FACT,
    UPSERT_DIM,
    RejectedRecord,
    _clean_text,
    _to_decimal,
)

SOURCE_NAME = "jumia"
CURRENCY = "EGP"
log = logging.getLogger("transform_jumia")

UPSERT_MATCH = text(
    """
    INSERT INTO dwh.product_match
        (product_key, match_key, brand_key, model_key, variant, is_accessory)
    VALUES
        (:product_key, :match_key, :brand_key, :model_key, :variant, :is_accessory)
    ON CONFLICT (product_key) DO UPDATE SET
        match_key    = EXCLUDED.match_key,
        brand_key    = EXCLUDED.brand_key,
        model_key    = EXCLUDED.model_key,
        variant      = EXCLUDED.variant,
        is_accessory = EXCLUDED.is_accessory,
        updated_at   = now()
    """
)


def parse_price(value):
    """'2,399.00' / '130.00' -> Decimal. Jumia writes thousands separators."""
    raw = _clean_text(value)
    if raw is None:
        raise RejectedRecord("missing price")
    number = re.sub(r"[^0-9.\-]", "", raw.replace(",", ""))
    price = _to_decimal(number, "price", required=True)
    if price <= 0:
        raise RejectedRecord(f"price must be positive: {price}")
    return price


def parse_discount(value):
    """'43%' -> 43, '0' -> 0, empty -> None."""
    raw = _clean_text(value)
    if raw is None:
        return None
    number = re.sub(r"[^0-9.\-]", "", raw)
    discount = _to_decimal(number, "discount")
    if discount is not None and not (0 <= discount <= 100):
        raise RejectedRecord(f"discount out of range: {discount}")
    return discount


def parse_rating(value):
    """'4.0' -> 4.0; empty or out of range -> None."""
    raw = _clean_text(value)
    if raw is None:
        return None
    rating = _to_decimal(raw, "rating")
    if rating is None or not (0 <= rating <= 5):
        return None
    return rating


def parse_reviews(value):
    """'26.0' -> 26; empty -> None."""
    raw = _clean_text(value)
    if raw is None:
        return None
    number = _to_decimal(raw, "reviews")
    if number is None or number < 0:
        return None
    return int(number)


def clean_product(payload):
    """Validate one raw Jumia row. Returns (dim, fact, match)."""
    if not isinstance(payload, dict):
        raise RejectedRecord("payload is not a JSON object")

    url = _clean_text(payload.get("product_url"))
    if url is None:
        raise RejectedRecord("missing product_url")

    title = _clean_text(payload.get("product_description"))
    if title is None:
        raise RejectedRecord("missing product_description")

    price = parse_price(payload.get("product_price"))
    claimed = parse_discount(payload.get("product_discount"))
    category = _clean_text(payload.get("category")) or "Unknown"
    match = build_match_key(title, payload.get("product_brand"))

    tags = []
    reviews = parse_reviews(payload.get("product_number_reviews"))
    if reviews is not None:
        tags.append(f"reviews:{reviews}")
    for field, label in (("product_storage", "storage"), ("product_ram", "ram")):
        value = _clean_text(payload.get(field))
        if value:
            tags.append(f"{label}:{value}")

    dim = {
        "source_product_id": url,
        "sku": None,
        "title": title,
        "category": category,
        "category_label": category,
        "brand": match.brand.title() if match.brand else "Unknown",
        "description": None,
        "weight": None,
        "width": None,
        "height": None,
        "depth": None,
        "tags": tags,
        "thumbnail_url": None,
        "created_at_source": None,
        "updated_at_source": None,
    }
    fact = {
        # Jumia shows no old price: the selling price is the only real price,
        # and the claimed discount cannot be checked against anything.
        "price": price,
        "currency": CURRENCY,
        "discount_percentage": claimed,
        "price_after_discount": price,
        "rating": parse_rating(payload.get("product_rate")),
        "stock": None,
        "availability_status": "listed",
    }
    return dim, fact, match


def latest_batch_id(conn):
    return conn.execute(
        text(
            """
            SELECT batch_id FROM raw.scraped_products
            WHERE source_name = :s
            GROUP BY batch_id
            ORDER BY max(ingested_at) DESC
            LIMIT 1
            """
        ),
        {"s": SOURCE_NAME},
    ).scalar()


def transform_batch(conn, batch_id):
    source_key = conn.execute(
        text("SELECT source_key FROM dwh.dim_source WHERE source_name = :s"),
        {"s": SOURCE_NAME},
    ).scalar()
    if source_key is None:
        raise RuntimeError(
            f"{SOURCE_NAME} is missing from dwh.dim_source; apply sql/08_clean_sources.sql"
        )

    rows = conn.execute(
        text(
            """
            SELECT DISTINCT ON (payload->>'product_url') id, payload, ingested_at
            FROM raw.scraped_products
            WHERE source_name = :s AND batch_id = :b
            ORDER BY payload->>'product_url', id
            """
        ),
        {"s": SOURCE_NAME, "b": batch_id},
    ).mappings().all()
    if not rows:
        raise RuntimeError(f"no raw rows found for batch {batch_id}")

    conn.execute(
        text("DELETE FROM dwh.rejected_records WHERE source_name = :s AND batch_id = :b"),
        {"s": SOURCE_NAME, "b": batch_id},
    )

    loaded = rejected = matched = 0
    for row in rows:
        try:
            dim, fact, match = clean_product(row["payload"])
        except RejectedRecord as exc:
            rejected += 1
            conn.execute(
                text(
                    """
                    INSERT INTO dwh.rejected_records
                        (source_name, batch_id, raw_id, reason, payload)
                    VALUES (:s, :b, :raw_id, :reason, CAST(:payload AS JSONB))
                    """
                ),
                {
                    "s": SOURCE_NAME,
                    "b": batch_id,
                    "raw_id": row["id"],
                    "reason": str(exc),
                    "payload": json.dumps(row["payload"]),
                },
            )
            continue

        product_key = conn.execute(
            UPSERT_DIM, {**dim, "source_key": source_key}
        ).scalar_one()
        captured_at = row["ingested_at"]
        conn.execute(
            INSERT_FACT,
            {
                **fact,
                "product_key": product_key,
                "batch_id": batch_id,
                "captured_at": captured_at,
                "captured_date": captured_at.date(),
            },
        )
        if match.matched:
            conn.execute(
                UPSERT_MATCH,
                {
                    "product_key": product_key,
                    "match_key": match.match_key,
                    "brand_key": match.brand,
                    "model_key": match.model,
                    "variant": match.variant,
                    "is_accessory": match.is_accessory,
                },
            )
            matched += 1
        else:
            conn.execute(
                text("DELETE FROM dwh.product_match WHERE product_key = :k"),
                {"k": product_key},
            )
        loaded += 1

    return {
        "batch_id": batch_id,
        "loaded": loaded,
        "rejected": rejected,
        "matched": matched,
    }


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    engine = get_engine()
    try:
        with engine.begin() as conn:
            batch_id = os.getenv("JUMIA_BATCH_ID") or latest_batch_id(conn)
            if batch_id is None:
                raise RuntimeError("no jumia batches found; run load.jumia_loader first")
            log.info("Transforming jumia batch %s", batch_id)
            result = transform_batch(conn, batch_id)
        log.info(
            "Batch %s done: %s loaded, %s rejected, %s with a match key",
            result["batch_id"], result["loaded"], result["rejected"], result["matched"],
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
