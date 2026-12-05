{{ config(materialized='view') }}

with daily as (
    select date_trunc('month', period_start)::date as month,
        period_start as day, entity as model, metric, value, source_url, scope
    from {{ ref('silver_ai_demand_observations') }}
    where scope in ('vercel_gateway_text', 'vercel_gateway_all') and population = 'model' and period_kind = 'day'
        and unit = 'pct' and basis = 'reported_gateway_share'
), coverage as (
    select month, metric, scope, min(day) as source_first_day, max(day) as source_last_day,
        count(distinct day) as source_days
    from daily
    group by month, metric, scope
), observed as (
    select month, model, metric, scope, count(distinct day) as model_days,
        avg(value) as observed_day_mean_pct, min(source_url) as source_url
    from daily
    group by month, model, metric, scope
)
select month, model, metric, observed_day_mean_pct,
    case when model_days = source_days and source_days = day(last_day(month))
        then observed_day_mean_pct end as full_month_daily_mean_pct,
    model_days, source_days, source_first_day, source_last_day, source_url, scope
from observed inner join coverage using (month, metric, scope)
