"""Daily capped scrape of B.TECH and Jumia into dated raw CSV files.

Writes data/raw/btech_daily_YYYY-MM-DD.csv or data/raw/jumia_daily_YYYY-MM-DD.csv
(the date is Cairo time). The matching loader reads the newest dated file, so
every day becomes a new batch and the warehouse gets one new price snapshot per
product per day. Scraping the same categories every day is on purpose: the same
products come back and their price history builds up.

Safeguards:
- One request at a time with a random delay between requests.
- A fixed daily cap per site (default 50 products), taken from the first page
  of a few fixed categories. The whole catalog is never pulled.
- Auto-stop: HTTP 401/403/429/503, a Cloudflare "Just a moment" challenge page,
  or a page that repeats the previous page's products stops the scrape at once
  with a WARNING. Whatever was collected is still saved.
- If a site gives zero rows, no file is written (a block never lands in the raw
  layer as an empty batch) and the exit code stays 0 so the rest of the daily
  DAG keeps running with the sources that did work.

Usage: python -m extract.daily_scrape --site btech
       python -m extract.daily_scrape --site jumia --limit 30 --delay 5
"""

from __future__ import annotations

import argparse
import csv
import logging
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parents[2]
OUTPUT_DIR = ROOT / "data" / "raw"
CAIRO = ZoneInfo("Africa/Cairo")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BLOCKED_STATUSES = {401, 403, 429, 503}

# --- B.TECH: the same public guest API the storefront's own browser calls ---
BTECH_GUEST_URL = "https://gateway.btechlabs.io/cypher/api/v1/guest/"
BTECH_SEARCH_URL = (
    "https://retail-online-prod.btech.com/api/v1/green/discovery/api/v1/products/search"
)
BTECH_CATEGORIES = ["smartphones", "laptops", "tablets", "televisions", "headphones"]
BTECH_PAGE_SIZE = 20
BTECH_COLUMNS = ["title", "current_price", "old_price", "discount", "url", "category"]

