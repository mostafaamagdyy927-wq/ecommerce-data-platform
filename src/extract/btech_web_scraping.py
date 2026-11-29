"""B.TECH Egypt scraper (fixed pagination).

Why the old script returned page 1 every time: ?page=N on the category URL is
ignored by the site. The server-rendered HTML always contains page 1 only. The
browser loads the next pages from the site's own product search API, which this
script calls the same way the website does (anonymous guest session, no login).

Flow:
  1. Read robots.txt (abort a category if its path is disallowed).
  2. Read the sitemap, keep English category URLs. By default only LEAF
     categories are scraped, because parent categories contain the same
     products again (use --all-categories to include parents).
  3. For each category: POST /products/search with page=1..total_pages.
  4. If a page returns the same products as the previous page -> stop that
     category and print a WARNING. Empty page -> stop normally.
  5. Write the same CSV columns the loader expects:
     title,current_price,old_price,discount,url,category

Polite by default: one request at a time, DELAY seconds between requests.

Usage:
  python btech_web_scraping.py                      # full run
  python btech_web_scraping.py --max-categories 3 --max-pages 3 --output sample.csv
"""
import argparse
import csv
import re
import sys
import time
import urllib.robotparser

import requests

BASE_URL = "https://btech.com"
SITEMAP_URL = f"{BASE_URL}/sitemap.xml"
GATEWAY_URL = "https://gateway.btechlabs.io"
SEARCH_URL = "https://retail-online-prod.btech.com/api/v1/green/discovery/api/v1/products/search"
OUTPUT_CSV = "btech_products_all_categories.csv"
PAGE_SIZE = 20
DELAY = 1.0
TIMEOUT = 40
RETRIES = 3
USER_AGENT = "Mozilla/5.0 (compatible; DEPI-student-project-scraper/1.0)"

CSV_COLUMNS = ["title", "current_price", "old_price", "discount", "url", "category"]


class Client:
    def __init__(self, delay):
        self.delay = delay
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": USER_AGENT, "X-Platform": "web"})
        self.jwt = None
        self.last = 0.0

    def _wait(self):
        gap = time.time() - self.last
        if gap < self.delay:
            time.sleep(self.delay - gap)
        self.last = time.time()

    def login_guest(self):
        self._wait()
        r = self.http.post(f"{GATEWAY_URL}/cypher/api/v1/guest/", timeout=TIMEOUT)
        r.raise_for_status()
        self.jwt = r.json()["jwt_token"]

    def search(self, category_slug, page):
        body = {
            "page": page,
            "page_size": PAGE_SIZE,
            "filters": {"categories": category_slug, "in_stock": True},
        }
        last_error = None
        for attempt in range(1, RETRIES + 1):
            if not self.jwt:
                self.login_guest()
            self._wait()
            try:
                r = self.http.post(
                    SEARCH_URL,
                    json=body,
                    headers={"Authorization": f"Bearer {self.jwt}", "Accept-Language": "en"},
                    timeout=TIMEOUT,
                )
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (401, 403):
                    self.jwt = None  # token expired, get a new guest token
                last_error = f"HTTP {r.status_code}"
            except requests.RequestException as exc:
                last_error = str(exc)
            time.sleep(2 * attempt)
        raise RuntimeError(f"{category_slug} page {page}: {last_error}")


def get_category_urls(all_categories):
    text = requests.get(SITEMAP_URL, headers={"User-Agent": USER_AGENT}, timeout=120).text
    urls = sorted(set(u.rstrip("/") for u in re.findall(r"https://btech\.com/en/c/[^<\"\s]+", text)))
    if all_categories:
        return urls
    prefixes = {u.rsplit("/", 1)[0] for u in urls}
    return [u for u in urls if u not in prefixes]  # leaf = nobody has it as parent


def category_name_from_url(url):
    slugs = url.split("/c/", 1)[1].split("/")
    return " > ".join(s.replace("-", " ").title() for s in slugs)


def product_row(item, category_name):
    price = item.get("price") or {}
    current = price.get("final_price") or price.get("final_without_coupon") or 0
    old = price.get("base_price") or price.get("final_without_coupon") or current
    discount = 0
    if isinstance(current, (int, float)) and isinstance(old, (int, float)) and old > current and old:
        discount = round((1 - current / old) * 100)
    slug = item.get("slug") or item.get("variant_id") or item.get("product_id") or ""
    offer_id = item.get("offer_id") or item.get("offering_id") or ""
    url = f"{BASE_URL}/en/p/{slug}"
    if offer_id:
        url = f"{url}?offering_id={offer_id}"
    return {
        "title": item.get("name") or "",
        "current_price": current,
        "old_price": old,
        "discount": f"{discount}%",
        "url": url,
        "category": category_name,
    }


def item_key(item):
    return item.get("offer_id") or item.get("variant_id") or item.get("slug")


def scrape_category(client, url, max_pages, writer):
    slug = url.rstrip("/").split("/")[-1]
    name = category_name_from_url(url)
    prev_keys = None
    seen = set()
    rows = 0
    page = 1
    total_pages = None
    while True:
        data = client.search(slug, page)
        items = data.get("items") or []
        total_pages = data.get("total_pages", total_pages)
        if not items:
            break
        keys = [item_key(i) for i in items]
        if prev_keys is not None and set(keys) == prev_keys:
            print(f"  WARNING: page {page} repeats page {page - 1} for '{slug}'. Stopping this category.")
            break
        new_items = [i for i in items if item_key(i) not in seen]
        seen.update(keys)
        for item in new_items:
            writer.writerow(product_row(item, name))
        rows += len(new_items)
        prev_keys = set(keys)
        if (total_pages and page >= total_pages) or (max_pages and page >= max_pages):
            break
        page += 1
    return rows, page, data.get("total_items")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=OUTPUT_CSV)
    ap.add_argument("--max-categories", type=int, default=0, help="0 = all")
    ap.add_argument("--max-pages", type=int, default=0, help="per category, 0 = all")
    ap.add_argument("--delay", type=float, default=DELAY, help="seconds between requests")
    ap.add_argument("--all-categories", action="store_true", help="include parent categories (duplicates)")
    args = ap.parse_args()

    robots = urllib.robotparser.RobotFileParser()
    resp = requests.get(f"{BASE_URL}/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
    robots.parse(resp.text.splitlines() if resp.status_code == 200 else [])

    urls = get_category_urls(args.all_categories)
    urls = [u for u in urls if robots.can_fetch(USER_AGENT, u)]
    if args.max_categories:
        urls = urls[: args.max_categories]
    print(f"Categories to scrape: {len(urls)} (delay {args.delay}s)")

    client = Client(args.delay)
    total = 0
    with open(args.output, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for idx, url in enumerate(urls, 1):
            try:
                rows, pages, expected = scrape_category(client, url, args.max_pages, writer)
            except Exception as exc:
                print(f"[{idx}/{len(urls)}] FAILED {url}: {exc}")
                continue
            f.flush()
            total += rows
            print(f"[{idx}/{len(urls)}] {url.split('/c/')[1]}: {rows} rows, {pages} pages (site says {expected} items)")
    print(f"Done. Rows written: {total} -> {args.output}")


if __name__ == "__main__":
    sys.exit(main())
