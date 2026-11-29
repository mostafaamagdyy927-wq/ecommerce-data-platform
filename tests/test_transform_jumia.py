"""Unit tests for the Jumia transform (no database needed)."""

from decimal import Decimal

import pytest

from transform.transform_jumia import clean_product, parse_discount, parse_price, parse_rating
from transform.transform_products import RejectedRecord

ROW = {
    "platform": "Jumia",
    "category": "Headphones",
    "product_description": "Recci REP-L27 HD Sound Wired Earphone (Type-C) - White",
    "product_price": "250.00",
    "product_rate": "4.2",
    "product_number_reviews": "5.0",
    "product_url": "https://www.jumia.com.eg/recci-rep-l27-250.html",
    "product_brand": "Recci",
    "product_discount": "64%",
    "product_storage": "",
    "product_ram": "",
}


def test_parse_price_with_thousands_separator():
    assert parse_price("2,399.00") == Decimal("2399.00")
    assert parse_price("130.00") == Decimal("130.00")


@pytest.mark.parametrize("bad", [None, "", "free", "0"])
def test_parse_price_rejects(bad):
    with pytest.raises(RejectedRecord):
        parse_price(bad)


def test_parse_discount():
    assert parse_discount("43%") == 43
    assert parse_discount("0") == 0
    assert parse_discount("") is None


def test_parse_rating_ignores_missing_and_bad_values():
    assert parse_rating("4.2") == Decimal("4.2")
    assert parse_rating("") is None
    assert parse_rating("9") is None


def test_clean_product_stores_claimed_discount_but_no_reference_price():
    dim, fact, match = clean_product(ROW)
    assert dim["source_product_id"] == ROW["product_url"]
    assert dim["brand"] == "Recci"
    assert fact["currency"] == "EGP"
    # Jumia publishes no old price: the selling price is the only real price.
    assert fact["price"] == fact["price_after_discount"] == Decimal("250.00")
    assert fact["discount_percentage"] == 64
    assert match.match_key == "recci|l27"


def test_junk_brand_falls_back_to_the_title():
    row = dict(ROW, product_brand="Silicone", product_description="Silicone Case for Samsung Galaxy A17")
    dim, fact, match = clean_product(row)
    assert dim["brand"] == "Samsung"
    # It is an accessory, so it must not be matched to the phone itself.
    assert match.match_key is None


def test_tags_carry_reviews_and_variant_columns():
    row = dict(ROW, product_number_reviews="26.0", product_storage="256GB", product_ram="8GB")
    dim, fact, match = clean_product(row)
    assert dim["tags"] == ["reviews:26", "storage:256GB", "ram:8GB"]


def test_clean_product_requires_title_and_url():
    with pytest.raises(RejectedRecord):
        clean_product(dict(ROW, product_description=""))
    with pytest.raises(RejectedRecord):
        clean_product(dict(ROW, product_url=""))
    with pytest.raises(RejectedRecord):
        clean_product("not a dict")