# --- Jumia: the public catalog search pages ---
JUMIA_SEARCHES = [("smartphone", "Smartphones"), ("headphones", "Headphones")]
JUMIA_PAGE_URL = "https://www.jumia.com.eg/catalog/?q={query}&page={page}"
JUMIA_MAX_PAGES = 3
JUMIA_COLUMNS = [
    "platform",
    "category",
    "product_description",
    "product_price",
    "product_rate",
    "product_number_reviews",
    "product_url",
    "product_brand",
    "product_discount",
    "product_storage",
    "product_ram",
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("daily_scrape")


def pause(delay: float) -> None:
    time.sleep(random.uniform(delay * 0.7, delay * 1.3))


def btech_guest_token(session: requests.Session) -> str | None:
    """Anonymous guest session, the same one any browser visitor gets."""
    response = session.post(BTECH_GUEST_URL, json={}, timeout=30)
    if response.status_code in BLOCKED_STATUSES:
        log.warning("B.TECH guest session refused (HTTP %s), stopping", response.status_code)
        return None
    response.raise_for_status()
    return response.json()["jwt_token"]


def btech_row(item: dict) -> dict | None:
    price = item.get("price") or {}
    final = price.get("final_price")
    base = price.get("base_price")
    slug = item.get("slug")
    offer = item.get("offer_id")
    name = (item.get("name") or "").strip()
    if not (final and slug and offer and name):
        return None

    old_price, discount = "", ""
    if base and base > final:
        old_price = price.get("base_price_formatted") or str(base)
        discount = f"{round((1 - final / base) * 100)}%"

    cats = item.get("categories") or {}
    category = " > ".join(
        level["name"]
        for level in (cats.get("l1"), cats.get("l2"), cats.get("l3"))
        if level and level.get("name")
    )

    return {
        "title": name,
        "current_price": price.get("final_price_formatted") or str(final),
        "old_price": old_price,
        "discount": discount,
        "url": f"https://btech.com/en/p/{slug}?offering_id={offer}",
        "category": category,
    }


def scrape_btech(limit: int, delay: float) -> list[dict]:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Origin": "https://btech.com",
            "Referer": "https://btech.com/",
            "X-Platform": "web",
        }
    )
    token = btech_guest_token(session)
    if token is None:
        return []
    session.headers.update({"Authorization": f"Bearer {token}"})

    per_category = max(1, limit // len(BTECH_CATEGORIES))
    rows: list[dict] = []
    seen_urls: set[str] = set()

    for slug in BTECH_CATEGORIES:
        if len(rows) >= limit:
            break
        collected = 0
        previous_offers: set[str] | None = None
        page = 1
        while collected < per_category and len(rows) < limit:
            payload = {
                "page": page,
                "page_size": BTECH_PAGE_SIZE,
                "filters": {"categories": [slug]},
            }
            response = session.post(BTECH_SEARCH_URL, json=payload, timeout=30)
            if response.status_code in BLOCKED_STATUSES:
                log.warning(
                    "B.TECH refused with HTTP %s on category %s page %s, stopping the site",
                    response.status_code,
                    slug,
                    page,
                )
                return rows
            response.raise_for_status()
            data = response.json()
            items = data.get("items") or []
            if not items:
                break

            offers = {str(item.get("offer_id")) for item in items}
            if previous_offers is not None and offers == previous_offers:
                log.warning(
                    "B.TECH page %s of %s repeated the previous page, stopping the category",
                    page,
                    slug,
                )
                break
            previous_offers = offers

            for item in items:
                row = btech_row(item)
                if row is None or row["url"] in seen_urls:
                    continue
                seen_urls.add(row["url"])
                rows.append(row)
                collected += 1
                if collected >= per_category or len(rows) >= limit:
                    break
            log.info("btech %s page %s: %s rows so far", slug, page, len(rows))
            page += 1
            pause(delay)
    return rows


def jumia_articles(soup):
    return soup.find_all(
        "article",
        class_=lambda value: value
        and ("prd" in value.split() or "c-prd" in value.split()),
    )


def jumia_row(article, category: str) -> dict | None:
    name_tag = article.find("h3", {"class": "name"})
    price_tag = article.find("div", {"class": "prc"})
    link_tag = article.find("a", class_="core")
    if not (name_tag and price_tag and link_tag and link_tag.get("href")):
        return None
    description = name_tag.text.strip()
    price = price_tag.text.replace("EGP ", "").strip()

    rate_tag = article.find("div", {"class": "stars _s"})
    reviews_tag = article.find("div", {"class": "rev"})
    discount_tag = article.find("div", {"class": "bdg _dsct _sm"})

    ram_match = re.search(r"(\d+)\s*GB\s*RAM", description, re.IGNORECASE)
    ram = ram_match.group(1) + "GB" if ram_match else None
    gb_matches = re.findall(r"(\d+)\s*GB(?!\s*RAM)", description, re.IGNORECASE)
    storage = gb_matches[-1] + "GB" if gb_matches else None

    reviews_match = re.search(r"\((\d[\d,]*)\)", reviews_tag.text) if reviews_tag else None

    return {
        "platform": "Jumia",
        "category": category,
        "product_description": description,
        "product_price": price,
        "product_rate": rate_tag.text.split()[0] if rate_tag else None,
        "product_number_reviews": reviews_match.group(1) if reviews_match else None,
        "product_url": "https://www.jumia.com.eg" + link_tag["href"],
        "product_brand": description.split()[0] if description else None,
        "product_discount": discount_tag.text if discount_tag else "0",
        "product_storage": storage,
        "product_ram": ram,
    }


def scrape_jumia(limit: int, delay: float) -> list[dict]:
    from bs4 import BeautifulSoup  # imported here so the btech path never needs bs4

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )

    per_search = max(1, limit // len(JUMIA_SEARCHES))
    rows: list[dict] = []
    seen_urls: set[str] = set()

    for query, category in JUMIA_SEARCHES:
        if len(rows) >= limit:
            break
        collected = 0
        previous_urls: set[str] | None = None
        page = 1
        while collected < per_search and len(rows) < limit and page <= JUMIA_MAX_PAGES:
            response = session.get(
                JUMIA_PAGE_URL.format(query=query, page=page), timeout=30
            )
            if response.status_code in BLOCKED_STATUSES:
                log.warning(
                    "Jumia refused with HTTP %s on %s page %s (anti-bot block), stopping the site",
                    response.status_code,
                    query,
                    page,
                )
                return rows
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            if "Just a moment" in response.text[:2000]:
                log.warning("Jumia showed a Cloudflare challenge page, stopping the site")
                return rows

            articles = jumia_articles(soup)
            if not articles:
                break
            urls = {
                (a.find("a", class_="core") or {}).get("href", "")
                for a in articles
            }
            if previous_urls is not None and urls == previous_urls:
                log.warning(
                    "Jumia page %s of %s repeated the previous page, stopping the search",
                    page,
                    query,
                )
                break
            previous_urls = urls

            for article in articles:
                row = jumia_row(article, category)
                if row is None or row["product_url"] in seen_urls:
                    continue
                seen_urls.add(row["product_url"])
                rows.append(row)
                collected += 1
                if collected >= per_search or len(rows) >= limit:
                    break
            log.info("jumia %s page %s: %s rows so far", query, page, len(rows))
            page += 1
            pause(delay)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily capped scrape of one site.")
    parser.add_argument("--site", choices=["btech", "jumia"], required=True)
    parser.add_argument("--limit", type=int, default=50, help="max products for this run")
    parser.add_argument("--delay", type=float, default=3.0, help="base seconds between requests")
    args = parser.parse_args()

    if args.site == "btech":
        rows = scrape_btech(args.limit, args.delay)
        columns = BTECH_COLUMNS
        filename = f"btech_daily_{datetime.now(CAIRO):%Y-%m-%d}.csv"
    else:
        rows = scrape_jumia(args.limit, args.delay)
        columns = JUMIA_COLUMNS
        filename = f"jumia_daily_{datetime.now(CAIRO):%Y-%m-%d}.csv"

    if not rows:
        log.warning(
            "%s gave zero rows (blocked or changed); no file written, keeping yesterday's data",
            args.site,
        )
        return

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    output = OUTPUT_DIR / filename
    with output.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    log.info("saved %s rows to %s", len(rows), output)


if __name__ == "__main__":
    sys.exit(main())
