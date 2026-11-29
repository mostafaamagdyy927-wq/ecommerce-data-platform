-- 09_price_intelligence.sql
-- Tables and views for the Price Intelligence layer.
--
-- This file creates structure only, never data:
--   * dwh.product_match  is filled by the btech / jumia transforms
--   * dwh.price_anomaly  is filled by src/ml/price_intelligence.py
--
-- Safe to run many times. Run it before the transforms (they write product_match).

CREATE TABLE IF NOT EXISTS dwh.product_match (
    product_key  BIGINT PRIMARY KEY REFERENCES dwh.dim_product (product_key) ON DELETE CASCADE,
    match_key    TEXT        NOT NULL,
    brand_key    TEXT,
    model_key    TEXT,
    variant      TEXT[]      NOT NULL DEFAULT '{}',
    is_accessory BOOLEAN     NOT NULL DEFAULT false,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_product_match_key ON dwh.product_match (match_key);

-- One row per candidate pair of the same model in two stores, with the TF-IDF
-- cosine similarity that confirmed it. Filled by src/ml/price_matching.py.
CREATE TABLE IF NOT EXISTS dwh.product_match_pair (
    product_key_a BIGINT      NOT NULL REFERENCES dwh.dim_product (product_key) ON DELETE CASCADE,
    product_key_b BIGINT      NOT NULL REFERENCES dwh.dim_product (product_key) ON DELETE CASCADE,
    match_key     TEXT        NOT NULL,
    similarity    NUMERIC(6, 4) NOT NULL,
    variant_ok    BOOLEAN     NOT NULL DEFAULT true,
    is_accessory  BOOLEAN     NOT NULL DEFAULT false,
    matched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (product_key_a, product_key_b)
);

CREATE TABLE IF NOT EXISTS dwh.price_anomaly (
    anomaly_id  BIGSERIAL PRIMARY KEY,
    product_key BIGINT      NOT NULL REFERENCES dwh.dim_product (product_key) ON DELETE CASCADE,
    source_name TEXT        NOT NULL,
    batch_id    TEXT        NOT NULL,
    signal      TEXT        NOT NULL,
    severity    TEXT        NOT NULL CHECK (severity IN ('info', 'warn', 'error')),
    metric      NUMERIC,
    detail      TEXT        NOT NULL,
    detected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (product_key, batch_id, signal)
);

CREATE INDEX IF NOT EXISTS idx_price_anomaly_signal
    ON dwh.price_anomaly (signal, severity);

-- Views are dropped and rebuilt on every run: they hold no data, and a view
-- whose columns changed cannot be replaced in place. Drop order is the reverse
-- of the dependency order.
DROP VIEW IF EXISTS dwh.v_dashboard_kpis,
                     dwh.v_price_anomaly_summary,
                     dwh.v_price_variant_gap,
                     dwh.v_price_comparison,
                     dwh.v_discount_audit,
                     dwh.v_latest_price CASCADE;

-- 1) The latest snapshot of every product, with the real selling price.
CREATE OR REPLACE VIEW dwh.v_latest_price AS
SELECT DISTINCT ON (f.product_key)
       p.product_key,
       s.source_name,
       s.data_origin,
       p.category,
       p.category_label,
       p.brand,
       p.title,
       f.snapshot_id,
       f.batch_id,
       f.captured_at,
       f.captured_date,
       f.price,
       f.currency,
       f.discount_percentage AS claimed_discount,
       f.price_after_discount,
       COALESCE(f.price_after_discount, f.price) AS effective_price,
       f.rating,
       f.stock,
       f.availability_status,
       m.match_key,
       m.variant
FROM dwh.fact_price_snapshot f
JOIN dwh.dim_product p USING (product_key)
JOIN dwh.dim_source  s USING (source_key)
LEFT JOIN dwh.product_match m USING (product_key)
ORDER BY f.product_key, f.captured_at DESC, f.snapshot_id DESC;

-- 2) Discount audit: what the store claims, what the numbers say, and what our
--    own price history says. `computed_discount` is NULL when the store does
--    not publish a reference price (Jumia), which is the point of the column.
CREATE OR REPLACE VIEW dwh.v_discount_audit AS
WITH history AS (
    SELECT f.product_key,
           count(*)                                       AS snapshot_count,
           min(COALESCE(f.price_after_discount, f.price)) AS min_price_ever,
           max(COALESCE(f.price_after_discount, f.price)) AS max_price_ever
    FROM dwh.fact_price_snapshot f
    GROUP BY f.product_key
),
previous AS (
    SELECT DISTINCT ON (f.product_key)
           f.product_key,
           COALESCE(f.price_after_discount, f.price) AS previous_effective_price,
           f.captured_at                             AS previous_captured_at
    FROM dwh.fact_price_snapshot f
    JOIN dwh.v_latest_price l ON l.product_key = f.product_key
    WHERE f.snapshot_id <> l.snapshot_id
    ORDER BY f.product_key, f.captured_at DESC, f.snapshot_id DESC
),
base AS (
    SELECT l.*,
           h.snapshot_count,
           h.min_price_ever,
           h.max_price_ever,
           p.previous_effective_price,
           p.previous_captured_at,
           CASE
               WHEN l.claimed_discount IS NULL THEN NULL
               WHEN l.price_after_discount IS NULL OR l.price_after_discount >= l.price THEN NULL
               ELSE round(100 * (l.price - l.price_after_discount) / l.price, 2)
           END AS computed_discount,
           CASE
               WHEN p.previous_effective_price IS NULL OR p.previous_effective_price = 0 THEN NULL
               ELSE round(100 * (l.effective_price - p.previous_effective_price)
                          / p.previous_effective_price, 2)
           END AS price_change_pct
    FROM dwh.v_latest_price l
    JOIN history h USING (product_key)
    LEFT JOIN previous p USING (product_key)
)
SELECT b.*,
       CASE
           WHEN b.claimed_discount IS NULL OR b.claimed_discount = 0 THEN 'no discount claimed'
           WHEN b.computed_discount IS NULL THEN 'unverifiable (no reference price)'
           WHEN abs(b.claimed_discount - b.computed_discount) > 2 THEN 'mismatch'
           WHEN b.snapshot_count < 2 OR b.previous_effective_price IS NULL
                THEN 'consistent (no history yet)'
           WHEN b.price_change_pct > -1 THEN 'no real price drop'
           ELSE 'verified (price fell)'
       END AS verdict
