"""Run the clean layer for all five sources, in order.

1. sql/08_clean_sources.sql      (register the sources + unified view)
2. sql/09_price_intelligence.sql (product_match / price_anomaly tables + views)
3. API       -> transform_products  (latest batch)
4. Scraping  -> transform_scraped   (books.toscrape, latest batch)
5. B.TECH    -> transform_btech     (latest batch, one row per product)
6. Jumia     -> transform_jumia     (latest batch)
7. Olist     -> sql/05_stg_olist.sql then sql/06_clean_olist.sql

A source with no raw data yet is skipped with a warning, not an error.
Every step is idempotent, so the whole script can be re-run.
"""

import logging
from pathlib import Path

from extract.api_client import get_engine
from transform import transform_btech, transform_jumia, transform_products, transform_scraped

SQL_DIR = Path(__file__).resolve().parents[2] / "sql"
log = logging.getLogger("run_all")


def run_sql_file(engine, name):
    sql = (SQL_DIR / name).read_text(encoding="utf-8")
    raw = engine.raw_connection()
    try:
        with raw.cursor() as cur:
            cur.execute(sql)
        raw.commit()
    finally:
        raw.close()
    log.info("applied %s", name)

def run_python_source(engine, module, label):
    with engine.begin() as conn:
        batch_id = module.latest_batch_id(conn)
        if batch_id is None:
            log.warning("%s: no raw batch yet, skipped", label)
            return None
        result = module.transform_batch(conn, batch_id)
    log.info("%s: %s", label, result)
    return result


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    engine = get_engine()
    try:
        run_sql_file(engine, "08_clean_sources.sql")
        run_sql_file(engine, "09_price_intelligence.sql")
        run_python_source(engine, transform_products, "api")
        run_python_source(engine, transform_scraped, "scraping")
        run_python_source(engine, transform_btech, "btech")
        run_python_source(engine, transform_jumia, "jumia")
        run_sql_file(engine, "05_stg_olist.sql")
        run_sql_file(engine, "06_clean_olist.sql")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
