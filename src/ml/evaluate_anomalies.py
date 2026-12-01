"""Measure how many price anomaly flags are real.

Run from the repo root with PYTHONPATH=src.

1. Make a sample of flags to review (up to 10 per signal):
       python -m ml.evaluate_anomalies sample

   Writes data/eval/anomaly_sample.csv. For each row, look at the product,
   its price and the detail, and fill the last column "label":
   1 = the flag is justified (this price or discount really looks wrong)
   0 = false alarm (the price or discount looks normal)

2. Compute precision per signal:
       python -m ml.evaluate_anomalies score
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

from sqlalchemy import text

from extract.api_client import get_engine

ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = ROOT / "data" / "eval"
SAMPLE_FILE = EVAL_DIR / "anomaly_sample.csv"
PER_SIGNAL = 10

SAMPLE_SQL = text(
    """
    WITH ranked AS (
        SELECT a.anomaly_id, a.signal, a.severity, a.source_name, a.detail,
               p.title, l.effective_price, l.currency,
               row_number() OVER (PARTITION BY a.signal ORDER BY random()) AS rn
        FROM dwh.price_anomaly a
        JOIN dwh.dim_product p ON p.product_key = a.product_key
        LEFT JOIN dwh.v_latest_price l ON l.product_key = a.product_key
        WHERE a.severity <> 'info'
    )
    SELECT anomaly_id, signal, severity, source_name, title,
           effective_price, currency, detail
    FROM ranked
    WHERE rn <= :per_signal
    ORDER BY signal, rn
    """
)

FIELDS = [
    "anomaly_id", "signal", "severity", "source_name", "title",
    "effective_price", "currency", "detail", "label",
]


def make_sample():
    engine = get_engine()
    try:
        with engine.connect() as connection:
            rows = connection.execute(SAMPLE_SQL, {"per_signal": PER_SIGNAL}).mappings().all()
    finally:
        engine.dispose()

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    with SAMPLE_FILE.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({**{k: row[k] for k in FIELDS if k != "label"}, "label": ""})

    counts = {}
    for row in rows:
        counts[row["signal"]] = counts.get(row["signal"], 0) + 1
    print(f"Wrote {len(rows)} flags to {SAMPLE_FILE}")
    for signal, count in sorted(counts.items()):
        print(f"  {signal}: {count}")
    print("Fill the 'label' column: 1 = justified flag, 0 = false alarm.")


def score_sample():
    with SAMPLE_FILE.open("r", encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))

    labelled = [row for row in rows if (row.get("label") or "").strip() in ("0", "1")]
    if not labelled:
        raise SystemExit("No labels found. Fill the 'label' column first.")

    print(f"Labelled flags: {len(labelled)} of {len(rows)}\n")
    by_signal = {}
    for row in labelled:
        total, good = by_signal.get(row["signal"], (0, 0))
        by_signal[row["signal"]] = (total + 1, good + (row["label"].strip() == "1"))

    for signal in sorted(by_signal):
        total, good = by_signal[signal]
        print(f"{signal}: {good}/{total} justified ({good / total:.0%})")

    all_good = sum(good for _, good in by_signal.values())
    print(f"\nOverall precision: {all_good / len(labelled):.1%}")

    print("\nFalse alarms (label 0), to learn from:")
    for row in labelled:
        if row["label"].strip() == "0":
            print(f"  [{row['signal']}] {row['title']} | {row['effective_price']} | {row['detail']}")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("sample", "score"):
        raise SystemExit("Usage: python -m ml.evaluate_anomalies sample|score")
    make_sample() if sys.argv[1] == "sample" else score_sample()


if __name__ == "__main__":
    main()

