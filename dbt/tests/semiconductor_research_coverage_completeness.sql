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
    select 'other_financial_metrics_must_not_be_filled_without_primary_extraction'
    where exists (select 1 from actual where annual_operating_income is not null
        or annual_capex is not null or annual_fcf is not null)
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
