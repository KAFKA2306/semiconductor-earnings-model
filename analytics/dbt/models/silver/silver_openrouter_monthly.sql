with normalized as (
    select
        observation_date,
        date_trunc('month', observation_date)::date as month,
        population,
        entity,
        tokens, spend_estimate_usd, source_url
    from {{ ref('silver_openrouter_daily') }}
), complete_months as (
    select month
    from normalized
    group by month
    having count(distinct observation_date) filter (where population = 'total') = day(last_day(month))
       and count(distinct observation_date) filter (where population = 'lab') = day(last_day(month))
)
select month, population, entity,
    sum(tokens) as tokens, sum(spend_estimate_usd) as spend_estimate_usd,
    count(distinct observation_date) as observed_days, min(source_url) as source_url
from normalized inner join complete_months using (month)
group by month, population, entity
