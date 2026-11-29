"""Unit tests for cross-store matching (no database needed)."""

from decimal import Decimal

from ml.price_matching import build_pairs, candidate_pairs, cheapest_per_store, score_pairs

BTECH = "Samsung Galaxy A17 , 256 GB , 8 GB , 4G LTE , Dual-SIM - Light Blue"
JUMIA = "Samsung Galaxy A17 Dual SIM , 256GB, 8GB RAM, 4G LTE - Black"


def product(product_key, source, title, price, variant=(), match_key="samsung|a17", accessory=False):
    return {
        "product_key": product_key,
        "match_key": match_key,
        "brand_key": "samsung",
        "model_key": "a17",
        "variant": list(variant),
        "is_accessory": accessory,
        "source_name": source,
        "title": title,
        "effective_price": Decimal(str(price)),
    }


def test_candidate_pairs_only_across_stores():
    rows = [
        product(1, "btech", BTECH, 17449, ["256gb", "8gb"]),
        product(2, "jumia", JUMIA, 11790, ["256gb", "8gb"]),
    ]
    pairs = candidate_pairs(rows)
    assert len(pairs) == 1
    match_key, left, right = pairs[0]
    assert match_key == "samsung|a17"
    assert left["product_key"] == 1 and right["product_key"] == 2


def test_same_store_products_never_pair():
    rows = [
        product(1, "jumia", JUMIA, 11790, ["256gb", "8gb"]),
        product(2, "jumia", JUMIA, 11990, ["256gb", "8gb"]),
    ]
    assert candidate_pairs(rows) == []


def test_accessories_are_skipped():
    rows = [
        product(1, "btech", BTECH, 17449, ["256gb", "8gb"]),
        product(2, "jumia", "Case for Samsung Galaxy A17", 150, [], accessory=True),
    ]
    assert candidate_pairs(rows) == []


def test_cheapest_listing_per_store_and_variant():
    rows = [
        product(1, "jumia", JUMIA, 11790, ["256gb", "8gb"]),
        product(2, "jumia", JUMIA, 11990, ["256gb", "8gb"]),
        product(3, "jumia", JUMIA, 8760, ["128gb", "4gb"]),
    ]
    chosen = {row["product_key"] for row in cheapest_per_store(rows)}
    assert chosen == {1, 3}


def test_identical_titles_score_one():
    rows = [
        product(1, "btech", BTECH, 17449, ["256gb", "8gb"]),
        product(2, "jumia", BTECH, 11790, ["256gb", "8gb"]),
    ]
    scored = score_pairs(candidate_pairs(rows))
    assert scored[0]["similarity"] == 1.0
    assert scored[0]["accepted"] is True


def test_low_similarity_is_dropped():
    rows = [
        product(1, "btech", BTECH, 17449, ["256gb", "8gb"]),
        product(2, "jumia", "Mobile phone", 11790, ["256gb", "8gb"]),
    ]
    assert build_pairs(rows, threshold=0.5) == []


def test_variant_mismatch_is_kept_but_flagged():
    rows = [
        product(1, "btech", BTECH, 17449, ["256gb", "8gb"]),
        product(2, "jumia", JUMIA, 8760, ["128gb", "4gb"]),
    ]
    scored = score_pairs(candidate_pairs(rows))
    assert scored[0]["variant_ok"] is False


def test_pairs_are_ordered_by_product_key():
    rows = [
        product(9, "jumia", JUMIA, 11790, ["256gb", "8gb"]),
        product(4, "btech", BTECH, 17449, ["256gb", "8gb"]),
    ]
    pair = build_pairs(rows)[0]
    assert pair["product_key_a"] == 4
    assert pair["product_key_b"] == 9
    assert pair["source_a"] == "btech"
