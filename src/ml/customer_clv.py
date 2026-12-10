"""Predict 90-day Olist customer spend using the SQL CLV backtest model."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path


HORIZON_DAYS = 90
TRAIN_CUTOFF = date(2017, 12, 1)
VALIDATION_CUTOFF = date(2018, 3, 1)
VALIDATION_END = VALIDATION_CUTOFF + timedelta(days=HORIZON_DAYS)
OBSERVED_THROUGH = date(2018, 9, 1)

# Materialize and analyze the eligible orders once, as in the backtest.
LOAD_ORDERS_SQL = """
CREATE TEMP TABLE clv_prediction_orders ON COMMIT DROP AS
SELECT customer_unique_id, delivered_at, order_value_brl
FROM dwh.v_olist_clv_orders
WHERE delivered_at < CAST(:as_of AS date)
"""

PREPARE_ORDERS = (
    "SET LOCAL statement_timeout = '60s'",
    "SET LOCAL jit = off",
    "SET LOCAL enable_nestloop = off",
    LOAD_ORDERS_SQL,
    "ANALYZE pg_temp.clv_prediction_orders",
    "SET LOCAL enable_nestloop = on",
)

# Keep the buckets, smoothing and calibration consistent with
# sql/12_customer_clv_backtest_profile.sql.
PREDICT_SQL = """
WITH parameters AS (
    SELECT CAST(:train_cutoff AS date) AS train_cutoff,
           CAST(:validation_cutoff AS date) AS validation_cutoff,
           CAST(:as_of AS date) AS as_of,
           CAST(:horizon_days AS integer) AS horizon
), cutoffs AS (
    SELECT cohort.split, cohort.cutoff_date, p.horizon
    FROM parameters p
    CROSS JOIN LATERAL (
        VALUES ('train', p.train_cutoff),
               ('validation', p.validation_cutoff),
               ('score', p.as_of)
    ) AS cohort(split, cutoff_date)
), snapshots AS (
    SELECT c.split, c.cutoff_date, o.customer_unique_id,
           c.cutoff_date - max(o.delivered_at::date) FILTER (
               WHERE o.delivered_at < c.cutoff_date
           ) AS recency_days,
           count(*) FILTER (WHERE o.delivered_at < c.cutoff_date) AS order_count,
           avg(o.order_value_brl) FILTER (
               WHERE o.delivered_at < c.cutoff_date
           ) AS average_order_brl,
           coalesce(sum(o.order_value_brl) FILTER (
               WHERE o.delivered_at >= c.cutoff_date
           ), 0) AS target_brl
    FROM cutoffs c
    JOIN pg_temp.clv_prediction_orders o ON o.delivered_at < CASE
        WHEN c.split = 'score' THEN c.cutoff_date
        ELSE c.cutoff_date + c.horizon
    END
    WHERE c.split <> 'score'
       OR NULLIF(CAST(:customer_id AS text), '') IS NULL
       OR o.customer_unique_id = :customer_id
    GROUP BY c.split, c.cutoff_date, o.customer_unique_id
    HAVING min(o.delivered_at) < c.cutoff_date
), segments AS (
    SELECT *,
           width_bucket(recency_days, ARRAY[1, 31, 91, 181, 366]) AS recency_band,
           order_count > 1 AS repeat_at_cutoff
    FROM snapshots
), global_fit AS (
    SELECT avg(target_brl) AS mean_clv FROM segments WHERE split = 'train'
), segment_fit AS (
    SELECT recency_band, repeat_at_cutoff, sum(target_brl) AS spend, count(*) AS n
    FROM segments
    WHERE split = 'train'
    GROUP BY recency_band, repeat_at_cutoff
), predictions AS (
    SELECT s.*,
           (coalesce(f.spend, 0) + 500 * g.mean_clv)
               / (coalesce(f.n, 0) + 500) AS raw_prediction_brl
    FROM segments s CROSS JOIN global_fit g
    LEFT JOIN segment_fit f USING (recency_band, repeat_at_cutoff)
    WHERE s.split IN ('validation', 'score')
), calibration AS (
    SELECT sum(target_brl) / nullif(sum(raw_prediction_brl), 0) AS multiplier
    FROM predictions
    WHERE split = 'validation'
)
SELECT p.customer_unique_id, p.cutoff_date AS as_of_date,
       p.cutoff_date + settings.horizon AS forecast_end_exclusive,
       p.order_count, p.recency_days, round(p.average_order_brl, 2) AS average_order_brl,
       round(p.raw_prediction_brl * c.multiplier, 2) AS predicted_clv_90d_brl
