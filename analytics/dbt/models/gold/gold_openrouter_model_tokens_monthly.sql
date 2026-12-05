{{ config(materialized='view') }}

with source_days as (
    select date_trunc('month', observation_date)::date as month, scope,
        count(distinct observation_date) as source_days
    from {{ ref('silver_openrouter_model_token_daily') }}
    group by month, scope
), monthly as (
    select date_trunc('month', observation_date)::date as month, scope, model_id, variant,
        min(lab) as lab,
        sum(value) filter (where metric = 'prompt_tokens') as prompt_tokens,
        sum(value) filter (where metric = 'completion_tokens') as completion_tokens,
        sum(value) filter (where metric = 'cached_tokens') as cached_tokens,
        sum(value) filter (where metric = 'reasoning_tokens') as reasoning_tokens,
        count(distinct observation_date) as model_days,
        min(source_url) as source_url
    from {{ ref('silver_openrouter_model_token_daily') }}
    group by month, scope, model_id, variant
)
select monthly.*, prompt_tokens + completion_tokens as total_tokens, source_days,
    source_days = day(last_day(month)) as complete_source_month
from monthly inner join source_days using (month, scope)
