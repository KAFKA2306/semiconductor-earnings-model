{{ config(materialized='view') }}

with monthly as (
    select period_start as month, population, entity,
        max(value) filter (where metric = 'tokens' and unit = 'token'
            and basis = 'observed_aggregate') as tokens,
        max(value) filter (where metric = 'billed_usage' and unit = 'USD'
            and basis = 'price_estimate') as spend_estimate_usd,
        max(observed_days) as observed_days,
        min(source_url) as source_url
    from {{ ref('stg_ai_demand_archive__observations') }}
    where scope = 'openrouter_public' and period_kind = 'month'
    group by month, population, entity
)
select month, population, entity, tokens, spend_estimate_usd,
    1000000.0 * (spend_estimate_usd / nullif(tokens, 0)) as effective_usd_per_million_tokens,
    observed_days, source_url
from monthly
