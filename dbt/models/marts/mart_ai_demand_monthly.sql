{% set export_path = var('ai_demand_export', '') %}
-- depends_on: {{ ref('mart_openrouter_monthly_lab_mix') }}
-- depends_on: {{ ref('mart_openrouter_monthly_token_price') }}
-- depends_on: {{ ref('mart_openrouter_model_tokens_monthly') }}
-- depends_on: {{ ref('mart_vercel_model_monthly_share') }}
-- depends_on: {{ ref('mart_ai_subscription_retention') }}
-- depends_on: {{ ref('mart_ai_investment_bridge') }}
{{ config(materialized='view', post_hook=[
    "copy (select 'ai-demand-monthly.v1' as schema_version, "
    ~ "(select list(x order by month) from {{ this }} x) as monthly_comparison, "
    ~ "(select list(x order by month, population, entity, metric) from {{ ref('mart_openrouter_monthly_lab_mix') }} x) as openrouter_lab_monthly, "
    ~ "(select list(x order by month, population, entity) from {{ ref('mart_openrouter_monthly_token_price') }} x) as openrouter_token_prices, "
    ~ "(select list(x order by month desc, total_tokens desc nulls last, model_id, variant) from {{ ref('mart_openrouter_model_tokens_monthly') }} x) as openrouter_model_tokens, "
    ~ "(select list(x order by month desc, scope, metric, observed_day_mean_pct desc nulls last, model) from {{ ref('mart_vercel_model_monthly_share') }} x) as vercel_model_shares, "
    ~ "(select list(x order by published_on, population, product, metric) from {{ ref('mart_ai_subscription_retention') }} x) as subscription_retention, "
    ~ "(select list(x order by period_end, entity, metric, basis, source_url) from {{ ref('stg_ai_demand_archive__observations') }} x "
    ~ "where scope = 'ai_capability_aeci') as ai_capability_observations, "
    ~ "(select list(x order by entity, period_end, metric) from {{ ref('stg_ai_demand_archive__observations') }} x "
    ~ "where scope = 'ai_physical_outcomes') as ai_physical_outcome_observations, "
    ~ "(select list(x order by entity, period_end, metric) from {{ ref('stg_ai_demand_archive__observations') }} x "
    ~ "where scope = 'semicon_packaging_evidence') as semicon_packaging_evidence, "
    ~ "(select struct_pack("
    ~ "issuer_disclosures := coalesce(list(x order by period_end, entity, metric) filter (where starts_with(basis, 'issuer_')), []), "
    ~ "press_reports := coalesce(list(x order by period_end, entity, metric) filter (where starts_with(basis, 'press_report_')), [])) "
    ~ "from {{ ref('stg_ai_demand_archive__observations') }} x where scope = 'hbm_supply_evidence') as hbm_supply_evidence, "
    ~ "(select list(record order by scenario) from {{ ref('mart_ai_investment_bridge') }} where kind = 'physical') as ai_physical_outcome_sensitivity, "
    ~ "(select list(record order by scenario) from {{ ref('mart_ai_investment_bridge') }} where kind = 'digital') as ai_investment_bridge, "
    ~ "(select list(record order by scenario) from {{ ref('mart_ai_investment_bridge') }} where kind = 'combined') as ai_combined_investment_sensitivity, "
    ~ "(select list(record order by scenario) from {{ ref('mart_ai_investment_bridge') }} where kind = 'bottleneck_sensitivity') as ai_bottleneck_cash_flow_sensitivity, "
    ~ "(select coalesce(list(record order by scenario), []::json[]) from {{ ref('mart_ai_investment_bridge') }} where kind = 'company_research') as company_research, "
    ~ "(select coalesce(list(record order by scenario), []::json[]) from {{ ref('mart_ai_investment_bridge') }} where kind = 'company_research_summary') as company_research_summary, "
    ~ "(select coalesce(list(record order by scenario), []::json[]) from {{ ref('mart_ai_investment_bridge') }} where kind = 'etf_research_target') as etf_research_targets, "
    ~ "(select list(record order by scenario) from {{ ref('mart_ai_investment_bridge') }} where kind = 'index_comparison') as index_comparison, "
    ~ "(select list(record order by scenario) from {{ ref('mart_ai_investment_bridge') }} where kind = 'portfolio_sensitivity') as portfolio_sensitivity, "
    ~ "(select coalesce(list(record order by scenario), []::json[]) from {{ ref('mart_ai_investment_bridge') }} where kind = 'earnings_quality') as earnings_quality, "
    ~ "(select list(record order by scenario) from {{ ref('mart_ai_investment_bridge') }} where kind = 'investment_observation') as investment_observation, "
    ~ "(select list(x order by scope, period_start, entity, metric, unit, basis, source_url) from {{ ref('stg_ai_demand_archive__observations') }} x "
    ~ "where period_kind = 'month' and scope <> 'openrouter_public') as other_monthly_observations) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json)"
] if export_path else []) }}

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
