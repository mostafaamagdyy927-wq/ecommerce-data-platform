"""Price Intelligence: turns the clean layer into price insight.

Four rules that are explainable in one sentence, plus one unsupervised model
(Isolation Forest) for the cases no rule describes:

1. `discount_mismatch`     error  the claimed % does not match the reference price
2. `discount_unverifiable` info   a % is claimed but no reference price is published
3. `extreme_claim`         warn   the claimed % is far above the category norm
4. `fake_discount`         warn   a % is claimed but our own history shows no price drop
5. `price_outlier`         warn   the price is far outside its category
6. `statistical_outlier`   warn   Isolation Forest: the row is isolated in the
                                  (price, claimed %, discount gap, price vs
                                  category) space of its own store

Rules 1-3 and 5 work from a single snapshot. Rule 4 needs at least two
snapshots of the same product, so it switches itself on as the daily Airflow
runs accumulate price history. The number of snapshots is stored on every row,
so the dashboard can say "not enough history yet" instead of guessing.

Usage (from the repo root, with PYTHONPATH=src):
    python -m ml.price_intelligence
"""

from __future__ import annotations

import logging
import math
import statistics
from dataclasses import dataclass

from sklearn.ensemble import IsolationForest
from sqlalchemy import text

from extract.api_client import get_engine

log = logging.getLogger("price_intelligence")

INFO = "info"
WARN = "warn"
ERROR = "error"

FOREST_SIGNAL = "statistical_outlier"

# Olist has no product titles and no price history, so a price far from its
# category is an estimate, not evidence. Those two signals stay visible but
# are reported as info instead of warn (measured precision on a labelled
# sample: price_outlier 1/10, statistical_outlier 0/10).
LOW_CONFIDENCE_SOURCES = {"olist_csv"}
LOW_CONFIDENCE_SIGNALS = {"price_outlier", FOREST_SIGNAL}

SOURCE_SQL = text(
    """
    SELECT product_key, source_name, batch_id, category, category_label, title,
           effective_price, claimed_discount, computed_discount, snapshot_count,
           previous_effective_price, previous_captured_at, price_change_pct
    FROM dwh.v_discount_audit
    """
)

DELETE_SQL = text("DELETE FROM dwh.price_anomaly")

INSERT_SQL = text(
    """
    INSERT INTO dwh.price_anomaly
        (product_key, source_name, batch_id, signal, severity, metric, detail)
    VALUES
        (:product_key, :source_name, :batch_id, :signal, :severity, :metric, :detail)
    ON CONFLICT (product_key, batch_id, signal) DO UPDATE
    SET severity    = EXCLUDED.severity,
        metric      = EXCLUDED.metric,
        detail      = EXCLUDED.detail,
        detected_at = now()
    """
)


@dataclass(frozen=True)
class Rules:
    """Every threshold in one place, so they can be explained and tuned."""

    discount_tolerance: float = 2.0      # percentage points
    extreme_claim_pct: float = 60.0      # a single claim this big is suspicious
    extreme_claim_factor: float = 3.0    # ... or this many times the category norm
    fake_discount_min_claim: float = 15.0
    fake_discount_min_drop: float = 1.0  # a real sale drops the price at least 1%
    outlier_factor: float = 3.0          # price > 3x median and above the upper fence
    min_category_size: int = 30          # below this a category price median means nothing
    min_claim_sample: int = 10           # below this a category discount norm means nothing
    forest_contamination: float = 0.02   # share of products the isolation forest flags
    forest_min_rows: int = 100           # below this a forest learns noise


DEFAULT_RULES = Rules()


@dataclass(frozen=True)
class Signal:
    signal: str
    severity: str
    detail: str
    metric: float | None = None


def _num(value):
    return None if value is None else float(value)


