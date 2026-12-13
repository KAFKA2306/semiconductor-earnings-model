{% set registry_path = var('repo_root') ~ '/data/registry/entities.json' %}

with registry as (
    select content::json as document
    from read_text('{{ registry_path | replace("'", "''") }}')
), scope as (
    select member.value->>'entity_id' as entity_id,
        member.value->>'value_chain_stage' as value_chain_stage,
        member.value->>'classification_basis' as classification_basis,
        member.key::integer as scope_ordinal,
        universe.value->>'id' as universe_id,
        universe.value->>'selection_status' as selection_status
    from registry,
        lateral json_each(document, '$.research_universes') universe,
        lateral json_each(universe.value, '$.members') member
    where universe.value->>'id' = 'semiconductor-research-50'
), entities as (
    select issuer.value as record
    from registry, lateral json_each(document, '$.entities') issuer
), latest_revenue as (
    select *
    from {{ ref('mart_company_revenue_latest') }}
    where latest_annual_revenue is not null
      and latest_annual_source_url like 'https://data.sec.gov/%'
    qualify row_number() over (
        partition by entity_id
        order by latest_annual_period_end desc, latest_annual_fiscal_year desc
    ) = 1
), latest_financials as (
    select * from {{ ref('mart_verified_sec_financial_actuals') }}
), financials_by_entity as (
    select entity_id,
        max(value) filter (where metric = 'operating_income') as annual_operating_income,
        max(period_end) filter (where metric = 'operating_income') as annual_operating_income_period_end,
        max(filed_date) filter (where metric = 'operating_income') as annual_operating_income_as_of_date,
        max(unit) filter (where metric = 'operating_income') as annual_operating_income_unit,
        max(source_url) filter (where metric = 'operating_income') as annual_operating_income_source_url,
        max(filing_url) filter (where metric = 'operating_income') as annual_operating_income_filing_url,
        max(accession_number) filter (where metric = 'operating_income') as annual_operating_income_accession,
        max(concept) filter (where metric = 'operating_income') as annual_operating_income_concept,
        max(evidence_id) filter (where metric = 'operating_income') as annual_operating_income_evidence_id,
        max(source_payload_sha256) filter (where metric = 'operating_income') as annual_operating_income_source_payload_sha256,
        max(value) filter (where metric = 'capital_expenditures') as annual_capex,
        max(period_end) filter (where metric = 'capital_expenditures') as annual_capex_period_end,
        max(filed_date) filter (where metric = 'capital_expenditures') as annual_capex_as_of_date,
        max(unit) filter (where metric = 'capital_expenditures') as annual_capex_unit,
        max(source_url) filter (where metric = 'capital_expenditures') as annual_capex_source_url,
        max(filing_url) filter (where metric = 'capital_expenditures') as annual_capex_filing_url,
        max(accession_number) filter (where metric = 'capital_expenditures') as annual_capex_accession,
        max(concept) filter (where metric = 'capital_expenditures') as annual_capex_concept,
        max(evidence_id) filter (where metric = 'capital_expenditures') as annual_capex_evidence_id,
        max(source_payload_sha256) filter (where metric = 'capital_expenditures') as annual_capex_source_payload_sha256,
        max(value) filter (where metric = 'free_cash_flow') as annual_fcf,
        max(period_end) filter (where metric = 'free_cash_flow') as annual_fcf_period_end,
        max(filed_date) filter (where metric = 'free_cash_flow') as annual_fcf_as_of_date,
        max(unit) filter (where metric = 'free_cash_flow') as annual_fcf_unit,
        max(source_url) filter (where metric = 'free_cash_flow') as annual_fcf_source_url,
        max(filing_url) filter (where metric = 'free_cash_flow') as annual_fcf_filing_url,
        max(accession_number) filter (where metric = 'free_cash_flow') as annual_fcf_accession,
        max(concept) filter (where metric = 'free_cash_flow') as annual_fcf_concept,
        max(evidence_id) filter (where metric = 'free_cash_flow') as annual_fcf_evidence_id,
        max(source_payload_sha256) filter (where metric = 'free_cash_flow') as annual_fcf_source_payload_sha256,
        max(formula) filter (where metric = 'free_cash_flow') as annual_fcf_formula,
        max(input_evidence_ids) filter (where metric = 'free_cash_flow') as annual_fcf_input_evidence_ids
    from latest_financials
    group by entity_id
), capex_coverage as (
    select * from {{ ref('mart_capex_company_coverage') }}
), order_coverage as (
    select entity_id,
        count(*) as reported_order_observations,
        max(period_end) as latest_order_period,
        list(distinct source_url order by source_url) as order_source_urls
    from {{ ref('stg_infrastructure_ledger__orders_backlog') }}
    where basis = 'reported' and value is not null
      and metric in ('new_orders', 'equipment_backlog', 'capex_commitment')
      and quality_flag = 'primary_source_extracted'
      and nullif(trim(source_url), '') is not null
      and nullif(trim(source_doc_id), '') is not null
      and published_at is not null
    group by entity_id
)
select
    scope.universe_id,
    scope.selection_status,
    scope.scope_ordinal,
    scope.entity_id,
    scope.value_chain_stage,
    scope.classification_basis,
    coalesce(entity.record->>'company_name', entity.record->>'name') as company_name,
    entity.record->>'ticker' as primary_ticker,
    entity.record->>'country' as country,
    entity.record->>'currency' as listing_currency,
    entity.record->>'role' as company_role,
    case when revenue.latest_annual_revenue is not null then 'covered'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as coverage_status,
    revenue.latest_annual_revenue::decimal(38, 4) as latest_annual_revenue,
    revenue.latest_annual_period_end::date as period_end,
    revenue.latest_annual_filed_date::date as as_of_date,
    revenue.latest_annual_revenue_unit as unit,
    revenue.latest_annual_revenue_unit as currency,
    revenue.latest_annual_source_url as source_url,
    revenue.latest_annual_revenue_evidence_id as annual_revenue_evidence_id,
    revenue.latest_annual_revenue_source_payload_sha256 as annual_revenue_source_payload_sha256,
    revenue.latest_annual_revenue_collection_mode as annual_revenue_collection_mode,
    case when revenue.latest_annual_revenue is not null then 'covered'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as annual_revenue_status,
    financials.annual_operating_income,
    case when financials.annual_operating_income is not null then 'covered'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as annual_operating_income_status,
    financials.annual_operating_income_period_end,
    financials.annual_operating_income_as_of_date,
    financials.annual_operating_income_unit,
    financials.annual_operating_income_unit as annual_operating_income_currency,
    financials.annual_operating_income_source_url,
    financials.annual_operating_income_filing_url,
    financials.annual_operating_income_accession,
    financials.annual_operating_income_concept,
    financials.annual_operating_income_evidence_id,
    financials.annual_operating_income_source_payload_sha256,
    financials.annual_capex,
    case when financials.annual_capex is not null then 'covered'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as annual_capex_status,
    financials.annual_capex_period_end,
    financials.annual_capex_as_of_date,
    financials.annual_capex_unit,
    financials.annual_capex_unit as annual_capex_currency,
    financials.annual_capex_source_url,
    financials.annual_capex_filing_url,
    financials.annual_capex_accession,
    financials.annual_capex_concept,
    financials.annual_capex_evidence_id,
    financials.annual_capex_source_payload_sha256,
    financials.annual_fcf,
    case when financials.annual_fcf is not null then 'covered'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as annual_fcf_status,
    financials.annual_fcf_period_end,
    financials.annual_fcf_as_of_date,
    financials.annual_fcf_unit,
    financials.annual_fcf_unit as annual_fcf_currency,
    financials.annual_fcf_source_url,
    financials.annual_fcf_filing_url,
    financials.annual_fcf_accession,
    financials.annual_fcf_concept,
    financials.annual_fcf_evidence_id,
    financials.annual_fcf_source_payload_sha256,
    financials.annual_fcf_formula,
    financials.annual_fcf_input_evidence_ids,
    capex.project_count as capex_project_count,
    capex.capacity_project_count as capex_capacity_project_count,
    capex.source_document_count as capex_source_document_count,
    capex.latest_announcement_date as latest_capex_announcement_date,
    case when capex.entity_id is not null then 'primary_source_observed'
        else 'no_verified_primary_observation' end as capex_coverage_status,
    orders.reported_order_observations,
    orders.latest_order_period,
    orders.order_source_urls,
    case when orders.entity_id is not null then 'primary_source_observed'
        else 'no_verified_primary_observation' end as order_coverage_status,
    'not_verified'::varchar as official_sox_membership_status,
    'SEC Company Facts verified annual revenue only; other values require separately sourced primary facts.'::varchar as coverage_note
from scope
join entities entity on entity.record->>'id' = scope.entity_id
left join latest_revenue revenue on revenue.entity_id = scope.entity_id
left join financials_by_entity financials on financials.entity_id = scope.entity_id
left join capex_coverage capex on capex.entity_id = scope.entity_id
left join order_coverage orders on orders.entity_id = scope.entity_id
