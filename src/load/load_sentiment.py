
import argparse
import csv
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from psycopg2.extras import execute_values
from sqlalchemy import create_engine
from sqlalchemy.engine import URL


ROOT = Path(__file__).resolve().parents[1]

DEFAULT_CSV = ROOT / "outputs" / "predictions" / "olist_sentiment_predictions.csv"

TABLE = "analytics.fact_review_sentiment"
CHUNK_SIZE = 1000

REQUIRED_ENV = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
)

EXPECTED_COLUMNS = [
    "review_id",
    "order_id",
    "review_score",
    "review_text",
    "actual_sentiment",
    "predicted_sentiment",
    "prediction_confidence",
]

log = logging.getLogger("sentiment_loader")


def get_engine(env_file):
    load_dotenv(env_file)

    missing = [key for key in REQUIRED_ENV if not os.getenv(key)]
    if missing:
        raise RuntimeError(
            "Missing environment variables: "
            + ", ".join(missing)
            + f". Check your .env file: {env_file}"
        )

    query = {}
    sslmode = os.getenv("POSTGRES_SSLMODE")
    if sslmode:
        query["sslmode"] = sslmode

    url = URL.create(
        "postgresql+psycopg2",
        username=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.environ["POSTGRES_DB"],
        query=query,
    )

    return create_engine(url)


def create_table(conn):
    sql = """
    CREATE SCHEMA IF NOT EXISTS analytics;

    CREATE TABLE IF NOT EXISTS analytics.fact_review_sentiment (
        review_id TEXT PRIMARY KEY,
        order_id TEXT,
        review_score SMALLINT,
        review_text TEXT,
        actual_sentiment TEXT NOT NULL,
        predicted_sentiment TEXT NOT NULL,
        prediction_confidence DOUBLE PRECISION,
        loaded_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    );
    """

    with conn.cursor() as cur:
        cur.execute(sql)


def clean_value(value):
    if value is None:
        return None

    value = value.strip()
    return value if value else None


def read_rows(csv_path):
    with csv_path.open(
        "r",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        reader = csv.DictReader(file)

        if not reader.fieldnames:
            raise ValueError("CSV file is empty.")

        missing = [
            col for col in EXPECTED_COLUMNS
            if col not in reader.fieldnames
        ]

        if missing:
            raise ValueError(
                f"Missing CSV columns: {missing}. "
                f"Found: {reader.fieldnames}"
            )

        for row_number, row in enumerate(reader, start=2):
            review_id = clean_value(row["review_id"])

            if not review_id:
                raise ValueError(
                    f"Missing review_id at CSV row {row_number}"
                )

            review_score = clean_value(row["review_score"])
            confidence = clean_value(row["prediction_confidence"])

            try:
                review_score = (
                    int(review_score) if review_score else None
                )
                confidence = (
                    float(confidence) if confidence else None
                )
            except ValueError:
                raise ValueError(
                    f"Invalid numeric value at CSV row {row_number}"
                ) from None

            actual = clean_value(row["actual_sentiment"])
            predicted = clean_value(row["predicted_sentiment"])

            if not actual or not predicted:
                raise ValueError(
                    f"Missing sentiment label at CSV row {row_number}"
                )

            yield (
                review_id,
                clean_value(row["order_id"]),
                review_score,
                clean_value(row["review_text"]),
                actual,
                predicted,
                confidence,
            )


def chunks(rows, size):
    batch = []

    for row in rows:
        batch.append(row)

        if len(batch) >= size:
            yield batch
            batch = []

    if batch:
        yield batch


def load_predictions(conn, csv_path):
    insert_sql = """
        INSERT INTO analytics.fact_review_sentiment (
            review_id,
            order_id,
            review_score,
            review_text,
            actual_sentiment,
            predicted_sentiment,
            prediction_confidence
        )
        VALUES %s
        ON CONFLICT (review_id)
        DO UPDATE SET
            order_id = EXCLUDED.order_id,
            review_score = EXCLUDED.review_score,
            review_text = EXCLUDED.review_text,
            actual_sentiment = EXCLUDED.actual_sentiment,
            predicted_sentiment = EXCLUDED.predicted_sentiment,
            prediction_confidence = EXCLUDED.prediction_confidence,
            loaded_at = CURRENT_TIMESTAMP
        WHERE
            analytics.fact_review_sentiment.order_id
                IS DISTINCT FROM EXCLUDED.order_id
            OR analytics.fact_review_sentiment.review_score
                IS DISTINCT FROM EXCLUDED.review_score
            OR analytics.fact_review_sentiment.review_text
                IS DISTINCT FROM EXCLUDED.review_text
            OR analytics.fact_review_sentiment.actual_sentiment
                IS DISTINCT FROM EXCLUDED.actual_sentiment
            OR analytics.fact_review_sentiment.predicted_sentiment
                IS DISTINCT FROM EXCLUDED.predicted_sentiment
            OR analytics.fact_review_sentiment.prediction_confidence
                IS DISTINCT FROM EXCLUDED.prediction_confidence
        RETURNING 1;
    """

    total_read = 0
    total_changed = 0

    with conn.cursor() as cur:
        for batch in chunks(read_rows(csv_path), CHUNK_SIZE):
            result = execute_values(
                cur,
                insert_sql,
                batch,
                page_size=len(batch),
                fetch=True,
            )

            total_read += len(batch)
            total_changed += len(result)

            log.info(
                "Processed batch: read=%s changed=%s",
                len(batch),
                len(result),
            )

    return total_read, total_changed


def parse_args():
    parser = argparse.ArgumentParser(
        description="Load sentiment predictions into PostgreSQL"
    )

    parser.add_argument(
        "--csv",
        default=str(DEFAULT_CSV),
        help="Path to sentiment predictions CSV",
    )

    parser.add_argument(
        "--env-file",
        default=str(ROOT / ".env"),
        help="Path to PostgreSQL .env file",
    )

    return parser.parse_args()


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    args = parse_args()

    csv_path = Path(args.csv)
    env_file = Path(args.env_file)

    if not csv_path.is_file():
        raise FileNotFoundError(
            f"Predictions CSV not found: {csv_path}"
        )

    if not env_file.is_file():
        raise FileNotFoundError(
            f".env file not found: {env_file}"
        )

    log.info("CSV: %s", csv_path)
    log.info("Environment file: %s", env_file)
    log.info("Target table: %s", TABLE)

    engine = get_engine(env_file)
    raw_conn = engine.raw_connection()

    try:
        create_table(raw_conn)
        total_read, total_changed = load_predictions(
            raw_conn,
            csv_path,
        )
        raw_conn.commit()

        log.info("=" * 50)
        log.info("SENTIMENT LOAD COMPLETED")
        log.info("Rows read: %s", total_read)
        log.info("Rows inserted or updated: %s", total_changed)
        log.info("Unchanged rows: %s", total_read - total_changed)
        log.info("Target: %s", TABLE)
        log.info("=" * 50)

    except Exception:
        raw_conn.rollback()
        log.exception("Sentiment loading failed.")
        raise

    finally:
        raw_conn.close()
        engine.dispose()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log.error("%s", exc)
        sys.exit(1)