def category_stats(rows, rules: Rules = DEFAULT_RULES):
    """Category norms, at two levels, because they answer different questions.

    * `price`  is keyed by `category_label`, the narrow group: a laptop and a
      laptop sleeve are not comparable, and that is where a price outlier lives.
    * `claims` is keyed by `category`, the broad group: a discount norm needs a
      bigger sample, and B.TECH splits its catalogue into many small sub
      categories.

    A group with too few products is left out, so a median is never computed
    from a handful of rows.
    """
    prices = {}
    claims = {}
    for row in rows:
        label_key = (row["source_name"], row["category_label"] or row["category"] or "Unknown")
        price = _num(row["effective_price"])
        if price is not None:
            prices.setdefault(label_key, []).append(price)

        claim_key = (row["source_name"], row["category"] or "Unknown")
        claim = _num(row["claimed_discount"])
        if claim is not None and claim > 0:
            claims.setdefault(claim_key, []).append(claim)

    price_stats = {}
    for key, values in prices.items():
        if len(values) < rules.min_category_size:
            continue
        ordered = sorted(values)
        q1, _, q3 = statistics.quantiles(ordered, n=4, method="inclusive")
        price_stats[key] = {
            "n": len(values),
            "median": statistics.median(ordered),
            "q1": q1,
            "q3": q3,
        }

    claim_stats = {
        key: statistics.median(values)
        for key, values in claims.items()
        if len(values) >= rules.min_claim_sample
    }
    return {"price": price_stats, "claims": claim_stats}


def _price_stats(row, stats):
    key = (row["source_name"], row["category_label"] or row["category"] or "Unknown")
    return stats["price"].get(key)


def _claim_norm(row, stats):
    return stats["claims"].get((row["source_name"], row["category"] or "Unknown"))


def discount_signals(row, stats, rules: Rules = DEFAULT_RULES) -> list[Signal]:
    """Signals 1-4: everything about the claimed discount."""
    claimed = _num(row["claimed_discount"])
    computed = _num(row["computed_discount"])
    signals = []

    if claimed is None or claimed <= 0:
        return signals

    if computed is None:
        signals.append(
            Signal(
                "discount_unverifiable",
                INFO,
                f"claims {claimed:.0f}% off but publishes no reference price",
                claimed,
            )
        )
    elif abs(claimed - computed) > rules.discount_tolerance:
        signals.append(
            Signal(
                "discount_mismatch",
                ERROR,
                f"claims {claimed:.0f}% off but the reference price implies {computed:.1f}%",
                round(computed - claimed, 2),
            )
        )

    median_claim = _claim_norm(row, stats)
    if median_claim:
        if claimed >= rules.extreme_claim_pct or claimed >= rules.extreme_claim_factor * median_claim:
            signals.append(
                Signal(
                    "extreme_claim",
                    WARN,
                    f"claims {claimed:.0f}% off; the category median claim is {median_claim:.0f}%",
                    round(claimed / median_claim, 2),
                )
            )

    snapshots = int(row["snapshot_count"] or 0)
    change = _num(row["price_change_pct"])
    if claimed >= rules.fake_discount_min_claim and snapshots >= 2:
        if change is None or change > -rules.fake_discount_min_drop:
            since = row["previous_captured_at"]
            since_text = since.date().isoformat() if since else "the previous snapshot"
            signals.append(
                Signal(
                    "fake_discount",
                    WARN,
                    f"claims {claimed:.0f}% off but the price has not fallen since {since_text}",
                    claimed,
                )
            )
    return signals


def outlier_signal(row, stats, rules: Rules = DEFAULT_RULES) -> Signal | None:
    """Signal 5: a price far outside the category it sits in."""
    category = _price_stats(row, stats)
    price = _num(row["effective_price"])
    if not category or price is None or category["median"] <= 0:
        return None
    median = category["median"]
    upper_fence = category["q3"] + rules.outlier_factor * (category["q3"] - category["q1"])
    if price > rules.outlier_factor * median and price > upper_fence:
        return Signal(
            "price_outlier",
            WARN,
            f"{price:,.0f} is {price / median:.1f}x the category median ({median:,.0f})",
            round(price / median, 2),
        )
    return None


