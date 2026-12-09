# Airflow pipeline and the data quality gate

The whole platform runs as one Apache Airflow DAG, `depi_pipeline`. It reads five
sources, loads them into the raw layer, cleans them into the `dwh` warehouse,
matches products across stores, runs the price intelligence step, and finishes
with the data quality gate that can fail the run.

The same flow as a picture: [`docs/architecture.png`](architecture.png).

## Task order

Eleven tasks, all `BashOperator`s. Each one runs a single module from the project
folder mounted at `/opt/airflow/project`:

```
scrape_btech ─> load_btech ─┐
scrape_jumia ─> load_jumia ─┤
extract_api ────────────────┼─> transform_all ─> price_matching ─> price_intelligence ─> quality_checks
load_books ─────────────────┤
load_olist ─────────────────┘
```

| Task | Command | What it produces |
| --- | --- | --- |
| `scrape_btech` | `python -m extract.daily_scrape --site btech` | `data/raw/btech_daily_<date>.csv` (capped, 50 products by default) |
| `scrape_jumia` | `python -m extract.daily_scrape --site jumia` | `data/raw/jumia_daily_<date>.csv`, or nothing when the site refuses |
| `extract_api` | `python -m extract.api_client` | one batch in `raw.api_products` |
| `load_books` | `python -m load.books_loader` | one batch in `raw.scraped_products` |
| `load_olist` | `python -m load.olist_loader` | one batch in the nine `raw.olist_*` tables |
| `load_btech` | `python -m load.btech_loader` | one batch in `raw.scraped_products` (newest dated CSV, else the full CSV) |
| `load_jumia` | `python -m load.jumia_loader` | one batch in `raw.scraped_products` |
| `transform_all` | `python -m transform.run_all` | `dwh.dim_source`, `dwh.dim_product`, `dwh.fact_price_snapshot`, `dwh.rejected_records`, plus the `dwh.product_match` keys for B.TECH and Jumia |
| `price_matching` | `python -m ml.price_matching` | `dwh.product_match_pair` (candidate pairs with a similarity score) |
| `price_intelligence` | `python -m ml.price_intelligence` | `dwh.price_anomaly` (six signals) |
| `quality_checks` | `python -m quality.run_checks --run-id "{{ run_id }}"` | `dwh.dq_check_result`, exit code 1 when an error check fails |

Every command runs through a small helper that starts with `set -euo pipefail`
and `cd /opt/airflow/project`, so a failing step stops the task instead of
continuing with a half-loaded layer.

## Layers and schemas

| Layer | Schema | Created by | Contents |
| --- | --- | --- | --- |
| Raw | `raw` | `sql/01_raw_schema.sql`, `sql/04_raw_olist.sql`, `sql/raw_scraped_03.sql` | `raw.api_products`, `raw.scraped_products`, nine `raw.olist_*` tables. Data is stored untouched, one `batch_id` per load. |
| Staging | `stg` | `sql/05_stg_olist.sql` | Five typed, de-duplicated views on the Olist raw tables. Staging is used for Olist only. |
| Warehouse | `dwh` | `sql/02_clean_schema.sql`, `sql/08_clean_sources.sql`, `sql/09_price_intelligence.sql`, `sql/06_clean_olist.sql`, the Python transforms | Star schema (`dim_source`, `dim_product`, `fact_price_snapshot`, `rejected_records`), the price tables (`product_match`, `product_match_pair`, `price_anomaly`), the quality results (`dq_check_result`) and the reporting views. |

`transform_all` applies the steps in this order: `08_clean_sources.sql`,
`09_price_intelligence.sql`, `transform_products`, `transform_scraped`,
`transform_btech`, `transform_jumia`, `05_stg_olist.sql`, `06_clean_olist.sql`.
A source with no raw batch yet is skipped with a warning, not an error.

Reporting views, all in `dwh`: `v_price_history`, `v_latest_price`,
`v_discount_audit`, `v_price_comparison`, `v_price_variant_gap`,
`v_price_anomaly_summary`, `v_dashboard_kpis`. They read the tables above and
hold no data of their own.

## The five sources

