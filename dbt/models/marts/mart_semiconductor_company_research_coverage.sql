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
), sec_revenue as (
    select *
    from {{ ref('mart_company_revenue_latest') }}
    where latest_annual_revenue is not null
      and latest_annual_source_url like 'https://data.sec.gov/%'
    qualify row_number() over (
        partition by entity_id
        order by latest_annual_period_end desc, latest_annual_fiscal_year desc
    ) = 1
), sec_revenue_taxonomy as (
    select entity_id,
        max(case when taxonomy = 'ifrs-full' then 'IFRS' else 'US GAAP' end) as accounting_standard
    from {{ ref('mart_verified_revenue_actuals') }}
    where fiscal_period = 'FY' and duration_days between 300 and 450
    group by entity_id
), ir_statement_annual as (
    select
        entity_id,
        source_id,
        source_url,
        source_sha256,
        source_date::date as as_of_date,
        current_end::date as period_end,
        currency,
        accounting_standard,
        unit_scale,
        max(value) filter (where statement = 'PL' and concept = 'revenue') as revenue_raw,
        max(value) filter (where statement = 'PL' and concept = 'operating_income') as oi_raw,
        max(value) filter (where statement = 'CF' and concept = 'operating_cf') as ocf_raw,
        max(value) filter (where statement = 'CF' and concept = 'property_equipment_purchases') as capex_raw
    from {{ ref('stg_earnings_ledger__statement_facts') }}
    where nullif(trim(entity_id), '') is not null
      and comparison_basis is null
      and disclosure_status is distinct from 'not_disclosed'
      and statement in ('PL', 'CF')
      and "end" = current_end
      and nullif(trim(source_url), '') is not null
      and length(source_sha256) = 64
    group by entity_id, source_id, source_url, source_sha256, source_date, current_end, currency, accounting_standard, unit_scale
    qualify row_number() over (
        partition by entity_id
        order by current_end::date desc, source_date::date desc, source_id desc
    ) = 1
), ir_annual as (
    select
        entity_id,
        (revenue_raw * unit_scale)::decimal(38, 4) as revenue,
        (oi_raw * unit_scale)::decimal(38, 4) as operating_income,
        (abs(capex_raw) * unit_scale)::decimal(38, 4) as capex,
        ((ocf_raw - abs(capex_raw)) * unit_scale)::decimal(38, 4) as fcf,
        period_end,
        as_of_date,
        currency as unit,
        currency,
        accounting_standard,
        source_url,
        source_url as filing_url,
        source_id,
        source_sha256,
        source_id || ':PL:revenue:' || period_end::varchar as revenue_evidence_id,
        source_id || ':PL:operating_income:' || period_end::varchar as oi_evidence_id,
        source_id || ':CF:property_equipment_purchases:' || period_end::varchar as capex_evidence_id,
        'derived:' || source_id || ':CF:operating_cf:' || source_id || ':CF:property_equipment_purchases:' || period_end::varchar as fcf_evidence_id,
        [source_id || ':CF:operating_cf', source_id || ':CF:property_equipment_purchases'] as fcf_input_evidence_ids
    from ir_statement_annual
), latest_revenue as (
    select
        scope.entity_id,
        coalesce(sec.latest_annual_revenue::decimal(38, 4), ir.revenue) as latest_annual_revenue,
        coalesce(sec.latest_annual_period_end::date, ir.period_end) as period_end,
        coalesce(sec.latest_annual_filed_date::date, ir.as_of_date) as as_of_date,
        coalesce(sec.latest_annual_revenue_unit, ir.unit) as unit,
        coalesce(sec.latest_annual_revenue_unit, ir.currency) as currency,
        coalesce(sec.latest_annual_source_url, ir.source_url) as source_url,
        coalesce(sec.latest_annual_revenue_evidence_id, ir.revenue_evidence_id) as annual_revenue_evidence_id,
        coalesce(sec.latest_annual_revenue_source_payload_sha256, ir.source_sha256) as annual_revenue_source_payload_sha256,
        coalesce(sec.latest_annual_revenue_collection_mode,
            case when ir.revenue is not null then 'verified_primary_ir_filing' end) as annual_revenue_collection_mode,
        case when sec.latest_annual_revenue is not null then sec_tax.accounting_standard
             when ir.revenue is not null then ir.accounting_standard end as accounting_standard
    from scope
    left join ir_annual ir using (entity_id)
    left join sec_revenue sec on sec.entity_id = scope.entity_id
        and (ir.period_end is null or ir.revenue is null or sec.latest_annual_period_end >= ir.period_end)
    left join sec_revenue_taxonomy sec_tax on sec_tax.entity_id = scope.entity_id
), latest_financials as (
    select sec.* from {{ ref('mart_verified_sec_financial_actuals') }} sec
    left join ir_annual ir using (entity_id)
    where ir.period_end is null or sec.period_end >= ir.period_end
        or case sec.metric when 'operating_income' then ir.operating_income
            when 'capital_expenditures' then ir.capex when 'free_cash_flow' then ir.fcf end is null
), annual_non_disclosure as (
    select entity_id, concept, "end"::date as period_end, source_date::date as filed_date,
        source_id, source_url, source_sha256, update_url as filing_url
    from {{ ref('stg_earnings_ledger__statement_facts') }}
    where disclosure_status = 'not_disclosed'
      and assurance = '監査済み'
      and ((statement = 'PL' and concept = 'operating_income')
        or (statement = 'CF' and concept = 'property_equipment_purchases'))
      and value is null and "end" = current_end
      and date_diff('day',start::date,"end"::date) between 330 and 400
      and source_date::date >= "end"::date
      and regexp_full_match(source_sha256, '[a-f0-9]{64}')
      and source_url like 'https://%' and update_url like 'https://%'
    qualify row_number() over (partition by entity_id, concept, "end" order by source_date desc, source_id desc) = 1
), financials_by_entity as (
    select
        scope.entity_id,
        coalesce(sec.annual_operating_income, ir.operating_income) as annual_operating_income,
        coalesce(sec.annual_operating_income_period_end, case when ir.operating_income is not null then ir.period_end end) as annual_operating_income_period_end,
        coalesce(sec.annual_operating_income_as_of_date, case when ir.operating_income is not null then ir.as_of_date end) as annual_operating_income_as_of_date,
        coalesce(sec.annual_operating_income_unit, case when ir.operating_income is not null then ir.unit end) as annual_operating_income_unit,
        coalesce(sec.annual_operating_income_source_url, case when ir.operating_income is not null then ir.source_url end) as annual_operating_income_source_url,
        coalesce(sec.annual_operating_income_filing_url, case when ir.operating_income is not null then ir.filing_url end) as annual_operating_income_filing_url,
        coalesce(sec.annual_operating_income_accession, case when ir.operating_income is not null then ir.source_id end) as annual_operating_income_accession,
        coalesce(sec.annual_operating_income_concept, case when ir.operating_income is not null then 'operating_income' end) as annual_operating_income_concept,
        coalesce(sec.annual_operating_income_evidence_id, case when ir.operating_income is not null then ir.oi_evidence_id end) as annual_operating_income_evidence_id,
        coalesce(sec.annual_operating_income_source_payload_sha256, case when ir.operating_income is not null then ir.source_sha256 end) as annual_operating_income_source_payload_sha256,
        coalesce(sec.annual_capex, ir.capex) as annual_capex,
        coalesce(sec.annual_capex_period_end, case when ir.capex is not null then ir.period_end end) as annual_capex_period_end,
        coalesce(sec.annual_capex_as_of_date, case when ir.capex is not null then ir.as_of_date end) as annual_capex_as_of_date,
        coalesce(sec.annual_capex_unit, case when ir.capex is not null then ir.unit end) as annual_capex_unit,
        coalesce(sec.annual_capex_source_url, case when ir.capex is not null then ir.source_url end) as annual_capex_source_url,
        coalesce(sec.annual_capex_filing_url, case when ir.capex is not null then ir.filing_url end) as annual_capex_filing_url,
        coalesce(sec.annual_capex_accession, case when ir.capex is not null then ir.source_id end) as annual_capex_accession,
        coalesce(sec.annual_capex_concept, case when ir.capex is not null then 'property_equipment_purchases' end) as annual_capex_concept,
        coalesce(sec.annual_capex_evidence_id, case when ir.capex is not null then ir.capex_evidence_id end) as annual_capex_evidence_id,
        coalesce(sec.annual_capex_source_payload_sha256, case when ir.capex is not null then ir.source_sha256 end) as annual_capex_source_payload_sha256,
        coalesce(sec.annual_fcf, ir.fcf) as annual_fcf,
        coalesce(sec.annual_fcf_period_end, case when ir.fcf is not null then ir.period_end end) as annual_fcf_period_end,
        coalesce(sec.annual_fcf_as_of_date, case when ir.fcf is not null then ir.as_of_date end) as annual_fcf_as_of_date,
        coalesce(sec.annual_fcf_unit, case when ir.fcf is not null then ir.unit end) as annual_fcf_unit,
        coalesce(sec.annual_fcf_source_url, case when ir.fcf is not null then ir.source_url end) as annual_fcf_source_url,
        coalesce(sec.annual_fcf_filing_url, case when ir.fcf is not null then ir.filing_url end) as annual_fcf_filing_url,
        coalesce(sec.annual_fcf_accession, case when ir.fcf is not null then ir.source_id end) as annual_fcf_accession,
        coalesce(sec.annual_fcf_concept, case when ir.fcf is not null then 'derived:OperatingCashFlowMinusAbsoluteCapEx' end) as annual_fcf_concept,
        coalesce(sec.annual_fcf_evidence_id, case when ir.fcf is not null then ir.fcf_evidence_id end) as annual_fcf_evidence_id,
        coalesce(sec.annual_fcf_source_payload_sha256, case when ir.fcf is not null then ir.source_sha256 end) as annual_fcf_source_payload_sha256,
        coalesce(sec.annual_fcf_formula, case when ir.fcf is not null then 'operating cash flow - absolute capital expenditures' end) as annual_fcf_formula,
        coalesce(sec.annual_fcf_input_evidence_ids, case when ir.fcf is not null then ir.fcf_input_evidence_ids end) as annual_fcf_input_evidence_ids
    from scope
    left join (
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
    ) sec using (entity_id)
    left join ir_annual ir using (entity_id)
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
    revenue.period_end,
    revenue.as_of_date,
    revenue.unit,
    revenue.currency,
    revenue.accounting_standard as annual_accounting_standard,
    revenue.source_url,
    revenue.annual_revenue_evidence_id,
    revenue.annual_revenue_source_payload_sha256,
    revenue.annual_revenue_collection_mode,
    case when revenue.latest_annual_revenue is not null then 'covered'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as annual_revenue_status,
    financials.annual_operating_income,
    case when financials.annual_operating_income is not null then 'covered'
        when oi_absence.entity_id is not null then 'not_disclosed'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as annual_operating_income_status,
    coalesce(financials.annual_operating_income_period_end, oi_absence.period_end) as annual_operating_income_period_end,
    coalesce(financials.annual_operating_income_as_of_date, oi_absence.filed_date) as annual_operating_income_as_of_date,
    financials.annual_operating_income_unit,
    financials.annual_operating_income_unit as annual_operating_income_currency,
    coalesce(financials.annual_operating_income_source_url, oi_absence.source_url) as annual_operating_income_source_url,
    coalesce(financials.annual_operating_income_filing_url, oi_absence.filing_url) as annual_operating_income_filing_url,
    coalesce(financials.annual_operating_income_accession, oi_absence.source_id) as annual_operating_income_accession,
    financials.annual_operating_income_concept,
    financials.annual_operating_income_evidence_id,
    coalesce(financials.annual_operating_income_source_payload_sha256, oi_absence.source_sha256) as annual_operating_income_source_payload_sha256,
    financials.annual_capex,
    case when financials.annual_capex is not null then 'covered'
        when capex_absence.entity_id is not null then 'not_disclosed'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as annual_capex_status,
    coalesce(financials.annual_capex_period_end, capex_absence.period_end) as annual_capex_period_end,
    coalesce(financials.annual_capex_as_of_date, capex_absence.filed_date) as annual_capex_as_of_date,
    financials.annual_capex_unit,
    financials.annual_capex_unit as annual_capex_currency,
    coalesce(financials.annual_capex_source_url, capex_absence.source_url) as annual_capex_source_url,
    coalesce(financials.annual_capex_filing_url, capex_absence.filing_url) as annual_capex_filing_url,
    coalesce(financials.annual_capex_accession, capex_absence.source_id) as annual_capex_accession,
    financials.annual_capex_concept,
    financials.annual_capex_evidence_id,
    coalesce(financials.annual_capex_source_payload_sha256, capex_absence.source_sha256) as annual_capex_source_payload_sha256,
    financials.annual_fcf,
    case when financials.annual_fcf is not null then 'covered'
        when capex_absence.entity_id is not null then 'capex_input_not_disclosed'
        when starts_with(scope.entity_id, 'US:') then 'sec_primary_pending'
        else 'non_sec_primary_pending' end as annual_fcf_status,
    coalesce(financials.annual_fcf_period_end, case when financials.annual_fcf is null then capex_absence.period_end end) as annual_fcf_period_end,
    coalesce(financials.annual_fcf_as_of_date, case when financials.annual_fcf is null then capex_absence.filed_date end) as annual_fcf_as_of_date,
    financials.annual_fcf_unit,
    financials.annual_fcf_unit as annual_fcf_currency,
    coalesce(financials.annual_fcf_source_url, case when financials.annual_fcf is null then capex_absence.source_url end) as annual_fcf_source_url,
    coalesce(financials.annual_fcf_filing_url, case when financials.annual_fcf is null then capex_absence.filing_url end) as annual_fcf_filing_url,
    coalesce(financials.annual_fcf_accession, case when financials.annual_fcf is null then capex_absence.source_id end) as annual_fcf_accession,
    financials.annual_fcf_concept,
    financials.annual_fcf_evidence_id,
    coalesce(financials.annual_fcf_source_payload_sha256, case when financials.annual_fcf is null then capex_absence.source_sha256 end) as annual_fcf_source_payload_sha256,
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
    'out_of_scope_proprietary_public_repo'::varchar as official_sox_membership_status,
    case when revenue.latest_annual_revenue is not null and revenue.source_url like 'https://data.sec.gov/%' then
            'SEC Company Facts verified (' || coalesce(revenue.accounting_standard, 'primary') || ', ' || revenue.currency || '); '
            || case when financials.annual_operating_income is not null and financials.annual_capex is not null and financials.annual_fcf is not null
                    then 'revenue, operating income, CapEx, and FCF covered.'
                    else 'partial financial statement coverage (' || concat_ws(', ',
                        case when oi_absence.entity_id is not null then 'operating income not presented in the annual filing'
                            when financials.annual_operating_income is null then 'OI pending/undisclosed' end,
                        case when financials.annual_capex is null then 'CapEx pending/undisclosed' end,
                        case when financials.annual_fcf is null then 'FCF pending' end) || ').' end
         when capex_absence.entity_id is not null then
            'Primary IR filing verified (' || coalesce(revenue.accounting_standard, 'primary') || ', ' || revenue.currency
                || '); cash PP&E purchases not separately disclosed'
                || case when financials.annual_fcf is null then '; comparable FCF cannot be computed.' else '.' end
         when revenue.latest_annual_revenue is not null then
            'Primary IR filing verified (' || coalesce(revenue.accounting_standard, 'primary') || ', ' || revenue.currency || '); revenue, operating income, CapEx, and FCF covered.'
         when scope.entity_id = 'JP:285A' then
            'out_of_scope: SEC Company Facts returns HTTP 404 for KXHCF; EDINET API key required for automated XBRL.'
         when scope.entity_id = 'sk-hynix' then
            'out_of_scope: SEC Company Facts SKHY exposes ffd-only; OpenDART API key required for automated primary statements.'
         else
            'Non-SEC primary disclosures pending verified IR/EDINET/OpenDART ingestion.' end::varchar as coverage_note
from scope
join entities entity on entity.record->>'id' = scope.entity_id
left join latest_revenue revenue on revenue.entity_id = scope.entity_id
left join financials_by_entity financials on financials.entity_id = scope.entity_id
left join annual_non_disclosure oi_absence on oi_absence.entity_id = scope.entity_id
    and oi_absence.period_end = revenue.period_end and oi_absence.concept = 'operating_income'
    and financials.annual_operating_income is null
left join annual_non_disclosure capex_absence on capex_absence.entity_id = scope.entity_id
    and capex_absence.period_end = revenue.period_end and capex_absence.concept = 'property_equipment_purchases'
    and financials.annual_capex is null
left join capex_coverage capex on capex.entity_id = scope.entity_id
left join order_coverage orders on orders.entity_id = scope.entity_id
