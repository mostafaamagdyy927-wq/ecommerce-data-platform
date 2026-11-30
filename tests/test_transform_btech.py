"""Unit tests for the B.TECH transform (no database needed)."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from transform.transform_btech import (
    clean_offer,
    group_offers,
    offer_id,
    parse_discount,
    parse_price,
    product_url,
    split_category,
)
from transform.transform_products import RejectedRecord

INGESTED = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)

OFFER = {
    "title": "Samsung Galaxy A17 , 256 GB , 8 GB , 4G LTE , Dual-SIM - Light Blue",
    "current_price": "17449",
    "old_price": "19299",
    "discount": "10%",
    "url": "https://btech.com/en/p/samsung-galaxy-a17?offering_id=aaa",
    "category": "Mobiles Tablets > Mobile Phones",
}


def raw_row(payload, raw_id=1, ingested_at=INGESTED):
    return {"id": raw_id, "payload": payload, "ingested_at": ingested_at}


def test_product_url_drops_the_offer_parameter():
    assert (
        product_url("https://btech.com/en/p/samsung-galaxy-a17?offering_id=aaa")
        == "https://btech.com/en/p/samsung-galaxy-a17"
    )
    assert product_url("https://BTECH.com/en/p/x/") == "https://btech.com/en/p/x"


def test_product_url_rejects_junk():
    assert product_url("not a url") is None
    assert product_url(None) is None


def test_offer_id():
    assert offer_id("https://btech.com/en/p/x?offering_id=abc") == "abc"
    assert offer_id("https://btech.com/en/p/x") is None


def test_parse_price_handles_thousands_separator():
    assert parse_price("16,499.00") == Decimal("16499.00")
    assert parse_price(" 16499 ") == Decimal("16499")


@pytest.mark.parametrize("bad", [None, "", "free", "0"])
def test_parse_price_rejects(bad):
    with pytest.raises(RejectedRecord):
        parse_price(bad)


def test_parse_discount():
    assert parse_discount("8%") == 8
    assert parse_discount("0%") == 0
    assert parse_discount("") is None
    assert parse_discount(None) is None


def test_parse_discount_out_of_range():
    with pytest.raises(RejectedRecord):
        parse_discount("120%")


def test_split_category():
    assert split_category("Laptop Pc > Laptop Pc Accessories") == (
        "Laptop Pc",
        "Laptop Pc > Laptop Pc Accessories",
    )
    assert split_category(None) == ("Unknown", None)


def test_clean_offer_maps_reference_price_and_selling_price():
    dim, fact, match = clean_offer(OFFER)
    assert dim["source_product_id"] == "https://btech.com/en/p/samsung-galaxy-a17"
    assert dim["sku"] == "aaa"
    assert dim["brand"] == "Samsung"
    assert dim["category"] == "Mobiles Tablets"
    # price = the reference price, price_after_discount = what you pay
    assert fact["price"] == Decimal("19299")
    assert fact["price_after_discount"] == Decimal("17449")
    assert fact["discount_percentage"] == 10
    assert fact["currency"] == "EGP"
    assert match.match_key == "samsung|a17"


def test_clean_offer_without_old_price_drops_the_claim():
    payload = dict(OFFER, old_price="")
    dim, fact, match = clean_offer(payload)
    assert fact["price"] == fact["price_after_discount"] == Decimal("17449")
    assert fact["discount_percentage"] is None


def test_clean_offer_with_old_price_below_current_price_drops_the_claim():
    payload = dict(OFFER, old_price="10000")
    dim, fact, match = clean_offer(payload)
    assert fact["price"] == Decimal("17449")
    assert fact["discount_percentage"] is None


def test_clean_offer_requires_title_and_url():
    with pytest.raises(RejectedRecord):
        clean_offer(dict(OFFER, title=""))
    with pytest.raises(RejectedRecord):
        clean_offer(dict(OFFER, url=""))
    with pytest.raises(RejectedRecord):
        clean_offer("not a dict")


def test_group_offers_keeps_the_cheapest_offer_per_product():
    cheap = dict(OFFER, current_price="16000", url=OFFER["url"].replace("aaa", "bbb"))
    rows = [
        raw_row(OFFER, raw_id=1),
        raw_row(cheap, raw_id=2),
        raw_row(dict(OFFER, url=OFFER["url"] + "&x=1"), raw_id=3),
    ]
    offers, rejected = group_offers(rows)
    assert rejected == []
    assert len(offers) == 1
    winner = offers[0]
    assert winner["fact"]["price_after_discount"] == Decimal("16000")
    assert winner["offer_count"] == 3


def test_group_offers_reports_invalid_rows():
    rows = [raw_row(OFFER, raw_id=1), raw_row(dict(OFFER, current_price=""), raw_id=2)]
    offers, rejected = group_offers(rows)
    assert len(offers) == 1
    assert len(rejected) == 1
    assert "price" in rejected[0][1]