FROM predictions p CROSS JOIN calibration c CROSS JOIN parameters settings
WHERE p.split = 'score'
ORDER BY p.raw_prediction_brl * c.multiplier DESC NULLS LAST, p.customer_unique_id
"""


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--customer-id", help="Olist customer_unique_id")
    parser.add_argument("--output", type=Path, help="Write all matching predictions to a CSV")
    parser.add_argument("--docker", action="store_true", help="Query the Compose postgres service with psql")
    args = parser.parse_args(argv)
    if not VALIDATION_END <= args.as_of <= OBSERVED_THROUGH:
        parser.error(f"--as-of must be between {VALIDATION_END} and {OBSERVED_THROUGH}")
    if args.customer_id is not None:
        args.customer_id = args.customer_id.strip()
        if not args.customer_id:
            parser.error("--customer-id cannot be blank")
    return args


def predict(as_of, customer_id=None, *, docker=False):
    parameters = {
        "train_cutoff": TRAIN_CUTOFF,
        "validation_cutoff": VALIDATION_CUTOFF,
        "as_of": as_of,
        "horizon_days": HORIZON_DAYS,
        "customer_id": customer_id or "",
    }
    if docker:
        return predict_with_psql(parameters)

    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError
    from extract.api_client import get_engine

    engine = get_engine()
    try:
        with engine.begin() as connection:
            if connection.execute(text("SELECT to_regclass('dwh.v_olist_clv_orders')")).scalar() is None:
                raise RuntimeError("Apply sql/10_customer_clv.sql before running predictions.")
            for statement in PREPARE_ORDERS:
                connection.execute(text(statement), parameters)
            return connection.execute(text(PREDICT_SQL), parameters).mappings().all()
    except SQLAlchemyError as error:
        raise RuntimeError(str(error.orig)) from error
    finally:
        engine.dispose()


def predict_with_psql(parameters):
    command = [
        "docker", "compose", "exec", "-T", "postgres", "sh", "-c",
        'exec psql -X -w -q --csv -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"',
        "psql",
    ]
    for name, value in parameters.items():
        command.extend(["-v", f"{name}={value}"])

    # psql quotes these variables as SQL string literals, including customer IDs.
    statements = ("BEGIN", *PREPARE_ORDERS, PREDICT_SQL, "COMMIT")
    script = ";\n".join(statements) + ";\n\\quit\n"
    script = re.sub(r"(?<!:):([a-z_]+)", lambda match: f":'{match[1]}'", script)
    result = subprocess.run(
        command,
        cwd=Path(__file__).resolve().parents[2],
        input=script,
        capture_output=True,
        encoding="utf-8",
        timeout=150,
    )
    if result.returncode:
        detail = result.stderr.strip() or f"psql exited with status {result.returncode}"
        if 'relation "dwh.v_olist_clv_orders" does not exist' in detail:
            detail = "Apply sql/10_customer_clv.sql before running predictions."
        raise RuntimeError(detail)

    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    for row in rows:
        row["order_count"] = int(row["order_count"])
        row["recency_days"] = int(row["recency_days"])
        row["predicted_clv_90d_brl"] = row["predicted_clv_90d_brl"] or None
    return rows


def main(argv=None):
    args = parse_args(argv)
    print("Calculating CLV from Olist order history...", file=sys.stderr, flush=True)
    try:
        rows = predict(args.as_of, args.customer_id, docker=args.docker)
        if not rows:
            if args.customer_id:
                raise RuntimeError(f"No eligible paid and delivered orders for {args.customer_id!r} before {args.as_of}.")
            raise RuntimeError(f"No eligible paid and delivered orders before {args.as_of}.")
        if rows[0]["predicted_clv_90d_brl"] is None:
            raise RuntimeError("The training or validation data is insufficient to calibrate CLV.")
        if args.output:
            with args.output.open("w", encoding="utf-8", newline="") as file:
                writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
    except ModuleNotFoundError as error:
        raise SystemExit("CLV failed: use --docker or run in the project's Python environment.") from error
    except subprocess.TimeoutExpired as error:
        raise SystemExit("CLV failed: Docker did not return a result within 150 seconds.") from error
    except KeyboardInterrupt:
        raise SystemExit("CLV canceled.") from None
    except (RuntimeError, ValueError, OSError) as error:
        raise SystemExit(f"CLV failed: {error}") from error

    report = {
        "customers": len(rows),
        "as_of": args.as_of,
        "forecast_end_exclusive": args.as_of + timedelta(days=HORIZON_DAYS),
        "preview": [dict(row) for row in rows[:5]],
    }
    if args.output:
        report["csv"] = args.output
    print(json.dumps(report, default=str, indent=2))


if __name__ == "__main__":
    main()
