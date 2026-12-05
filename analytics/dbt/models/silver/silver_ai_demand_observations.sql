{{ config(materialized='table') }}

with source_observations as (
    select *
    from read_ndjson('{{ var("repo_root") }}/data/canonical/ai_demand_observations.jsonl',
        columns = {'scope':'VARCHAR', 'entity':'VARCHAR', 'metric':'VARCHAR', 'unit':'VARCHAR',
            'basis':'VARCHAR', 'period_kind':'VARCHAR', 'period_start':'DATE', 'period_end':'DATE',
            'value':'DECIMAL(38,4)', 'source_url':'VARCHAR'})
), reported as (
    select scope, 'entity' as population, entity, metric, unit, basis, period_kind,
        period_start, period_end, value, source_url, null::bigint as observed_days
    from source_observations
    where case
        when scope is null or entity is null or metric is null or unit is null or basis is null
            or period_kind is null or period_start is null or period_end is null or value is null
            or not coalesce(starts_with(source_url, 'https://'), false)
            or period_end < period_start
            or period_kind not in ('point', 'week', 'month', 'quarter', 'year', 'range')
            or (period_kind = 'point' and period_start <> period_end)
            or (period_kind = 'week' and date_diff('day', period_start, period_end) <> 6)
            or (period_kind = 'month' and (
                period_start <> date_trunc('month', period_end)::date or period_end <> last_day(period_end)))
        then error('Invalid AI demand observation: ' || coalesce(scope, '?') || '/' || coalesce(metric, '?'))
        else true
    end
), daily as (
    select *, date_trunc('month', observation_date)::date as month
    from {{ ref('silver_openrouter_daily') }}
), complete_periods as (
    select month, population
    from daily
    group by month, population
    having count(distinct observation_date) = day(last_day(month))
), openrouter_months as (
    select month, population, entity, source_url,
        sum(tokens) as tokens, sum(spend_estimate_usd) as spend_estimate_usd,
        count(distinct observation_date) as observed_days
    from daily inner join complete_periods using (month, population)
    group by month, population, entity, source_url
), openrouter_observations as (
    select 'openrouter_public' as scope, population, entity, series.metric, series.unit, series.basis,
        'month' as period_kind, month as period_start, last_day(month) as period_end,
        series.value::decimal(38,4) as value, source_url, observed_days
    from openrouter_months
    cross join lateral (
        values
            ('tokens', 'token', 'observed_aggregate', tokens),
            ('billed_usage', 'USD', 'price_estimate', spend_estimate_usd)
    ) as series(metric, unit, basis, value)
)
select * from reported
union all
select * from openrouter_observations
union all
select 'vercel_gateway_text', 'model', model, metric || '_share', 'pct', 'reported_gateway_share',
    'day', observation_date, observation_date, share_pct::decimal(38,4),
    'https://vercel.com/api/ai/leaderboard-export?dataset=models&modality=text', 1::bigint
from {{ ref('silver_vercel_model_daily') }}
