with selected as (
    select *
    from {{ ref('silver_openrouter_monthly') }}
    where population = 'total'
        or (population = 'lab' and entity in ('openai', 'anthropic', 'google', 'xai', 'moonshot', 'deepseek'))
), monthly as (
    select month, entity, 'tokens' as metric, 'token' as unit, 'observed_aggregate' as basis,
        tokens as value, source_url
    from selected
    union all
    select month, entity, 'billed_usage', 'USD', 'price_estimate', spend_estimate_usd, source_url
    from selected
), remainder as (
    select month, metric, unit, basis,
        max(value) filter (where entity = 'all') as total,
        sum(value) filter (where entity <> 'all') as named,
        max(source_url) filter (where entity = 'all') as source_url
    from monthly
    group by month, metric, unit, basis
    having count(*) = 7
)
select month, entity, metric, unit, basis, value, source_url from monthly
union all
select month, 'other', metric, unit, 'derived_residual', total - named, source_url
from remainder
where total >= named
