select observation_date, population, entity
from {{ ref('silver_openrouter_daily') }}
group by observation_date, population, entity
having count(*) <> 1
    or observation_date is null or population is null or entity is null
    or count(tokens) <> 1 or count(spend_estimate_usd) <> 1
    or min(tokens) < 0 or min(spend_estimate_usd) < 0
