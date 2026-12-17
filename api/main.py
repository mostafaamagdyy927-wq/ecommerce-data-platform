"""
FastAPI backend for the DEPI price-intelligence dashboard.

Every number the frontend shows comes from Postgres at request time.
Nothing is baked into the page.

Run:
    pip install -r requirements.txt
    uvicorn main:app --reload --port 8000
Docs:
    http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

# psycopg2 is faster, but it needs a prebuilt wheel for your Python version.
# pg8000 is pure Python, so it always installs. Whichever is present wins.
try:
    import psycopg2
    import psycopg2.extras
    DRIVER = "psycopg2"
except ImportError:
    psycopg2 = None
    import pg8000.dbapi as pg8000_dbapi
    DRIVER = "pg8000"
from fastapi.middleware.cors import CORSMiddleware


# --------------------------------------------------------------------------
# config: reuse the project's own .env, so there is nothing extra to set
# --------------------------------------------------------------------------
def load_env() -> None:
    here = Path(__file__).resolve()
    for candidate in (Path.cwd() / ".env", here.parent / ".env", here.parent.parent / ".env"):
        if not candidate.is_file():
            continue
        for raw in candidate.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env()

DB = {
    "host": os.getenv("DB_HOST", "127.0.0.1"),
    "port": os.getenv("DB_PORT") or os.getenv("POSTGRES_PORT", "5432"),
    "dbname": os.getenv("DB_NAME") or os.getenv("POSTGRES_DB", "ecommerce_dw"),
    "user": os.getenv("DB_USER") or os.getenv("POSTGRES_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD") or os.getenv("POSTGRES_PASSWORD", ""),
}

app = FastAPI(title="DEPI Price Intelligence API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)


# --------------------------------------------------------------------------
# database helpers
# --------------------------------------------------------------------------
def _connect():
    """Open one connection with whichever driver is installed."""
    if psycopg2 is not None:
        return psycopg2.connect(
            host=DB["host"],
            port=DB["port"],
            dbname=DB["dbname"],
            user=DB["user"],
            password=DB["password"],
            connect_timeout=5,
        )
    return pg8000_dbapi.connect(
        host=DB["host"],
        port=int(DB["port"]),
        database=DB["dbname"],
        user=DB["user"],
        password=DB["password"],
    )


def query(sql: str, params: tuple = ()) -> list:
    """Run one read-only statement and return rows as dicts."""
    try:
        conn = _connect()
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="قاعدة البيانات مش متاحة: " + str(exc).strip(),
        ) from exc
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]
        cur.close()
        return rows
    finally:
        conn.close()


def table_columns(schema: str, table: str) -> dict[str, str]:
    rows = query(
        """
        SELECT column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        """,
        (schema, table),
    )
    return {r["column_name"]: r["data_type"] for r in rows}


def first_present(columns: dict[str, str], names: list[str]) -> str | None:
    for name in names:
        if name in columns:
            return name
    return None


# --------------------------------------------------------------------------
# endpoints
# --------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def dashboard():
    """Serve the dashboard page itself, so the page and the API share one origin."""
    here = Path(__file__).resolve().parent
    for candidate in (here.parent / "dashboard" / "dashboard-react.html",
                      here / "dashboard-react.html"):
        if candidate.is_file():
            return FileResponse(candidate)
    return {
        "detail": "dashboard-react.html not found. Put it in <repo>/dashboard/ next to the api folder."
    }


@app.get("/api/health")
def health() -> dict:
    rows = query("SELECT current_database() AS db, now() AS at")
    return {"ok": True, "driver": DRIVER, **rows[0]}


@app.get("/api/kpis")
def kpis() -> dict:
    rows = query(
        """
        SELECT products, price_snapshots, sources, flagged_products, comparable_pairs
        FROM dwh.v_dashboard_kpis
        """
    )
    return rows[0] if rows else {}


@app.get("/api/sources")
def sources() -> list[dict]:
    return query(
        """
        SELECT source_name AS source,
               count(DISTINCT product_key) AS products
        FROM dwh.v_latest_price
        GROUP BY source_name
        ORDER BY products DESC
        """
    )


@app.get("/api/verdicts")
def verdicts() -> dict:
    """Discount claims grouped by verdict, plus how many prices claimed nothing."""
    rows = query(
        """
        SELECT verdict, count(*) AS claims
        FROM dwh.v_discount_audit
        WHERE claimed_discount IS NOT NULL AND claimed_discount > 0
        GROUP BY verdict
        ORDER BY claims DESC
        """
    )
    silent = query(
        """
        SELECT count(*) AS n
        FROM dwh.v_discount_audit
        WHERE claimed_discount IS NULL OR claimed_discount <= 0
        """
    )
    return {
        "claims": rows,
        "claims_total": sum(r["claims"] for r in rows),
        "no_claim": silent[0]["n"] if silent else 0,
    }


@app.get("/api/gaps")
def gaps(limit: int = Query(10, ge=1, le=50)) -> list[dict]:
    """Cross-store price gaps. Product titles are never exposed."""
    rows = query(
        """
        SELECT COALESCE(p.category_label, 'other') AS category,
               v.cheapest_source, v.highest_price, v.cheapest_price,
               v.spread_pct, v.similarity
        FROM dwh.v_price_comparison v
        LEFT JOIN dwh.dim_product p ON p.product_key = v.product_key_a
        ORDER BY v.spread_pct DESC
        LIMIT %s
        """,
        (limit,),
    )
    return [
        {
            "rank": i + 1,
            "category": r["category"],
            "cheaper_at": r["cheapest_source"],
            "gap_pct": float(r["spread_pct"] or 0),
            "match": round(float(r["similarity"] or 0), 2),
        }
        for i, r in enumerate(rows)
    ]


@app.get("/api/pairs")
def pairs() -> list[dict]:
    """Similarity against price gap: how safe each cross-store match is."""
    rows = query(
        """
        SELECT match_key, spread_pct, similarity
        FROM dwh.v_price_comparison
        WHERE similarity IS NOT NULL AND spread_pct IS NOT NULL
        """
    )
    return [
        {
            "match_key": r["match_key"],
            "gap_pct": float(r["spread_pct"]),
            "similarity": round(float(r["similarity"]), 3),
        }
        for r in rows
    ]


@app.get("/api/products")
def products(limit: int = Query(25, ge=1, le=100)) -> list[dict]:
    """Products with the deepest price history, for the history chart."""
    return query(
        """
        SELECT product_key, source_name, category, snapshot_count,
               min_price_ever, max_price_ever
        FROM dwh.v_discount_audit
        WHERE snapshot_count >= 2
        ORDER BY snapshot_count DESC, product_key
        LIMIT %s
        """,
        (limit,),
    )


@app.get("/api/history/{product_key}")
def history(product_key: int) -> dict:
    """
    Full price series for one product, read from the fact table.

    Column names are discovered from information_schema, so the endpoint keeps
    working whatever the snapshot table calls its timestamp and price columns.
    """
    cols = table_columns("dwh", "fact_price_snapshot")
    if not cols:
        raise HTTPException(status_code=404, detail="الجدول dwh.fact_price_snapshot مش موجود")

    ts_col = first_present(cols, ["captured_at", "captured_date", "snapshot_ts", "snapshot_at", "ts", "created_at"])
    price_col = first_present(cols, ["effective_price", "price", "price_after_discount"])
    key_col = first_present(cols, ["product_key", "product_id"])
    if not (ts_col and price_col and key_col):
        raise HTTPException(
            status_code=500,
            detail=f"مش لاقي الأعمدة المطلوبة. الموجود: {sorted(cols)}",
        )

    rows = query(
        f"""
        SELECT {ts_col}::date AS day,
               min({price_col}) AS low,
               max({price_col}) AS high,
               avg({price_col}) AS avg_price
        FROM dwh.fact_price_snapshot
        WHERE {key_col} = %s
        GROUP BY 1
        ORDER BY 1
        """,
        (product_key,),
    )
    return {
        "product_key": product_key,
        "columns_used": {"time": ts_col, "price": price_col, "key": key_col},
        "points": [
            {
                "day": r["day"].isoformat(),
                "low": float(r["low"]),
                "high": float(r["high"]),
                "avg": round(float(r["avg_price"]), 2),
            }
            for r in rows
        ],
    }