| `source_name` | Source | Task(s) | How it is loaded | Currency |
| --- | --- | --- | --- | --- |
| `olist_csv` | Olist Brazilian e-commerce dataset (Kaggle), 9 CSV files | `load_olist` | Every value stored as TEXT in `raw.olist_*`, then `05_stg_olist.sql` types it and `06_clean_olist.sql` writes `dwh` | BRL |
| `books_to_scrape` | books.toscrape.com catalogue | `load_books` | `data/raw/books_raw.json` stored row by row in `raw.scraped_products` | GBP |
| `dummyjson_api` | DummyJSON public REST API (test data) | `extract_api` | API response pages stored in `raw.api_products` | USD |
| `btech` | B.TECH Egypt product catalogue | `scrape_btech` then `load_btech` | Capped daily scrape to a dated CSV, loader stores every row in `raw.scraped_products` | EGP |
| `jumia` | Jumia Egypt product catalogue | `scrape_jumia` then `load_jumia` | Same path; the site answers automated requests with HTTP 403, so a one-time sample CSV is the fallback | EGP |

The daily scrape is deliberately small: one request at a time with a delay,
50 products per site by default, from a fixed list of categories, so the same
products come back each day and build a price history. It stops with a warning
on HTTP 401/403/429/503 or a challenge page, and writes no file when it gets
zero rows. The loader then re-reads the previous dated file, which is already a
known batch, so a blocked site costs no data and does not break the run.

## Schedule and run settings

| Setting | Value |
| --- | --- |
| DAG id | `depi_pipeline` |
| Schedule | `0 2 * * *`, 02:00 Africa/Cairo |
| Catchup | off, so a missed day is not replayed |
| Concurrent runs | one (`max_active_runs=1`) |
| Run timeout | 2 hours (`dagrun_timeout`) |
| Retries | 1 per task, after 3 minutes |
| Executor | LocalExecutor, metadata in its own Postgres (`depi_airflow_postgres`) |

## The data quality gate

`quality_checks` is the last task and reads the finished warehouse. The rules
live in `src/quality/checks.py`: one read-only SQL query that returns a single
number, plus the range that number must stay inside. `src/quality/run_checks.py`
runs them, stores one row per check per run in `dwh.dq_check_result`, prints the
report, and **exits 1 when an error-level check fails**, which marks the task
failed and turns the DAG run red.

16 checks: 12 `error`, 4 `warn`. `warn` shows in the report and does not fail
the run unless you pass `--fail-on warn`.

| Check | Severity | Fails when |
| --- | --- | --- |
| `raw_sources_loaded` | error | fewer than 5 sources have a raw batch |
| `clean_sources_present` | error | fewer than 5 sources have products in `dwh` |
| `products_per_source` | error | a source ended up with 0 products |
| `snapshots_per_source` | error | a source ended up with 0 price snapshots |
| `unified_view_sources` | error | `dwh.v_price_history` does not return 5 sources |
| `missing_titles` | error | an API or scraped product has an empty title (Olist is excluded, it has no product names) |
| `duplicate_products` | error | one product is stored twice for a source |
| `invalid_prices` | error | price <= 0 or > 1,000,000 |
| `discount_above_price` | error | price after discount is higher than the price |
| `bad_rating_or_stock` | error | rating outside 0-5, or negative stock |
| `currency_mismatch` | error | a source uses the wrong currency (GBP / USD / BRL / EGP) |
| `currency_format` | error | a currency code is not three uppercase letters |
| `rejected_records_recent` | warn | a record was rejected in the last 7 days |
| `stale_sources` | warn | a live source (API, scraping) has no snapshot from the last 7 days |
| `cross_store_matches` | warn | no B.TECH and Jumia product is comparable |
| `products_without_snapshot` | warn | an API or scraped product has no price snapshot |

Read the last run:

```sql
SELECT check_name, severity, observed, expectation, passed, checked_at
FROM dwh.dq_check_result
WHERE run_id = '<airflow run id>'
ORDER BY severity, check_name;
```

Run the same checks outside Airflow, from the repo root with `PYTHONPATH=src`:

```bash
python -m quality.run_checks              # stores results, exits 1 on a failed error check
python -m quality.run_checks --list       # print the rules, no database needed
python -m quality.run_checks --fail-on warn
```

To add a rule, add one `Check(...)` to `CHECKS` in `src/quality/checks.py`. The
query must return one number, with `min_value` and/or `max_value`. No DAG change
is needed.

## Run the stack locally

Two compose files: `docker-compose.yml` runs the warehouse, and
`docker-compose.airflow.yml` runs Airflow on the same Docker network.

1. Create `.env` from `.env.example` and set `POSTGRES_USER`, `POSTGRES_PASSWORD`,
   `POSTGRES_DB` and `POSTGRES_PORT` (5433 in the reference setup, because 5432
   was already taken on that machine). Add `AIRFLOW_UID=50000` so the Airflow
   containers write logs with the normal user id.