FROM base b;

-- 3) Cross-store comparison: the same model, in the same variant, in two
--    stores. Pairs come from dwh.product_match_pair (blocked on brand + model,
--    confirmed by TF-IDF cosine similarity); pairs whose variant differs are
--    stored but never compared, and v_price_variant_gap lists them.
CREATE OR REPLACE VIEW dwh.v_price_comparison AS
SELECT p.match_key,
       a.product_key AS product_key_a,
       a.source_name AS source_a,
       a.title       AS title_a,
       a.effective_price AS price_a,
       a.claimed_discount AS discount_a,
       b.product_key AS product_key_b,
       b.source_name AS source_b,
       b.title       AS title_b,
       b.effective_price AS price_b,
       b.claimed_discount AS discount_b,
       a.variant     AS variant_a,
       b.variant     AS variant_b,
       a.currency,
       least(a.effective_price, b.effective_price)    AS cheapest_price,
       greatest(a.effective_price, b.effective_price) AS highest_price,
       CASE WHEN a.effective_price <= b.effective_price THEN a.source_name
            ELSE b.source_name END                    AS cheapest_source,
       CASE WHEN greatest(a.effective_price, b.effective_price) = 0 THEN NULL
            ELSE round(100 * (greatest(a.effective_price, b.effective_price)
                              - least(a.effective_price, b.effective_price))
                       / greatest(a.effective_price, b.effective_price), 1)
       END AS spread_pct,
       p.similarity
FROM dwh.product_match_pair p
JOIN dwh.v_latest_price a ON a.product_key = p.product_key_a
JOIN dwh.v_latest_price b ON b.product_key = p.product_key_b
WHERE p.variant_ok
  AND NOT p.is_accessory;

-- 3b) Same model in both stores, but the cheapest listings are different
--     variants: kept visible, never compared.
CREATE OR REPLACE VIEW dwh.v_price_variant_gap AS
WITH candidates AS (
    SELECT l.product_key, l.source_name, l.title, l.effective_price, l.currency,
           m.match_key, m.variant
    FROM dwh.v_latest_price l
    JOIN dwh.product_match m USING (product_key)
    WHERE NOT m.is_accessory AND m.match_key IS NOT NULL
),
cheapest AS (
    SELECT DISTINCT ON (match_key, source_name)
           match_key, source_name, title, effective_price, variant, currency
    FROM candidates
    ORDER BY match_key, source_name, effective_price, product_key
)
SELECT a.match_key,
       a.source_name AS source_a, a.title AS title_a, a.effective_price AS price_a,
       a.variant AS variant_a,
       b.source_name AS source_b, b.title AS title_b, b.effective_price AS price_b,
       b.variant AS variant_b
FROM cheapest a
JOIN cheapest b
  ON a.match_key = b.match_key
 AND a.source_name < b.source_name
WHERE cardinality(a.variant) > 0
  AND cardinality(b.variant) > 0
  AND a.variant <> b.variant
  AND NOT EXISTS (
        SELECT 1 FROM dwh.v_price_comparison c WHERE c.match_key = a.match_key
  );

-- 4) Counts per signal, for the dashboard and for the discussion.
CREATE OR REPLACE VIEW dwh.v_price_anomaly_summary AS
SELECT source_name,
       signal,
       severity,
       count(*)         AS products,
       max(detected_at) AS last_detected
FROM dwh.price_anomaly
GROUP BY source_name, signal, severity
ORDER BY count(*) DESC;

-- 5) One row for the dashboard header.
CREATE OR REPLACE VIEW dwh.v_dashboard_kpis AS
SELECT (SELECT count(*) FROM dwh.dim_product)                                AS products,
       (SELECT count(*) FROM dwh.fact_price_snapshot)                        AS price_snapshots,
       (SELECT count(*) FROM dwh.dim_source s
         WHERE EXISTS (SELECT 1 FROM dwh.dim_product p
                       WHERE p.source_key = s.source_key))                   AS sources,
       (SELECT count(DISTINCT product_key) FROM dwh.price_anomaly
         WHERE severity IN ('warn', 'error'))                                AS flagged_products,
       (SELECT count(*) FROM dwh.v_price_comparison)                         AS comparable_pairs;
