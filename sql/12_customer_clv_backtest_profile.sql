-- Historical cohorts for the 90-day CLV experiment. Requires 10_customer_clv.sql.
BEGIN;
SET LOCAL statement_timeout = '60s';
SET LOCAL enable_nestloop = off;
SET LOCAL jit = off;

-- Isolate the expensive source joins from the cohort planner. The table is
-- scoped to this session and dropped at commit; no source tables are changed.
\echo Loading CLV orders
CREATE TEMP TABLE clv_backtest_orders ON COMMIT DROP AS
SELECT customer_unique_id, delivered_at, order_value_brl
FROM dwh.v_olist_clv_orders;
ANALYZE clv_backtest_orders;
SET LOCAL enable_nestloop = on;

\echo Computing CLV cohorts
CREATE TEMP TABLE clv_backtest_snapshots ON COMMIT DROP AS
-- Exclude the sparse delivery tail starting in September 2018.
-- All target windows are 90 days, with exclusive ends and no overlap.
WITH cutoffs (split, cutoff_date) AS (
    VALUES ('train', DATE '2017-12-01'),
           ('validation', DATE '2018-03-01'),
           ('test', DATE '2018-06-01')
)
    SELECT c.split, c.cutoff_date AS as_of_date, o.customer_unique_id,
           c.cutoff_date - max(o.delivered_at::date) FILTER (
               WHERE o.delivered_at < c.cutoff_date
           ) AS recency_days,
           count(*) FILTER (WHERE o.delivered_at < c.cutoff_date) AS historical_orders,
           coalesce(sum(o.order_value_brl) FILTER (
               WHERE o.delivered_at >= c.cutoff_date
           ), 0) AS target_90d_brl
    FROM cutoffs c
    JOIN clv_backtest_orders o ON o.delivered_at < c.cutoff_date + 90
    WHERE c.cutoff_date + 90 <= DATE '2018-09-01'
    GROUP BY c.split, c.cutoff_date, o.customer_unique_id
    HAVING min(o.delivered_at) < c.cutoff_date;

WITH baseline AS (
    SELECT avg(target_90d_brl) AS mean_train_clv
    FROM clv_backtest_snapshots
    WHERE split = 'train'
)
SELECT s.split, s.as_of_date, s.as_of_date + 90 AS target_end_exclusive,
       count(*) AS customers,
       count(*) FILTER (WHERE s.target_90d_brl > 0) AS positive_targets,
       round(100.0 * count(*) FILTER (WHERE s.target_90d_brl > 0) / count(*), 2)
           AS positive_target_pct,
       round(avg(s.target_90d_brl), 2) AS mean_actual_brl,
       CASE WHEN s.split = 'test' THEN round(avg(s.target_90d_brl), 2) END
           AS zero_baseline_mae_brl,
       CASE WHEN s.split = 'test' THEN round(avg(abs(s.target_90d_brl - b.mean_train_clv)), 2) END
           AS train_mean_baseline_mae_brl
FROM clv_backtest_snapshots s CROSS JOIN baseline b
GROUP BY s.split, s.as_of_date
ORDER BY s.as_of_date;

\echo Fitting and evaluating 90-day CLV
-- Fit a regularized mean per recency/frequency segment using training rows
-- only. Shrink each segment toward the global mean with 500 prior observations.
WITH segments AS (
    SELECT *, width_bucket(recency_days, ARRAY[1, 31, 91, 181, 366]) AS recency_band,
           historical_orders > 1 AS repeat_at_cutoff
    FROM clv_backtest_snapshots
), global_fit AS (
    SELECT avg(target_90d_brl) AS mean_train_clv FROM segments WHERE split = 'train'
), segment_fit AS (
    SELECT recency_band, repeat_at_cutoff, sum(target_90d_brl) AS spend, count(*) AS n
    FROM segments WHERE split = 'train'
    GROUP BY recency_band, repeat_at_cutoff
), predictions AS (
    SELECT s.customer_unique_id, s.recency_days, s.target_90d_brl, g.mean_train_clv,
           (coalesce(f.spend, 0) + 500 * g.mean_train_clv)
               / (coalesce(f.n, 0) + 500) AS predicted_90d_brl
    FROM segments s CROSS JOIN global_fit g
    LEFT JOIN segment_fit f USING (recency_band, repeat_at_cutoff)
    WHERE s.split = 'test'
), ranked AS (
    -- Both rankings use the same deterministic tie-breaker and audience size.
    SELECT *,
           ntile(10) OVER (ORDER BY predicted_90d_brl DESC, customer_unique_id) AS decile,
           ntile(10) OVER (ORDER BY recency_days, customer_unique_id) AS recency_decile
    FROM predictions
), metrics AS (
    SELECT count(*) AS test_customers,
           round(avg(target_90d_brl), 4) AS zero_mae_brl,
           round(avg(abs(target_90d_brl - mean_train_clv)), 4) AS train_mean_mae_brl,
           round(avg(abs(target_90d_brl - predicted_90d_brl)), 4) AS model_mae_brl,
           round(sqrt(avg(target_90d_brl ^ 2)), 4) AS zero_rmse_brl,
           round(sqrt(avg((target_90d_brl - predicted_90d_brl) ^ 2)), 4) AS model_rmse_brl,
           round(sum(predicted_90d_brl), 2) AS predicted_total_brl,
           round(sum(target_90d_brl), 2) AS actual_total_brl,
           count(*) FILTER (WHERE decile = 1) AS top_10pct_customers,
           count(*) FILTER (WHERE decile = 1 AND target_90d_brl > 0) AS model_top_10pct_buyers,
           count(*) FILTER (WHERE recency_decile = 1 AND target_90d_brl > 0) AS recency_top_10pct_buyers,
           100 * coalesce(sum(target_90d_brl) FILTER (WHERE decile = 1), 0)
               / nullif(sum(target_90d_brl), 0) AS model_value_share_pct,
           100 * coalesce(sum(target_90d_brl) FILTER (WHERE recency_decile = 1), 0)
               / nullif(sum(target_90d_brl), 0) AS recency_value_share_pct
    FROM ranked
)
SELECT test_customers, zero_mae_brl, train_mean_mae_brl, model_mae_brl,
       zero_rmse_brl, model_rmse_brl, predicted_total_brl, actual_total_brl,
       top_10pct_customers, model_top_10pct_buyers, recency_top_10pct_buyers,
       round(model_value_share_pct, 2) AS top_10pct_actual_value_share_pct,
       round(recency_value_share_pct, 2) AS recency_top_10pct_value_share_pct,
       round(model_value_share_pct - recency_value_share_pct, 2) AS model_vs_recency_pp
