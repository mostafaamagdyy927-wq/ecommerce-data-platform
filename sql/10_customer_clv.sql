-- Run after sql/05_stg_olist.sql. All amounts are in BRL.
-- Count each order once and sum all its payment lines (including split payments).
CREATE SCHEMA IF NOT EXISTS dwh;

CREATE OR REPLACE VIEW dwh.v_olist_clv_orders AS
WITH customers AS (
    SELECT DISTINCT ON (btrim(customer_id))
           btrim(customer_id) AS customer_id,
           NULLIF(btrim(customer_unique_id), '') AS customer_unique_id
    FROM raw.olist_customers
    WHERE NULLIF(btrim(customer_id), '') IS NOT NULL
    ORDER BY btrim(customer_id), ingested_at DESC, id DESC
), payment_lines AS (
    SELECT DISTINCT ON (btrim(order_id), stg.to_num(payment_sequential))
           btrim(order_id) AS order_id, stg.to_num(payment_value) AS amount
    FROM raw.olist_order_payments
    WHERE NULLIF(btrim(order_id), '') IS NOT NULL
      AND stg.to_num(payment_sequential) > 0
    ORDER BY btrim(order_id), stg.to_num(payment_sequential), ingested_at DESC, id DESC
), payments AS (
    SELECT order_id, sum(amount) AS order_value_brl
    FROM payment_lines
    GROUP BY order_id
    HAVING bool_and(amount IS NOT NULL AND amount >= 0) AND sum(amount) > 0
)
SELECT o.order_id, c.customer_unique_id, o.purchased_at, o.delivered_at,
       p.order_value_brl
FROM stg.olist_orders o
JOIN customers c USING (customer_id)
JOIN payments p USING (order_id)
WHERE o.order_status = 'delivered'
  AND c.customer_unique_id IS NOT NULL
  AND o.delivered_at >= o.purchased_at;

-- The target is value of orders completed in the following 90 days.
-- Use completion time in both periods so later deliveries cannot leak into features.
-- observed_through is an exclusive end date for complete observations, not today's date.
CREATE OR REPLACE FUNCTION dwh.olist_clv_training_snapshot(
    cutoff_date date, observed_through date
) RETURNS TABLE (
    customer_unique_id text, as_of_date date, order_count bigint,
    recency_days integer, tenure_days integer, total_spend_brl numeric,
    average_order_brl numeric, target_90d_brl numeric
) LANGUAGE sql STABLE AS $$
    WITH history AS (
        SELECT o.customer_unique_id, count(*) AS orders,
               cutoff_date - max(o.delivered_at::date) AS recency,
               cutoff_date - min(o.delivered_at::date) AS tenure,
               sum(o.order_value_brl) AS total_spend,
               avg(o.order_value_brl) AS average_order
        FROM dwh.v_olist_clv_orders o
        WHERE o.delivered_at < cutoff_date
        GROUP BY o.customer_unique_id
    ), future AS (
        SELECT o.customer_unique_id, sum(o.order_value_brl) AS spend
        FROM dwh.v_olist_clv_orders o
        WHERE o.delivered_at >= cutoff_date
          AND o.delivered_at < cutoff_date + 90
        GROUP BY o.customer_unique_id
    )
    SELECT h.customer_unique_id, cutoff_date, h.orders, h.recency, h.tenure,
           h.total_spend, h.average_order, coalesce(f.spend, 0)
    FROM history h
    LEFT JOIN future f USING (customer_unique_id)
    WHERE cutoff_date + 90 <= observed_through;
$$;
