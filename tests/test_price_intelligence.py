"""Unit tests for the price intelligence rules (no database needed)."""

from datetime import datetime, timezone
from decimal import Decimal

from ml.price_intelligence import (
    DEFAULT_RULES,
    Rules,
    category_stats,
    detect,
    discount_signals,
    outlier_signal,
)

SINCE = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
EMPTY_STATS = {"price": {}, "claims": {}}


def row(**overrides):
    values = {
        "product_key": 1,
        "source_name": "btech",
        "batch_id": "btech_test",
        "category": "Mobiles",
        "category_label": "Mobiles > Phones",
        "title": "Samsung Galaxy A17",
        "effective_price": Decimal("1000"),
        "claimed_discount": Decimal("20"),
        "computed_discount": Decimal("20"),
        "snapshot_count": 1,
        "previous_effective_price": None,
        "previous_captured_at": None,
        "price_change_pct": None,
    }
    values.update(overrides)
    return values


def signals(found):
    return {signal.signal for signal in found}


def test_consistent_discount_raises_nothing():
    assert discount_signals(row(), EMPTY_STATS) == []


def test_no_discount_raises_nothing():
    assert discount_signals(
        row(claimed_discount=Decimal("0"), computed_discount=Decimal("0")), EMPTY_STATS
    ) == []


def test_claimed_discount_without_reference_price_is_unverifiable():
    found = discount_signals(row(computed_discount=None), EMPTY_STATS)
    assert signals(found) == {"discount_unverifiable"}
    assert found[0].severity == "info"


def test_discount_mismatch_beyond_tolerance():
    found = discount_signals(
        row(claimed_discount=Decimal("44"), computed_discount=Decimal("12.5")), EMPTY_STATS
    )
    assert signals(found) == {"discount_mismatch"}
    assert found[0].severity == "error"


def test_small_difference_is_rounding_not_a_mismatch():
    found = discount_signals(
        row(claimed_discount=Decimal("20"), computed_discount=Decimal("18.5")), EMPTY_STATS
    )
    assert "discount_mismatch" not in signals(found)


def test_extreme_claim_against_the_category_norm():
    stats = {"price": {}, "claims": {("btech", "Mobiles"): 10.0}}
    found = discount_signals(
        row(claimed_discount=Decimal("55"), computed_discount=Decimal("55")), stats
    )
    assert "extreme_claim" in signals(found)


def test_normal_claim_is_not_extreme():
    stats = {"price": {}, "claims": {("btech", "Mobiles"): 15.0}}
    found = discount_signals(
        row(claimed_discount=Decimal("20"), computed_discount=Decimal("20")), stats
    )
    assert "extreme_claim" not in signals(found)


def test_claim_norm_needs_enough_samples():
    rows = [row(product_key=index) for index in range(5)]
    stats = category_stats(rows, Rules(min_claim_sample=10))
    assert stats["claims"] == {}


def test_fake_discount_needs_history():
    # One snapshot only: the rule stays quiet instead of guessing.
    found = discount_signals(row(claimed_discount=Decimal("30"), computed_discount=None), EMPTY_STATS)
    assert "fake_discount" not in signals(found)


def test_fake_discount_when_price_did_not_move():
    found = discount_signals(
        row(
            claimed_discount=Decimal("30"),
            computed_discount=None,
            snapshot_count=2,
            previous_effective_price=Decimal("1000"),
            previous_captured_at=SINCE,
            price_change_pct=Decimal("0"),
        ),
        EMPTY_STATS,
    )
    assert "fake_discount" in signals(found)


def test_real_price_drop_is_not_a_fake_discount():
    found = discount_signals(
        row(
            claimed_discount=Decimal("30"),
            computed_discount=None,
            snapshot_count=2,
            previous_effective_price=Decimal("1428"),
            previous_captured_at=SINCE,
            price_change_pct=Decimal("-30"),
        ),
        EMPTY_STATS,
    )
    assert "fake_discount" not in signals(found)


def test_category_price_stats_need_enough_products():
    few = [row(product_key=index) for index in range(5)]
    stats = category_stats(few, Rules(min_category_size=30))
    assert stats["price"] == {}


def test_category_stats_median_and_claim_norm():
    rows = [row(product_key=index, effective_price=Decimal(100 + index)) for index in range(30)]
    stats = category_stats(rows, Rules(min_category_size=10, min_claim_sample=10))
    price = stats["price"][("btech", "Mobiles > Phones")]
    assert price["n"] == 30
    assert price["median"] == 114.5
    assert stats["claims"][("btech", "Mobiles")] == 20.0


def test_outlier_needs_a_big_gap_from_the_category():
    stats = {
        "price": {("btech", "Mobiles > Phones"): {"n": 40, "median": 1000.0,
                                                 "q1": 900.0, "q3": 1100.0}},
        "claims": {},
    }
    assert outlier_signal(row(effective_price=Decimal("9000")), stats) is not None
    assert outlier_signal(row(effective_price=Decimal("1500")), stats) is None


def test_detect_returns_one_row_per_signal():
    rows = [
        row(product_key=1, computed_discount=None, claimed_discount=Decimal("43")),
        row(product_key=2, claimed_discount=Decimal("20"), computed_discount=Decimal("20")),
    ]
    anomalies = detect(rows, DEFAULT_RULES)
    assert [anomaly["signal"] for anomaly in anomalies] == ["discount_unverifiable"]
    assert anomalies[0]["product_key"] == 1
    assert anomalies[0]["source_name"] == "btech"


def test_isolation_forest_flags_an_extreme_price():
    from ml.price_intelligence import isolation_forest_signals

    rows = [
        row(product_key=index, effective_price=Decimal(100 + index % 20))
        for index in range(200)
    ]
    rows.append(row(product_key=999, effective_price=Decimal("900000")))
    found = isolation_forest_signals(rows, EMPTY_STATS)
    flagged = {hit["row"]["product_key"] for hit in found}
    assert 999 in flagged
    assert all(hit["signal"].signal == "statistical_outlier" for hit in found)


def test_isolation_forest_skips_a_tiny_store():
    from ml.price_intelligence import isolation_forest_signals

    rows = [row(product_key=index, effective_price=Decimal(100 + index)) for index in range(5)]
    assert isolation_forest_signals(rows, EMPTY_STATS) == []