FROM metrics;

\echo Calibrating CLV on validation and evaluating on test
-- Freeze the training model before fitting a multiplier on validation totals.
WITH segments AS (
    SELECT split, target_90d_brl,
           width_bucket(recency_days, ARRAY[1, 31, 91, 181, 366]) AS recency_band,
           historical_orders > 1 AS repeat_at_cutoff
    FROM clv_backtest_snapshots
), training AS (
    SELECT * FROM segments WHERE split = 'train'
), global_fit AS (
    SELECT avg(target_90d_brl) AS mean_clv FROM training
), segment_fit AS (
    SELECT recency_band, repeat_at_cutoff, sum(target_90d_brl) AS spend, count(*) AS n
    FROM training
    GROUP BY recency_band, repeat_at_cutoff
), predictions AS MATERIALIZED (
    SELECT s.split, s.target_90d_brl,
           (coalesce(f.spend, 0) + 500 * g.mean_clv)
               / (coalesce(f.n, 0) + 500) AS predicted_brl
    FROM segments s CROSS JOIN global_fit g
    LEFT JOIN segment_fit f USING (recency_band, repeat_at_cutoff)
    WHERE s.split IN ('validation', 'test')
), validation AS (
    SELECT sum(target_90d_brl) AS actual, sum(predicted_brl) AS predicted
    FROM predictions WHERE split = 'validation'
), test_predictions AS (
    SELECT p.target_90d_brl, p.predicted_brl,
           p.predicted_brl * a.actual / nullif(a.predicted, 0) AS calibrated_brl
    FROM predictions p CROSS JOIN validation a
    WHERE p.split = 'test'
), test_metrics AS (
    SELECT count(*) AS test_customers,
           sum(target_90d_brl) AS actual_total,
           sum(predicted_brl) AS raw_total,
           sum(calibrated_brl) AS calibrated_total,
           avg(abs(target_90d_brl - predicted_brl)) AS raw_mae,
           avg(abs(target_90d_brl - calibrated_brl)) AS calibrated_mae,
           sqrt(avg((target_90d_brl - predicted_brl) ^ 2)) AS raw_rmse,
           sqrt(avg((target_90d_brl - calibrated_brl) ^ 2)) AS calibrated_rmse
    FROM test_predictions
)
SELECT round(a.actual, 2) AS validation_actual_brl,
       round(a.predicted, 2) AS validation_predicted_brl,
       round(a.actual / nullif(a.predicted, 0), 6) AS validation_multiplier,
       m.test_customers,
       round(m.actual_total, 2) AS test_actual_brl,
       round(m.raw_total, 2) AS test_raw_brl,
       round(m.calibrated_total, 2) AS test_calibrated_brl,
       round(100 * (m.raw_total / nullif(m.actual_total, 0) - 1), 2) AS raw_bias_pct,
       round(100 * (m.calibrated_total / nullif(m.actual_total, 0) - 1), 2) AS calibrated_bias_pct,
       round(m.raw_mae, 4) AS raw_mae_brl,
       round(m.calibrated_mae, 4) AS calibrated_mae_brl,
       round(m.raw_rmse, 4) AS raw_rmse_brl,
       round(m.calibrated_rmse, 4) AS calibrated_rmse_brl
FROM validation a CROSS JOIN test_metrics m;

COMMIT;
