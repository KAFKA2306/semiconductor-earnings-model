{{ config(materialized='view') }}

with daily as (
    select date_trunc('month', period_start)::date as month,
        period_start as day, entity as model, metric, value, source_url, scope
    from {{ ref('stg_ai_demand_archive__observations') }}
    where scope in ('vercel_gateway_text', 'vercel_gateway_all') and population = 'model' and period_kind = 'day'
        and unit = 'pct' and basis = 'reported_gateway_share'
), daily_unassigned as (
    select month, scope, metric, day,
        least(100, greatest(0, 100 - sum(value))) as unassigned_pct
    from daily
    where model <> 'Other'
    group by month, scope, metric, day
), coverage as (
    select month, metric, scope, min(d.day) as source_first_day, max(d.day) as source_last_day,
        count(distinct d.day) as source_days, sum(u.unassigned_pct) as unassigned_sum_pct
    from (select distinct month, scope, metric, day from daily) d
    left join daily_unassigned u using (month, scope, metric, day)
    group by month, metric, scope
), observed as (
    select month, model, metric, scope, count(distinct day) as model_days,
        avg(value) as observed_day_mean_pct,
        sum(value) as named_sum_pct, sum(u.unassigned_pct) as unassigned_seen_pct,
        min(source_url) as source_url
    from daily left join daily_unassigned u using (month, scope, metric, day)
    group by month, model, metric, scope
)
select month, model, metric, observed_day_mean_pct,
    case when model_days = source_days and source_days = day(last_day(month))
        then observed_day_mean_pct end as full_month_daily_mean_pct,
    model_days, source_days, source_first_day, source_last_day, source_url, scope,
    case when model <> 'Other' and source_days = day(last_day(month))
        then named_sum_pct / source_days end as full_month_daily_share_floor_pct,
    case when model <> 'Other' and source_days = day(last_day(month))
        then (named_sum_pct + coalesce(unassigned_sum_pct, 0) - coalesce(unassigned_seen_pct, 0))
            / source_days end as full_month_daily_share_ceiling_pct
from observed inner join coverage using (month, metric, scope)
