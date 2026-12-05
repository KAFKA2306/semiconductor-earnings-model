{{ config(materialized='view') }}

select entity as product, scope as population, metric, value as value_pct, basis,
    case when metric = 'paid_subscriber_churn_monthly' then 1 else 12 end as horizon_months,
    case when period_kind = 'range' then period_start end as sample_start,
    case when period_kind = 'range' then period_end end as sample_end,
    case when scope = 'recon_us_consumer_paid_panel' then date '2026-12-03'
        when period_kind = 'point' then period_end end as published_on,
    source_url
from {{ ref('stg_ai_demand_archive__observations') }}
where metric in ('paid_subscriber_churn_monthly', 'paid_subscriber_retention_12m')
    and unit = 'pct'