def isolation_forest_signals(rows, stats, rules: Rules = DEFAULT_RULES) -> list[dict]:
    """Unsupervised anomaly score per store: Isolation Forest.

    Features per product: log price, claimed discount, the gap between the
    claimed and the computed discount, and how far the price sits from its
    category median. The forest needs no labels, which is the point: nobody has
    marked which prices are wrong.

    It runs per store, because the two catalogues have different price scales,
    and it flags the most isolated `forest_contamination` share of that store.
    """
    found = []
    by_source = {}
    for row in rows:
        by_source.setdefault(row["source_name"], []).append(row)

    for source, items in by_source.items():
        usable = []
        for row in items:
            price = _num(row["effective_price"])
            if price is None or price <= 0:
                continue
            category = _price_stats(row, stats)
            median = category["median"] if category and category["median"] > 0 else price
            claimed = _num(row["claimed_discount"]) or 0.0
            computed = _num(row["computed_discount"])
            gap = 0.0 if computed is None else claimed - computed
            usable.append((row, [math.log(price), claimed, gap, math.log(price / median)]))
        if len(usable) < rules.forest_min_rows:
            continue

        features = [vector for _, vector in usable]
        model = IsolationForest(
            n_estimators=200,
            contamination=rules.forest_contamination,
            random_state=42,
        )
        model.fit(features)
        predictions = model.predict(features)
        scores = model.decision_function(features)
        for (row, _), prediction, score in zip(usable, predictions, scores):
            if prediction == -1:
                found.append(
                    {
                        "row": row,
                        "signal": Signal(
                            FOREST_SIGNAL,
                            WARN,
                            f"unsupervised outlier in {source} (isolation forest score {-score:.3f})",
                            round(float(-score), 4),
                        ),
                    }
                )
    return found


def detect(rows, rules: Rules = DEFAULT_RULES) -> list[dict]:
    """Every anomaly for every product in `rows`."""
    stats = category_stats(rows, rules)
    anomalies = []
    forest = {}
    for hit in isolation_forest_signals(rows, stats, rules):
        forest.setdefault(hit["row"]["product_key"], []).append(hit["signal"])

    for row in rows:
        found = discount_signals(row, stats, rules)
        outlier = outlier_signal(row, stats, rules)
        if outlier:
            found.append(outlier)
        found.extend(forest.get(row["product_key"], []))
        for signal in found:
            severity = signal.severity
            if (
                row["source_name"] in LOW_CONFIDENCE_SOURCES
                and signal.signal in LOW_CONFIDENCE_SIGNALS
            ):
                severity = INFO
            anomalies.append(
                {
                    "product_key": row["product_key"],
                    "source_name": row["source_name"],
                    "batch_id": row["batch_id"],
                    "signal": signal.signal,
                    "severity": severity,
                    "metric": signal.metric,
                    "detail": signal.detail,
                }
            )
    return anomalies


def summarize(anomalies) -> dict:
    counts = {}
    for anomaly in anomalies:
        counts[anomaly["signal"]] = counts.get(anomaly["signal"], 0) + 1
    return counts


def refresh(conn, rules: Rules = DEFAULT_RULES) -> dict:
    """Recompute every anomaly from the current warehouse state."""
    rows = conn.execute(SOURCE_SQL).mappings().all()
    anomalies = detect(rows, rules)
    conn.execute(DELETE_SQL)
    if anomalies:
        conn.execute(INSERT_SQL, anomalies)
    return {"products": len(rows), "anomalies": len(anomalies), "signals": summarize(anomalies)}


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    engine = get_engine()
    try:
        with engine.begin() as conn:
            result = refresh(conn)
        log.info("Price intelligence: %s products scanned, %s anomalies",
                 result["products"], result["anomalies"])
        for signal, count in sorted(result["signals"].items(), key=lambda item: -item[1]):
            log.info("  %-24s %s", signal, count)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
