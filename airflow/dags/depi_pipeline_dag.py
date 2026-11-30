"""DEPI pipeline DAG: scrape -> extract/load -> raw -> clean -> matching -> price
intelligence -> data quality, every day at 02:00 Cairo.

The DAG does not import project code. Every task is a shell command that runs one
module from the project folder mounted at /opt/airflow/project, using the
container's Python (the Windows .venv is not used inside Docker).

Batch ids: every source derives its batch id from the data it just read (the API
response, data/raw/books_raw.json, the B.TECH / Jumia CSVs, the Olist CSVs), so
a run with unchanged input stores nothing twice. PIPELINE_BATCH_ID still
overrides all of them when it is set.

Daily scrape: scrape_btech and scrape_jumia pull a small fixed number of
products per site per day (src/extract/daily_scrape.py, default 50) into dated
files under data/raw/. The matching loader reads the newest dated file, so every
day is a new batch and each product gets a new daily price snapshot. The scraper
stops with a WARNING when a site refuses (HTTP 401/403/429/503 or a challenge
page); a fully blocked site writes no file, the loader then re-reads the last
file, and the rest of the pipeline keeps running.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG

DAG_ID = "depi_pipeline"
SCHEDULE = "0 2 * * *"
PROJECT_DIR = "/opt/airflow/project"
CAIRO = ZoneInfo("Africa/Cairo")


def run(*commands: str) -> str:
    """Shell command that runs from the project root and stops on the first error."""
    body = "\n".join(commands)
    return f"set -euo pipefail\ncd {PROJECT_DIR}\n{body}"


with DAG(
    dag_id=DAG_ID,
    description="E-commerce price platform: scrape -> raw -> clean -> price intelligence -> data quality (5 sources)",
    schedule=SCHEDULE,
    start_date=datetime(2026, 11, 1, tzinfo=CAIRO),
    catchup=False,
    max_active_runs=1,
    dagrun_timeout=timedelta(hours=2),
    default_args={
        "depends_on_past": False,
        "retries": 1,
        "retry_delay": timedelta(minutes=3),
    },
    tags=["depi", "ecommerce", "pipeline"],
    doc_md=__doc__,
) as dag:

    # 0) Daily capped scrape: a fixed number of products per site into dated
    #    raw CSVs. Stops politely on blocks; never pulls the whole catalog.
    scrape_btech = BashOperator(
        task_id="scrape_btech",
        bash_command=run("python -m extract.daily_scrape --site btech"),
        append_env=True,
    )

    scrape_jumia = BashOperator(
        task_id="scrape_jumia",
        bash_command=run("python -m extract.daily_scrape --site jumia"),
        append_env=True,
    )

    # 1) Extract: five sources in parallel, each into its own raw table.
    extract_api = BashOperator(
        task_id="extract_api",
        bash_command=run("python -m extract.api_client"),
        append_env=True,
    )

    load_books = BashOperator(
        task_id="load_books",
        bash_command=run("python -m load.books_loader"),
        append_env=True,
    )

    load_olist = BashOperator(
        task_id="load_olist",
        bash_command=run("python -m load.olist_loader"),
        append_env=True,
    )

    load_btech = BashOperator(
        task_id="load_btech",
        bash_command=run("python -m load.btech_loader"),
        append_env=True,
    )

    load_jumia = BashOperator(
        task_id="load_jumia",
        bash_command=run("python -m load.jumia_loader"),
        append_env=True,
    )

    # 2) Transform: the same steps as `python src/transform/run_all.py`.
    transform_all = BashOperator(
        task_id="transform_all",
        bash_command=run("python -m transform.run_all"),
        append_env=True,
    )

    # 3) Cross-store matching: brand + model blocks, TF-IDF cosine to confirm.
    price_matching = BashOperator(
        task_id="price_matching",
        bash_command=run("python -m ml.price_matching"),
        append_env=True,
    )

    # 4) Price Intelligence: fake-discount rules + Isolation Forest.
    price_intelligence = BashOperator(
        task_id="price_intelligence",
        bash_command=run("python -m ml.price_intelligence"),
        append_env=True,
    )

    # 5) Quality gate: fails the run when an error-level check fails.
    quality_checks = BashOperator(
        task_id="quality_checks",
        bash_command=run('python -m quality.run_checks --run-id "{{ run_id }}"'),
        append_env=True,
    )

    scrape_btech >> load_btech
    scrape_jumia >> load_jumia
    [extract_api, load_books, load_olist, load_btech, load_jumia] >> transform_all
    transform_all >> price_matching >> price_intelligence >> quality_checks
