-- Ensure all canonical always-materialized marts remain non-empty and never silently pass with zero coverage or unclassified rows.
with checks as (
    select 'empty_mart_verified_revenue_actuals' as issue
    where (select count(*) from {{ ref('mart_verified_revenue_actuals') }}) = 0
    union all
    select 'empty_mart_verified_sec_financial_actuals'
    where (select count(*) from {{ ref('mart_verified_sec_financial_actuals') }}) = 0
    union all
    select 'insufficient_mart_company_revenue_latest'
    where (select count(*) from {{ ref('mart_company_revenue_latest') }}) < 36
    union all
    select 'empty_mart_company_financial_statements'
    where (select count(*) from {{ ref('mart_company_financial_statements') }}) = 0
    union all
    select 'empty_mart_ai_infrastructure_observations'
    where (select count(*) from {{ ref('mart_ai_infrastructure_observations') }}) = 0
    union all
    select 'empty_mart_capex_projects'
    where (select count(*) from {{ ref('mart_capex_projects') }}) = 0
    union all
    select 'empty_mart_equipment_orders'
    where (select count(*) from {{ ref('mart_equipment_orders') }}) = 0
    union all
    select 'empty_mart_kioxia_annual_financial_analysis'
    where (select count(*) from {{ ref('mart_kioxia_annual_financial_analysis') }}) = 0
    union all
    select 'empty_mart_semiconductor_index_metadata'
    where (select count(*) from {{ ref('mart_semiconductor_index_metadata') }}) = 0
    union all
    select 'empty_mart_semiconductor_value_chain_stage_coverage'
    where (select count(*) from {{ ref('mart_semiconductor_value_chain_stage_coverage') }}) < 8
    union all
    select 'research_coverage_regression_or_unclassified_row'
    where (select count(*) from {{ ref('mart_semiconductor_company_research_coverage') }}) <> 50
       or (select count(*) from {{ ref('mart_semiconductor_company_research_coverage') }} where annual_revenue_status = 'covered') < 40
       or (select count(*) from {{ ref('mart_semiconductor_company_research_coverage') }} where annual_operating_income_status = 'covered') < 39
       or (select count(*) from {{ ref('mart_semiconductor_company_research_coverage') }} where annual_capex_status = 'covered') < 40
       or (select count(*) from {{ ref('mart_semiconductor_company_research_coverage') }} where annual_fcf_status = 'covered') < 40
       or exists (
           select 1 from {{ ref('mart_semiconductor_company_research_coverage') }}
           where nullif(trim(value_chain_stage), '') is null
              or nullif(trim(coverage_status), '') is null
              or nullif(trim(official_sox_membership_status), '') is null
       )
)
select issue from checks
