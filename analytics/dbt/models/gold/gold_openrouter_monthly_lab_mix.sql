with monthly as (
    select *
    from {{ ref('silver_openrouter_monthly') }}
)
select month, entity, 'tokens' as metric, 'token' as unit, 'observed_aggregate' as basis,
    tokens as value, source_url, population, observed_days
from monthly
union all
select month, entity, 'billed_usage', 'USD', 'price_estimate',
    spend_estimate_usd, source_url, population, observed_days
from monthly
