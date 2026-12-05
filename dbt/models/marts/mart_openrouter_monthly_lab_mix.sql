{{ config(materialized='view') }}

select period_start as month, entity, metric, unit, basis, value, source_url, population, observed_days
from {{ ref('stg_ai_demand_archive__observations') }}
where scope = 'openrouter_public' and period_kind = 'month'
