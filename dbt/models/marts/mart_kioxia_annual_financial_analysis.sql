{% set input_path = var('annual_financial_analysis_input', var('repo_root') ~ '/data/edinetdb_projections/KAFKA2306__semiconductor-earnings-model/semiconductor-kioxia-financials.json') %}
{% set export_path = var('annual_financial_analysis_export', '') %}
{{ config(post_hook=[
    "copy (select * exclude (ordinal) from {{ this }} order by coalesce(fiscal_year::bigint, 0), ordinal) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with records as (
    select e.key::bigint as ordinal, e.value as record
    from read_text('{{ input_path | replace("'", "''") }}'),
        lateral json_each(content::json, '$.records') e
), amounts as (
    select
        ordinal,
        record->'fiscal_year' as fiscal_year,
        record->>'accounting_standard' as accounting_standard,
        record->>'basis' as basis,
        record->'revenue' as revenue,
        record->'operating_income' as operating_income,
        record->'net_income' as net_income,
        record->'eps' as eps,
        record->'cf_operating' as cf_operating,
        record->'cf_investing' as cf_investing
    from records
), prior as (
    select *,
        lag(ordinal) over period is not null
            and accounting_standard is not distinct from lag(accounting_standard) over period
            and basis is not distinct from lag(basis) over period as comparable,
        nullif(lag(revenue::double) over period, 0) as prior_revenue
    from amounts
    window period as (order by coalesce(fiscal_year::bigint, 0), ordinal)
)
select ordinal, fiscal_year, accounting_standard, basis, revenue, operating_income, net_income,
    eps, cf_operating, cf_investing,
    case when comparable then revenue::double / prior_revenue - 1 end as revenue_yoy,
    case
        when not comparable then 'no_comparable_prior_period'
        when revenue::double is null or prior_revenue is null then 'missing_or_zero_prior_revenue'
    end as revenue_yoy_null_reason,
    operating_income::double / nullif(revenue::double, 0) as operating_margin,
    net_income::double / nullif(revenue::double, 0) as net_margin,
    case
        when json_type(cf_operating) in ('BIGINT', 'UBIGINT')
            and json_type(cf_investing) in ('BIGINT', 'UBIGINT')
        then to_json(cf_operating::hugeint + cf_investing::hugeint)
        else to_json(cf_operating::double + cf_investing::double)
    end as free_cash_flow
from prior
