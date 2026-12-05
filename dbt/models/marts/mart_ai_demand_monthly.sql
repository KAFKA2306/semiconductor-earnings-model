{{ config(materialized='view') }}

with company as (
    select date_trunc('month', period_end)::date as month,
        case when metric = 'recognized_revenue' then 'company_revenue' else 'company_run_rate' end as series,
        case when count(distinct value) = 1 then min(value) end as value,
        string_agg(distinct source_url, ' | ' order by source_url) as source_url
    from {{ ref('stg_ai_demand_archive__observations') }}
    where scope = 'openai_company' and population = 'entity' and entity = 'openai' and (
        (metric = 'recognized_revenue' and unit = 'USD' and period_kind = 'month'
            and basis in ('company_disclosed', 'company_disclosed_approx'))
        or (metric = 'revenue_run_rate' and unit = 'USD_per_year' and period_kind = 'point'
            and period_end = last_day(period_end))
    )
    group by month, series
), openrouter as (
    select period_start as month,
        case when metric = 'tokens' then 'openrouter_total_tokens' else 'openrouter_openai_spend' end as series,
        sum(value) as value, string_agg(distinct source_url, ' | ' order by source_url) as source_url
    from {{ ref('stg_ai_demand_archive__observations') }}
    where scope = 'openrouter_public' and period_kind = 'month' and (
        (metric = 'tokens' and unit = 'token' and basis = 'observed_aggregate'
            and population = 'total' and entity = 'all')
        or (metric = 'billed_usage' and unit = 'USD' and basis = 'price_estimate'
            and population = 'lab' and entity in ('OpenAI', 'OpenAI open-weight'))
    )
    group by month, series
), comparable as (
    select * from company
    union all
    select * from openrouter
), calendar as (
    select month::date as month
    from generate_series(
        (select min(month) from comparable),
        (select max(month) from comparable),
        interval '1 month'
    ) as months(month)
), monthly as (
    select calendar.month,
        max(value) filter (where series = 'company_revenue') as openai_revenue_usd,
        max(value) filter (where series = 'company_run_rate') as openai_revenue_run_rate_usd_per_year,
        max(value) filter (where series = 'openrouter_total_tokens') as openrouter_total_tokens,
        max(value) filter (where series = 'openrouter_openai_spend') as openrouter_openai_spend_estimate_usd,
        max(source_url) filter (where series = 'company_revenue') as openai_revenue_source_url,
        max(source_url) filter (where series = 'company_run_rate') as openai_run_rate_source_url,
        max(source_url) filter (where series = 'openrouter_total_tokens') as openrouter_tokens_source_url,
        max(source_url) filter (where series = 'openrouter_openai_spend') as openrouter_spend_source_url
    from calendar left join comparable using (month)
    group by calendar.month
)
select *,
    case when count(openai_revenue_usd) over three_months = 3 then
        max(openai_revenue_usd) over three_months = min(openai_revenue_usd) over three_months
    end as openai_revenue_flat_three_months,
    100.0 * (openrouter_total_tokens / nullif(lag(openrouter_total_tokens, 2) over (order by month), 0) - 1)
        as openrouter_token_growth_three_month_window_pct
from monthly
window three_months as (order by month rows between 2 preceding and current row)
