with expected as (
    select member.value->>'entity_id' as entity_id
    from read_text('../data/registry/entities.json') source,
        lateral json_each(source.content::json, '$.research_universes') universe,
        lateral json_each(universe.value, '$.members') member
    where universe.value->>'id' = 'semiconductor-research-50'
), actual as (
    select * from {{ ref('mart_semiconductor_company_research_coverage') }}
), expected_facts as (
    select count(distinct revenue.entity_id) as fact_count
    from {{ ref('mart_company_revenue_latest') }} revenue
    join expected using (entity_id)
    where revenue.latest_annual_revenue is not null
      and revenue.latest_annual_source_url like 'https://data.sec.gov/%'
), expected_capex as (
    select capex.entity_id, capex.project_count, capex.capacity_project_count,
        capex.source_document_count, capex.latest_announcement_date
    from {{ ref('mart_capex_company_coverage') }} capex
    join expected using (entity_id)
), expected_financial as (
    select *
    from {{ ref('mart_verified_sec_financial_actuals') }}
    where metric in ('operating_income', 'capital_expenditures', 'free_cash_flow')
), expected_orders as (
    select entity_id,
        count(*) as reported_order_observations,
        max(period_end) as latest_order_period,
        list(distinct source_url order by source_url) as order_source_urls
    from {{ ref('stg_infrastructure_ledger__orders_backlog') }}
    join expected using (entity_id)
    where basis = 'reported' and value is not null
      and metric in ('new_orders', 'equipment_backlog', 'capex_commitment')
      and quality_flag = 'primary_source_extracted'
      and nullif(trim(source_url), '') is not null
      and nullif(trim(source_doc_id), '') is not null
      and published_at is not null
    group by entity_id
), violations as (
    select 'research_scope_must_have_exactly_50_rows' as issue
    where (select count(*) from actual) <> 50
    union all
    select 'research_scope_entity_ids_must_be_unique'
    where (select count(distinct entity_id) from actual) <> 50
    union all
    select 'every_registry_member_must_have_a_coverage_row'
    where exists (select entity_id from expected except select entity_id from actual)
    union all
    select 'no_non_registry_entity_may_enter_the_research_scope'
    where exists (select entity_id from actual except select entity_id from expected)
    union all
    select 'coverage_must_not_pass_with_zero_primary_revenue_facts'
    where (select count(*) from actual where annual_revenue_status = 'covered') = 0
    union all
    select 'covered_primary_revenue_requires_value_and_provenance'
    where exists (
        select 1 from actual
        where annual_revenue_status = 'covered'
          and (latest_annual_revenue is null or source_url is null or as_of_date is null
            or nullif(unit, '') is null or nullif(currency, '') is null)
    )
    union all
    select 'covered_revenue_count_must_match_canonical_verified_revenue_mart'
    where (select count(*) from actual where annual_revenue_status = 'covered')
        <> (select fact_count from expected_facts)
    union all
    select 'revenue_as_of_date_must_match_verified_sec_filing_date'
    where exists (
        select 1 from actual coverage
        join {{ ref('mart_company_revenue_latest') }} revenue using (entity_id)
        where coverage.annual_revenue_status = 'covered'
          and coverage.as_of_date is distinct from revenue.latest_annual_filed_date
    )
    union all
    select 'pending_or_not_disclosed_revenue_must_remain_null'
    where exists (
        select 1 from actual
        where annual_revenue_status in ('sec_primary_pending', 'non_sec_primary_pending', 'not_disclosed')
          and (latest_annual_revenue is not null or source_url is not null or as_of_date is not null
            or unit is not null or currency is not null)
    )
    union all
    select 'annual_revenue_status_must_use_supported_states'
    where exists (select 1 from actual where annual_revenue_status not in
        ('covered', 'sec_primary_pending', 'non_sec_primary_pending', 'not_disclosed'))
    union all
    select 'coverage_and_annual_revenue_status_must_agree'
    where exists (select 1 from actual where coverage_status is distinct from annual_revenue_status)
    union all
    select 'US_issuers_without_revenue_must_be_pending_sec_extraction'
    where exists (select 1 from actual where starts_with(entity_id, 'US:')
        and latest_annual_revenue is null and annual_revenue_status <> 'sec_primary_pending')
    union all
    select 'non_US_issuers_without_revenue_must_be_pending_non_sec_primary_extraction'
    where exists (select 1 from actual where not starts_with(entity_id, 'US:')
        and latest_annual_revenue is null and annual_revenue_status <> 'non_sec_primary_pending')
    union all
    select 'annual_company_financial_observations_require_primary_period_unit_and_provenance'
    where exists (
        select 1 from actual
        where (annual_operating_income_status = 'covered' and
              (annual_operating_income is null or annual_operating_income_period_end is null
                or annual_operating_income_as_of_date is null or annual_operating_income_unit is distinct from 'USD'
                or annual_operating_income_currency is distinct from 'USD'
                or annual_operating_income_source_url is null or annual_operating_income_source_url not like 'https://data.sec.gov/%'
                or annual_operating_income_filing_url is null or annual_operating_income_filing_url not like 'https://www.sec.gov/Archives/edgar/data/%'
                or annual_operating_income_accession is null or annual_operating_income_concept is null
                or annual_operating_income_evidence_id is null or annual_operating_income_source_payload_sha256 is null
                or length(annual_operating_income_source_payload_sha256) <> 64))
           or (annual_capex_status = 'covered' and
              (annual_capex is null or annual_capex_period_end is null or annual_capex_as_of_date is null
                or annual_capex_unit is distinct from 'USD' or annual_capex_currency is distinct from 'USD'
                or annual_capex_source_url is null or annual_capex_source_url not like 'https://data.sec.gov/%'
                or annual_capex_filing_url is null or annual_capex_filing_url not like 'https://www.sec.gov/Archives/edgar/data/%'
                or annual_capex_accession is null or annual_capex_concept is null
                or annual_capex_evidence_id is null or annual_capex_source_payload_sha256 is null
                or length(annual_capex_source_payload_sha256) <> 64))
           or (annual_fcf_status = 'covered' and
              (annual_fcf is null or annual_fcf_period_end is null or annual_fcf_as_of_date is null
                or annual_fcf_unit is distinct from 'USD' or annual_fcf_currency is distinct from 'USD'
                or annual_fcf_source_url is null or annual_fcf_source_url not like 'https://data.sec.gov/%'
                or annual_fcf_filing_url is null or annual_fcf_filing_url not like 'https://www.sec.gov/Archives/edgar/data/%'
                or annual_fcf_accession is null or annual_fcf_concept is null
                or annual_fcf_evidence_id is null or annual_fcf_source_payload_sha256 is null
                or length(annual_fcf_source_payload_sha256) <> 64
                or annual_fcf_formula <> 'operating cash flow - absolute capital expenditures'
                or annual_fcf_input_evidence_ids is null or array_length(annual_fcf_input_evidence_ids) <> 2))
           or (annual_operating_income_status <> 'covered' and annual_operating_income is not null)
           or (annual_capex_status <> 'covered' and annual_capex is not null)
           or (annual_fcf_status <> 'covered' and annual_fcf is not null)
    )
    union all
    select 'coverage_company_financial_values_must_match_the_latest_verified_sec_actuals'
    where exists (
        select 1 from actual coverage
        left join expected_financial oi on oi.entity_id = coverage.entity_id and oi.metric = 'operating_income'
        left join expected_financial capex on capex.entity_id = coverage.entity_id and capex.metric = 'capital_expenditures'
        left join expected_financial fcf on fcf.entity_id = coverage.entity_id and fcf.metric = 'free_cash_flow'
        where coverage.annual_operating_income is distinct from oi.value
           or coverage.annual_operating_income_period_end is distinct from oi.period_end
           or coverage.annual_operating_income_as_of_date is distinct from oi.filed_date
           or coverage.annual_operating_income_source_url is distinct from oi.source_url
           or coverage.annual_capex is distinct from capex.value
           or coverage.annual_capex_period_end is distinct from capex.period_end
           or coverage.annual_capex_as_of_date is distinct from capex.filed_date
           or coverage.annual_capex_source_url is distinct from capex.source_url
           or coverage.annual_fcf is distinct from fcf.value
           or coverage.annual_fcf_period_end is distinct from fcf.period_end
           or coverage.annual_fcf_as_of_date is distinct from fcf.filed_date
           or coverage.annual_fcf_source_url is distinct from fcf.source_url
           or coverage.annual_fcf_input_evidence_ids is distinct from fcf.input_evidence_ids
    )
    union all
    select 'capex_coverage_must_match_primary_project_mart'
    where exists (
        select 1 from actual coverage
        left join expected_capex capex using (entity_id)
        where coverage.capex_project_count is distinct from capex.project_count
          or coverage.capex_capacity_project_count is distinct from capex.capacity_project_count
          or coverage.capex_source_document_count is distinct from capex.source_document_count
          or coverage.latest_capex_announcement_date is distinct from capex.latest_announcement_date
          or coverage.capex_coverage_status is distinct from
              case when capex.entity_id is null then 'no_verified_primary_observation'
                   else 'primary_source_observed' end
    )
    union all
    select 'order_coverage_must_match_primary_reported_source_observations'
    where exists (
        select 1 from actual coverage
        left join expected_orders orders using (entity_id)
        where coverage.reported_order_observations is distinct from orders.reported_order_observations
          or coverage.latest_order_period is distinct from orders.latest_order_period
          or coverage.order_source_urls is distinct from orders.order_source_urls
          or coverage.order_coverage_status is distinct from
              case when orders.entity_id is null then 'no_verified_primary_observation'
                   else 'primary_source_observed' end
    )
)
select issue from violations
