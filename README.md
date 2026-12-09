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

![Pipeline architecture: five sources feed the raw layer, transform_all cleans and loads the dwh warehouse, price matching and price intelligence build the marts, and the Power BI dashboard reads them. The whole flow runs as one Airflow DAG.](docs/architecture.jpeg)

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

Matching accuracy was measured on a hand-labelled sample, see Evaluation below.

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
- `docs`: Airflow notes, ERD, architecture diagram and the SRS; `api`: placeholder, no service is committed; `dashboard`: the Power BI report, `overview.pbix`, reading the `dwh` views

## Documentation

- [Architecture diagram](docs/architecture.jpeg)
- [Project infographic](docs/infografic.jpeg)
- [Airflow pipeline and the data quality gate](docs/airflow.md)
- [Data warehouse ERD](docs/erd.md)
- [Software Requirements Specification](docs/SRS%20ecommerce-data-platform.pdf)

## Evaluation

Both ML components were measured on hand-labelled samples. The labels are
manual judgements made from product titles and prices, not ground truth from
the stores.

### Product matching (src/ml/evaluate_matching.py)

The matcher is conservative by design: a wrong match is worse than a missing
one. It is high-precision, and recall was not measured.

* 31 candidate pairs were reviewed by hand.
* Of the pairs the matcher compared (same variant: storage, RAM), 11 of 11
  were correct.
* 4 blocked pairs were truly the same product. The cause was variant formats
  the parser did not read ("256G/8GB", "8ram", "6 RAM", "4g-ram-64gb"). The
  parser was fixed and covered by tests.

### Price anomaly detection (src/ml/evaluate_anomalies.py)

10 flags per signal were sampled and labelled (1 = the flag is justified).

| Signal               | Justified | Note                                         |
|----------------------|-----------|----------------------------------------------|
| extreme_claim        | 9 / 10    | Jumia and B.TECH discounts                   |
| fake_discount        | 10 / 10   | dummyjson data, short price history          |
| price_outlier        | 1 / 10    | almost all on Olist, categories are broad    |
| statistical_outlier  | 0 / 10    | Isolation Forest on Olist                    |

Limits:

* The sample is 10 per signal, not proportional to how often each signal fires.
  Do not read the average as one overall precision.
* Olist has no product titles and no price history, so an expensive item in a
  broad category is an unusual price, not a wrong one.
* price_outlier and statistical_outlier on Olist are therefore reported as
  `info`, not `warn`.
* price_outlier on Jumia and statistical_outlier on Jumia, B.TECH and
  Books to Scrape were not evaluated.
