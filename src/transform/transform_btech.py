"""Transform raw B.TECH products into the dwh layer.

B.TECH's CSV has one row per *offer*, not per product: the same product is
listed once for every seller offer (`?offering_id=...` in the URL). The product
is identified by the URL without that parameter, so one product keeps one
`dim_product` row and one snapshot per batch, taken from its cheapest offer.

Prices are EGP. `price` keeps the meaning it has everywhere else in the
warehouse (the reference price before the discount) and `price_after_discount`
is what the customer pays now, so
`COALESCE(price_after_discount, price)` is always the real selling price.

Idempotent: re-running a batch updates the same rows.
"""

from __future__ import annotations

import json
import logging
import os
import re
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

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

SOURCE_NAME = "btech"
CURRENCY = "EGP"
log = logging.getLogger("transform_btech")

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

DELETE_MATCH = text("DELETE FROM dwh.product_match WHERE product_key = ANY(:keys)")


def product_url(url: str | None) -> str | None:
    """The product page without the offer parameter, e.g.
    'https://btech.com/en/p/slug?offering_id=abc' -> 'https://btech.com/en/p/slug'."""
    raw = _clean_text(url)
    if raw is None:
        return None
    parsed = urlparse(raw)
    if not parsed.netloc or not parsed.path:
        return None
    return f"{parsed.scheme or 'https'}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


def offer_id(url: str | None) -> str | None:
    if not url:
        return None
    values = parse_qs(urlparse(str(url)).query).get("offering_id")
    return values[0] if values else None


def parse_price(value):
    """'16,499.00' / '16499' / 'EGP 16,499' -> Decimal('16499.00')."""
    raw = _clean_text(value)
    if raw is None:
        raise RejectedRecord("missing price")
    number = re.sub(r"[^0-9.\-]", "", raw)
    price = _to_decimal(number, "price", required=True)
    if price <= 0:
        raise RejectedRecord(f"price must be positive: {price}")
    return price


def parse_discount(value):
    """'8%' -> 8, '0%' -> 0, empty -> None."""
    raw = _clean_text(value)
    if raw is None:
        return None
    number = re.sub(r"[^0-9.\-]", "", raw)
    discount = _to_decimal(number, "discount")
    if discount is not None and not (0 <= discount <= 100):
        raise RejectedRecord(f"discount out of range: {discount}")
    return discount


def split_category(value):
    """'Laptop Pc > Laptop Pc Accessories' -> ('Laptop Pc', 'Laptop Pc > Laptop Pc Accessories')."""
    full = _clean_text(value)
    if full is None:
        return "Unknown", None
    top = _clean_text(full.split(">")[0]) or "Unknown"
    return top, full


def clean_offer(payload):
    """Validate one raw B.TECH row. Returns (dim, fact, match)."""
    if not isinstance(payload, dict):
        raise RejectedRecord("payload is not a JSON object")

    url = _clean_text(payload.get("url"))
    source_product_id = product_url(url)
    if source_product_id is None:
        raise RejectedRecord("missing product url")

    title = _clean_text(payload.get("title"))
    if title is None:
        raise RejectedRecord("missing title")

    current = parse_price(payload.get("current_price"))
    claimed = parse_discount(payload.get("discount"))
    old = None
    if _clean_text(payload.get("old_price")) is not None:
        old = parse_price(payload.get("old_price"))

    # `price` is the reference price the discount is measured against.
    if old is not None and old > current:
        reference = old
    else:
        reference = current
        if claimed:  # a discount without a usable reference price cannot be checked
            claimed = None

    category, category_label = split_category(payload.get("category"))
    match = build_match_key(title)

    dim = {
        "source_product_id": source_product_id,
        "sku": offer_id(url),
        "title": title,
        "category": category,
        "category_label": category_label,
        "brand": match.brand.title() if match.brand else "Unknown",
        "description": None,
        "weight": None,
        "width": None,
        "height": None,
        "depth": None,
        "tags": [],
        "thumbnail_url": None,
        "created_at_source": None,
        "updated_at_source": None,
    }
    fact = {
        "price": reference,
        "currency": CURRENCY,
        "discount_percentage": claimed,
        "price_after_discount": current,
        "rating": None,
        "stock": None,
        "availability_status": "listed",
    }
    return dim, fact, match


def select_best_offer(offers):
    """The offer a shopper would take: the lowest current price.

    Ties are broken by raw id so a re-run picks the same offer every time.
    """
    return min(offers, key=lambda item: (item["fact"]["price_after_discount"], item["raw_id"]))


def group_offers(rows):
    """Group raw rows per product, keeping every rejected record.

    Returns (best_offers, rejected) where rejected is a list of raw rows with
    their reason.
    """
    by_product = {}
    rejected = []
    for row in rows:
        try:
            dim, fact, match = clean_offer(row["payload"])
        except RejectedRecord as exc:
            rejected.append((row, str(exc)))
            continue
        by_product.setdefault(dim["source_product_id"], []).append(
            {"raw_id": row["id"], "dim": dim, "fact": fact, "match": match,
             "ingested_at": row["ingested_at"]}
        )

    best = []
    for offers in by_product.values():
        winner = select_best_offer(offers)
        winner["offer_count"] = len(offers)
        best.append(winner)
    return best, rejected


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
            SELECT id, payload, ingested_at
            FROM raw.scraped_products
            WHERE source_name = :s AND batch_id = :b
            ORDER BY id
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

    offers, rejected = group_offers(rows)
    for row, reason in rejected:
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
                "reason": reason,
                "payload": json.dumps(row["payload"]),
            },
        )

    loaded = 0
    unmatched = []
    for offer in offers:
        dim = dict(offer["dim"])
        match = offer["match"]
        dim["tags"] = [f"offers:{offer['offer_count']}"]

        product_key = conn.execute(
            UPSERT_DIM, {**dim, "source_key": source_key}
        ).scalar_one()
        captured_at = offer["ingested_at"]
        conn.execute(
            INSERT_FACT,
            {
                **offer["fact"],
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
        else:
            unmatched.append(product_key)
        loaded += 1

    if unmatched:
        conn.execute(DELETE_MATCH, {"keys": unmatched})

    return {
        "batch_id": batch_id,
        "loaded": loaded,
        "rejected": len(rejected),
        "offers": len(rows),
        "matched": loaded - len(unmatched),
    }


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    engine = get_engine()
    try:
        with engine.begin() as conn:
            batch_id = os.getenv("BTECH_BATCH_ID") or latest_batch_id(conn)
            if batch_id is None:
                raise RuntimeError("no btech batches found; run load.btech_loader first")
            log.info("Transforming btech batch %s", batch_id)
            result = transform_batch(conn, batch_id)
        log.info(
            "Batch %s done: %s products from %s offers, %s rejected, %s with a match key",
            result["batch_id"], result["loaded"], result["offers"],
            result["rejected"], result["matched"],
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
