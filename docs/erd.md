# Data Warehouse ERD (schema `dwh`)

```mermaid
erDiagram
    dim_source ||--o{ dim_product : "source_key"
    dim_product ||--o{ fact_price_snapshot : "product_key"
    dim_product ||--o{ price_anomaly : "product_key"
    dim_product ||--|| product_match : "product_key"
    dim_product ||--o{ product_match_pair : "product_key_a"
    dim_product ||--o{ product_match_pair : "product_key_b"

    dim_source {
        smallint source_key PK
        text source_name
        text data_origin
        text description
    }
    dim_product {
        bigint product_key PK
        smallint source_key FK
        text source_product_id
        text sku
        text title
        text category
        text category_label
        text brand
        text description
        numeric weight
        numeric width
        numeric height
        numeric depth
        text_array tags
        text thumbnail_url
        timestamptz created_at_source
        timestamptz updated_at_source
        timestamptz first_seen_at
    }
    fact_price_snapshot {
        bigint snapshot_id PK
        bigint product_key FK
        text batch_id
        timestamptz captured_at
        date captured_date
        numeric price
        char currency
        numeric discount_percentage
        numeric price_after_discount
        numeric rating
        int stock
        text availability_status
    }
    price_anomaly {
        bigint anomaly_id PK
        bigint product_key FK
        text source_name
        text batch_id
        text signal
        text severity
        numeric metric
        text detail
        timestamptz detected_at
    }
    product_match {
        bigint product_key PK
        text match_key
        text brand_key
        text model_key
        text_array variant
        boolean is_accessory
        timestamptz updated_at
    }
    product_match_pair {
        bigint product_key_a FK
        bigint product_key_b FK
        text match_key
        numeric similarity
        boolean variant_ok
        boolean is_accessory
        timestamptz matched_at
    }
    rejected_records {
        bigint id PK
        text source_name
        text batch_id
        bigint raw_id
        text reason
        jsonb payload
        timestamptz rejected_at
    }
    dq_check_result {
        bigint id PK
        text run_id
        text check_name
        text severity
        numeric observed
        text expectation
        boolean passed
        timestamptz checked_at
    }
```

Notes:
- Star schema: `fact_price_snapshot` is the fact table, `dim_product` and `dim_source` are dimensions.
- `product_match` and `product_match_pair` are the price-matching layer (same product across stores).
- `price_anomaly` holds the detected anomalies and fake-discount signals.
- `rejected_records` and `dq_check_result` are data quality tables (standalone, no FK).
- Views (`v_latest_price`, `v_price_history`, `v_price_comparison`, `v_discount_audit`, `v_dashboard_kpis`, ...) are built on top of these tables for the dashboard.