2. Start the warehouse. This also creates the network Airflow joins:

   ```bash
   docker compose up -d
   ```

   `sql/01_raw_schema.sql`, `sql/02_clean_schema.sql` and `sql/04_raw_olist.sql`
   run automatically the first time the `postgres_data` volume is created.
   `sql/raw_scraped_03.sql` is not mounted, so apply it once by hand:

   ```bash
   docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < sql/raw_scraped_03.sql
   ```

   Without that table the three scraping loaders have nowhere to write.

3. Put the input files on disk. They are not in git (`data/raw/` is ignored):
   `data/raw/books_raw.json` (output of the books.toscrape.com scraper),
   `data/raw/btech_products_all_categories.csv`,
   `data/raw/Jumia_combined_data.csv` and the nine Olist CSVs in `data/olist/`.
   Only the Olist sample is committed, in `data/sample/olist`. `load_olist`
   reads `data/olist` by default, so to run the DAG without the full Kaggle
   files, copy the sample there:

   ```bash
   mkdir -p data/olist && cp data/sample/olist/*.csv data/olist/
   ```

4. Build and start Airflow:

   ```bash
   docker compose -f docker-compose.airflow.yml build
   docker compose -f docker-compose.airflow.yml up -d
   docker compose -f docker-compose.airflow.yml ps
   ```

   Expected: `depi_airflow_postgres`, `depi_airflow_apiserver`,
   `depi_airflow_scheduler` and `depi_airflow_dagprocessor` running, and
   `depi_airflow_init` exited with code 0. The image is built from
   `airflow/Dockerfile` (Airflow 3.4.0 on Python 3.12) plus
   `airflow/requirements-airflow.txt` (`psycopg2-binary`, `requests`,
   `python-dotenv`, `beautifulsoup4`). Adding a Python library means a rebuild,
   not just a restart.

5. Open <http://localhost:8080> (bound to 127.0.0.1 only) and sign in with
   `admin` / `admin`, or change it with `_AIRFLOW_WWW_USER_USERNAME` and
   `_AIRFLOW_WWW_USER_PASSWORD` in `.env`. The DAG arrives paused; unpause
   `depi_pipeline` and trigger it, or use the CLI:

   ```bash
   docker compose -f docker-compose.airflow.yml run --rm airflow-cli airflow dags unpause depi_pipeline
   docker compose -f docker-compose.airflow.yml run --rm airflow-cli airflow dags trigger depi_pipeline
   ```

Inside the Airflow containers the warehouse is reached as `postgres:5432` on the
shared network `ecommerce-data-platform_default`. The host-side values in `.env`
(localhost, port 5433) are for running the scripts on the host and are
overridden in `docker-compose.airflow.yml`.

After a run, check the clean layer from the host (the script imports `src`, so
`PYTHONPATH` must point at it):

```bash
PYTHONPATH=src python scripts/verify_clean.py
```

## Re-running: batch ids

Every source derives its `batch_id` from the data it just read: the API response,
`books_raw.json`, the B.TECH and Jumia CSV content, the Olist CSVs. A run with
unchanged input inserts nothing new; the dimension rows are upserted and the
existing snapshots are skipped. A retried task is safe for the same reason.

The daily scrape is the one source that changes every day: a new dated file means
a new batch, so each product gains one price snapshot per day and the price
history builds up. The B.TECH and Jumia transforms also fill `dwh.product_match`,
which `price_matching` then scores.

## Troubleshooting

**`network ecommerce-data-platform_default declared as external, but could not be found`.**
Run `docker compose up -d` first so the application project creates its network.
If `docker network ls` shows a different name, put it in `.env` as
`APP_NETWORK=<name>`.

**The pipeline tasks cannot reach Postgres.** The containers look for
`postgres:5432` on the shared network. Check `docker compose ps` shows
`ecommerce_postgres` running.

**Port 8080 is already used.** Add `AIRFLOW_PORT=8081` to `.env` and run
`docker compose -f docker-compose.airflow.yml up -d` again.

**A task says `ModuleNotFoundError: extract`.** `PYTHONPATH` must be
`/opt/airflow/project/src`; it is set in `docker-compose.airflow.yml`. Recreate
the containers after changing it.

**The image build fails on the constraints file.** `airflow/Dockerfile` installs
the extra libraries against Airflow's official constraints file and needs
internet. Without it, drop the `--constraint` line.

**Nothing happens at 02:00.** The DAG is paused by default. Unpause it once.

**Stop everything** (keeps the metadata database and logs):
`docker compose -f docker-compose.airflow.yml down`, then `docker compose down`.
Add `-v` to also delete the volumes.
