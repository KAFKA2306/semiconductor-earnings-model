with observations as (
    select
        *,
        date_trunc('month', period_end)::date as month,
        case
            when scope = 'openai_company' and entity = 'openai' and metric = 'recognized_revenue'
                and unit = 'USD' and basis in ('company_disclosed', 'company_disclosed_approx')
                and period_start = date_trunc('month', period_end)::date
                and period_end = last_day(period_end)
                then 'company_revenue'
            when scope = 'openai_company' and entity = 'openai' and metric = 'revenue_run_rate'
                and unit = 'USD_per_year' and period_start = period_end and period_end = last_day(period_end)
                then 'company_run_rate'
            when scope = 'openrouter_public' and entity = 'all' and metric = 'tokens'
                and unit = 'token' and basis = 'observed_aggregate'
                and period_start = date_trunc('month', period_end)::date and period_end = last_day(period_end)
                then 'openrouter_total_tokens'
            when scope = 'openrouter_public' and entity = 'openai' and metric = 'billed_usage'
                and unit = 'USD' and basis = 'price_estimate'
                and period_start = date_trunc('month', period_end)::date and period_end = last_day(period_end)
                then 'openrouter_openai_spend'
        end as series
    from {{ ref('silver_ai_demand_observations') }}
), unique_points as (
    select month, series, max(value) as value, max(source_url) as source_url
    from observations
    where series is not null
    group by month, series
    having count(*) = 1
), months as (
    select month::date as month
    from generate_series(
        (select min(month) from unique_points),
        (select max(month) from unique_points),
        interval '1 month'
    ) as calendar(month)
), monthly as (
    select months.month,
        max(value) filter (where series = 'company_revenue') as openai_revenue_usd,
        max(value) filter (where series = 'company_run_rate') as openai_revenue_run_rate_usd_per_year,
        max(value) filter (where series = 'openrouter_total_tokens') as openrouter_total_tokens,
        max(value) filter (where series = 'openrouter_openai_spend') as openrouter_openai_spend_estimate_usd,
        max(source_url) filter (where series = 'company_revenue') as openai_revenue_source_url,
        max(source_url) filter (where series = 'company_run_rate') as openai_run_rate_source_url,
        max(source_url) filter (where series = 'openrouter_total_tokens') as openrouter_tokens_source_url,
        max(source_url) filter (where series = 'openrouter_openai_spend') as openrouter_spend_source_url
    from months left join unique_points using (month)
    group by months.month
)
select *,
    case when count(openai_revenue_usd) over three_months = 3 then
        max(openai_revenue_usd) over three_months = min(openai_revenue_usd) over three_months
    end as openai_revenue_flat_three_months,
    100.0 * (openrouter_total_tokens / nullif(lag(openrouter_total_tokens, 2) over (order by month), 0) - 1)
        as openrouter_token_growth_three_month_window_pct
from monthly
window three_months as (order by month rows between 2 preceding and current row)
order by month
