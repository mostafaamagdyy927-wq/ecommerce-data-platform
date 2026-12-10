-- Run after sql/10_customer_clv.sql to inspect coverage before training.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '60s';
-- The raw tables expose trimmed/cast keys through views. Avoid repeated scans
-- of those inputs if PostgreSQL underestimates the size of the joins.
SET LOCAL enable_nestloop = off;
SET LOCAL jit = off;

WITH customer_orders AS (
    SELECT count(*) AS orders,
           min(delivered_at) AS first_delivery,
           max(delivered_at) AS last_delivery
    FROM dwh.v_olist_clv_orders
    GROUP BY customer_unique_id
)
SELECT min(first_delivery)::date AS first_delivery,
       max(last_delivery)::date AS last_delivery,
       count(*) AS customers,
       coalesce(sum(orders), 0) AS delivered_paid_orders,
       count(*) FILTER (WHERE orders > 1) AS repeat_customers,
       round(100.0 * count(*) FILTER (WHERE orders > 1)
             / nullif(count(*), 0), 2) AS repeat_customer_pct
FROM customer_orders;

-- Diagnose the observation tail by comparing purchase and delivery months
-- for the same eligible orders. A sparse tail alone does not prove truncation.
\echo Monthly CLV order coverage
WITH eligible AS MATERIALIZED (
    SELECT purchased_at, delivered_at, order_value_brl
    FROM dwh.v_olist_clv_orders
), monthly_events AS (
    SELECT date_trunc('month', event_at)::date AS month, event_kind,
           count(*) AS orders, sum(order_value_brl) AS value_brl
    FROM eligible
    CROSS JOIN LATERAL (VALUES ('purchase', purchased_at), ('delivery', delivered_at))
        AS event(event_kind, event_at)
    WHERE event_at >= DATE '2018-01-01' AND event_at < DATE '2018-11-01'
    GROUP BY 1, 2
)
SELECT month_start::date AS month,
       coalesce(max(orders) FILTER (WHERE event_kind = 'purchase'), 0) AS orders_purchased,
       coalesce(max(orders) FILTER (WHERE event_kind = 'delivery'), 0) AS orders_delivered,
       coalesce(max(value_brl) FILTER (WHERE event_kind = 'delivery'), 0) AS delivered_value_brl
FROM generate_series(TIMESTAMP '2018-01-01', TIMESTAMP '2018-10-01', INTERVAL '1 month') AS months(month_start)
LEFT JOIN monthly_events ON month = month_start::date
GROUP BY month_start
ORDER BY month_start;
COMMIT;
