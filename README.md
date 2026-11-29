# E-Commerce Data Platform with Price Intelligence

End-to-end Data Engineering platform that collects e-commerce data from
multiple sources, validates and transforms it, loads it into a PostgreSQL
data warehouse, and adds price analysis (cross-store matching, discount
audit, anomaly detection) that a dashboard reads.

> DEPI Graduation Project: Data Engineer Track (Cohort 5)

## Problem
Product and price data comes from different sources (CSV files, APIs, web
catalogs). It has duplicates, missing values, different currencies and
inconsistent titles, so analysts have no reliable dataset for price analysis.

## Objective
Build an automated pipeline that extracts data from multiple sources, keeps it
raw, cleans and validates it, stores it in a warehouse, and produces price
intelligence for a dashboard.

## Architecture
Sources -> Raw -> Clean (transform) -> Warehouse (dwh) -> Price Intelligence -> Dashboard

Everything is orchestrated by one Apache Airflow DAG (`depi_pipeline`):

1. `extract_api`, `load_books`, `load_olist`, `scrape_btech` -> `load_btech`, `scrape_jumia` -> `load_jumia`
2. `transform_all` (clean layer and warehouse)
3. `price_matching` (cross-store product matching)
4. `price_intelligence` (discount audit and anomaly detection)
5. `quality_checks` (16 checks, the run fails on any error)

This is an ELT design: data is loaded raw first and cleaned afterwards, so
the original records are always kept.

## Sources
| Source | Type | Currency |
| --- | --- | --- |
| Olist | Historical orders CSV (category and price, no product titles) | BRL |
| Books to Scrape | Practice web catalog | GBP |
| DummyJSON | Public REST API | USD |
| B.TECH | Egyptian retailer catalog | EGP |
| Jumia | Egyptian marketplace, captured once as a sample | EGP |

## Price Intelligence
- Cross-store matching: brand, model and variant rules plus TF-IDF title
  similarity. The pairs are candidates with a similarity score, not verified.
- Discount audit: compares the claimed discount with the reference price and
  with the price history.
- Anomaly detection: category price statistics and an Isolation Forest.

Open work: measuring the matching accuracy on a hand-labeled sample.

## Data Quality
`python -m quality.run_checks` runs 16 checks (sources loaded, no missing
titles, no duplicates, valid prices, correct currency, data freshness,
cross-store matches). The DAG runs it as its last task.

## Tests
```bash
python -m pytest
```
Unit tests cover the matching rules, the B.TECH and Jumia transforms, price
matching, price intelligence and the DAG structure. They need no database.

## Tech Stack
Python, Pandas, PostgreSQL, Apache Airflow, Docker, scikit-learn, Power BI

## Data Collection and Limits
This is an academic project. Volumes are small: B.TECH collects a capped
batch per day (50 products by default, with delays between requests and an
automatic stop on 429 or blocks). Jumia refused automated access (HTTP 403),
so it uses a one-time sample and the pipeline does not try to bypass it.
The B.TECH terms of use restrict automated data collection, so the raw data
files are not published in this repository. Source websites are credited and
no personal data is collected.

## Run locally
1. Start the warehouse: `docker compose up -d`
2. Start Airflow: `docker compose -f docker-compose.airflow.yml up -d`
3. Open Airflow at http://localhost:8080 and trigger `depi_pipeline`

## Project Structure
- `src/extract`: API client and daily scraper
- `src/load`: raw loaders for every source
- `src/transform`: cleaning, matching rules and warehouse load
- `src/ml`: price matching and price intelligence
- `src/quality`: data quality checks
- `airflow/dags`: the pipeline DAG
- `tests`: unit tests
- `docs`, `dashboard`: Power BI plan and notes
