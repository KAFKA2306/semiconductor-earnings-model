{% set holdings = var('sp500_holdings', '') %}
{% set export = var('sp500_summary_export', '') %}
{{ config(enabled=holdings != '', post_hook=[
    "copy (select * from {{ this }} order by metric, sector) to '" ~
    (export | replace("'", "''")) ~ "' (format json, array true)"
] if export else []) }}

with totals as (
    select metric, case when grouping(sector) = 1 then 'ALL' else sector end as sector,
        min(holdings_as_of) as holdings_as_of,
        count(*) as issuer_rows, count(cik) as mapped_issuers,
        sum(security_count) as securities,
        count(*) filter (where status = 'comparable') as comparable_issuers,
        sum(known_weight_security_count) as known_weight_securities,
        sum(ivv_market_weight) as ivv_market_weight,
        sum(ivv_market_weight) filter (where status = 'comparable') as comparable_ivv_weight,
        sum(prior_value) filter (where status = 'comparable') as prior_usd,
        sum(current_value) filter (where status = 'comparable') as current_usd,
        min(period_end) filter (where status = 'comparable') as earliest_period_end,
        max(period_end) filter (where status = 'comparable') as latest_period_end
    from {{ ref('mart_sp500_company_quarter') }}
    group by grouping sets ((metric, sector), (metric))
)
select *, current_usd - prior_usd as delta_usd,
    case when prior_usd > 0 then (current_usd - prior_usd) / prior_usd end as growth,
    comparable_issuers::double / nullif(issuer_rows, 0) as row_coverage,
    comparable_ivv_weight / nullif(ivv_market_weight, 0) as ivv_weight_coverage,
    'IVV equity holdings proxy; latest discrete reported fiscal quarters, mixed dates' as aggregation_basis
from totals
