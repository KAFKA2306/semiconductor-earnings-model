with expected as (
    select member.value->>'entity_id' as entity_id
    from read_text('../data/registry/entities.json') source,
        lateral json_each(source.content::json, '$.research_universes') universe,
        lateral json_each(universe.value, '$.members') member
    where universe.value->>'id' = 'semiconductor-research-50'
), actual as (
    select * from {{ ref('mart_semiconductor_company_research_coverage') }}
), expected_ir_annual as (
    select entity_id,
        case when source_unit = 'million' then 1000000 when source_unit = 'thousand' then 1000 else 1 end as expected_unit_scale,
        (max(value) filter (where statement = 'PL' and concept = 'revenue') * expected_unit_scale)::decimal(38, 4) as revenue,
        (max(value) filter (where statement = 'PL' and concept = 'operating_income') * expected_unit_scale)::decimal(38, 4) as operating_income,
        (abs(max(value) filter (where statement = 'CF' and concept = 'property_equipment_purchases')) * expected_unit_scale)::decimal(38, 4) as capital_expenditures,
        ((max(value) filter (where statement = 'CF' and concept = 'operating_cf')
          - abs(max(value) filter (where statement = 'CF' and concept = 'property_equipment_purchases'))) * expected_unit_scale)::decimal(38, 4) as free_cash_flow,
        current_end::date as period_end,
        source_date::date as as_of_date,
        source_url
    from {{ ref('stg_earnings_ledger__statement_facts') }}
    where nullif(trim(entity_id), '') is not null
      and comparison_basis is null
      and disclosure_status is distinct from 'not_disclosed'
      and statement in ('PL', 'CF')
      and "end" = current_end
      and nullif(trim(source_url), '') is not null
      and length(source_sha256) = 64
    group by entity_id, source_id, source_url, source_sha256, source_date, current_end, source_unit
    qualify row_number() over (partition by entity_id order by current_end::date desc, source_date::date desc, source_id desc) = 1
), expected_facts as (
    select count(*) as fact_count
    from expected
    left join {{ ref('mart_company_revenue_latest') }} revenue using (entity_id)
    left join expected_ir_annual ir using (entity_id)
    where coalesce(revenue.latest_annual_revenue, ir.revenue) is not null
), expected_capex as (
    select capex.entity_id, capex.project_count, capex.capacity_project_count,
        capex.source_document_count, capex.latest_announcement_date
    from {{ ref('mart_capex_company_coverage') }} capex
    join expected using (entity_id)
), expected_financial as (
    select sec.entity_id, sec.metric, sec.value, sec.period_end, sec.filed_date, sec.source_url
    from {{ ref('mart_verified_sec_financial_actuals') }} sec
    left join expected_ir_annual ir using (entity_id)
    where sec.metric in ('operating_income', 'capital_expenditures', 'free_cash_flow')
      and (ir.period_end is null or sec.period_end >= ir.period_end
        or case sec.metric when 'operating_income' then ir.operating_income
            when 'capital_expenditures' then ir.capital_expenditures when 'free_cash_flow' then ir.free_cash_flow end is null)
    union all
    select ir.entity_id, m.metric,
        case m.metric
            when 'operating_income' then ir.operating_income
            when 'capital_expenditures' then ir.capital_expenditures
            when 'free_cash_flow' then ir.free_cash_flow
        end as value,
        ir.period_end,
        ir.as_of_date as filed_date,
        ir.source_url
    from expected_ir_annual ir
    cross join (values ('operating_income'), ('capital_expenditures'), ('free_cash_flow')) m(metric)
    where not exists (
        select 1 from {{ ref('mart_verified_sec_financial_actuals') }} sec
        where sec.entity_id = ir.entity_id and sec.metric = m.metric and sec.period_end >= ir.period_end
    )
      and case m.metric
          when 'operating_income' then ir.operating_income
          when 'capital_expenditures' then ir.capital_expenditures
          when 'free_cash_flow' then ir.free_cash_flow
      end is not null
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
    select 'revenue_as_of_date_must_match_verified_primary_filing_date'
    where exists (
        select 1 from actual coverage
        left join {{ ref('mart_company_revenue_latest') }} revenue using (entity_id)
        left join expected_ir_annual ir using (entity_id)
        where coverage.annual_revenue_status = 'covered'
          and coverage.as_of_date is distinct from case
              when ir.revenue is not null and ir.period_end > revenue.latest_annual_period_end then ir.as_of_date
              else coalesce(revenue.latest_annual_filed_date, ir.as_of_date) end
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
                or annual_operating_income_as_of_date is null
                or annual_operating_income_unit not in ('USD', 'EUR', 'TWD', 'JPY', 'KRW')
                or annual_operating_income_currency is distinct from annual_operating_income_unit
                or annual_operating_income_source_url is null or annual_operating_income_source_url not like 'https://%'
                or annual_operating_income_filing_url is null or annual_operating_income_filing_url not like 'https://%'
                or annual_operating_income_accession is null or annual_operating_income_concept is null
                or annual_operating_income_evidence_id is null or annual_operating_income_source_payload_sha256 is null
                or length(annual_operating_income_source_payload_sha256) <> 64))
           or (annual_capex_status = 'covered' and
              (annual_capex is null or annual_capex_period_end is null or annual_capex_as_of_date is null
                or annual_capex_unit not in ('USD', 'EUR', 'TWD', 'JPY', 'KRW')
                or annual_capex_currency is distinct from annual_capex_unit
                or annual_capex_source_url is null or annual_capex_source_url not like 'https://%'
                or annual_capex_filing_url is null or annual_capex_filing_url not like 'https://%'
                or annual_capex_accession is null or annual_capex_concept is null
                or annual_capex_evidence_id is null or annual_capex_source_payload_sha256 is null
                or length(annual_capex_source_payload_sha256) <> 64))
           or (annual_fcf_status = 'covered' and
              (annual_fcf is null or annual_fcf_period_end is null or annual_fcf_as_of_date is null
                or annual_fcf_unit not in ('USD', 'EUR', 'TWD', 'JPY', 'KRW')
                or annual_fcf_currency is distinct from annual_fcf_unit
                or annual_fcf_source_url is null or annual_fcf_source_url not like 'https://%'
                or annual_fcf_filing_url is null or annual_fcf_filing_url not like 'https://%'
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
           or (coverage.annual_operating_income_status <> 'not_disclosed' and
                (coverage.annual_operating_income_period_end is distinct from oi.period_end
                 or coverage.annual_operating_income_as_of_date is distinct from oi.filed_date
                 or coverage.annual_operating_income_source_url is distinct from oi.source_url))
           or coverage.annual_capex is distinct from capex.value
           or (coverage.annual_capex_status <> 'not_disclosed' and
                (coverage.annual_capex_period_end is distinct from capex.period_end
                 or coverage.annual_capex_as_of_date is distinct from capex.filed_date
                 or coverage.annual_capex_source_url is distinct from capex.source_url))
           or coverage.annual_fcf is distinct from fcf.value
           or (coverage.annual_fcf_status <> 'capex_input_not_disclosed' and
                (coverage.annual_fcf_period_end is distinct from fcf.period_end
                 or coverage.annual_fcf_as_of_date is distinct from fcf.filed_date
                 or coverage.annual_fcf_source_url is distinct from fcf.source_url))
     )
    union all
    select 'annual_non_disclosure_requires_same_period_primary_evidence'
    where exists (
        select 1
        from actual a
        cross join lateral (values
          ('PL', 'operating_income', a.annual_operating_income_status = 'not_disclosed',
           a.annual_operating_income_period_end, a.annual_operating_income_as_of_date,
           a.annual_operating_income_unit, a.annual_operating_income_source_url,
           a.annual_operating_income_filing_url, a.annual_operating_income_source_payload_sha256),
          ('CF', 'property_equipment_purchases', a.annual_capex_status = 'not_disclosed',
           a.annual_capex_period_end, a.annual_capex_as_of_date,
           a.annual_capex_unit, a.annual_capex_source_url,
           a.annual_capex_filing_url, a.annual_capex_source_payload_sha256),
          ('CF', 'property_equipment_purchases', a.annual_fcf_status = 'capex_input_not_disclosed',
           a.annual_fcf_period_end, a.annual_fcf_as_of_date,
           a.annual_fcf_unit, a.annual_fcf_source_url,
           a.annual_fcf_filing_url, a.annual_fcf_source_payload_sha256)
        ) n(statement, concept, verified_missing, period_end, filed_date, unit, source_url, filing_url, source_sha256)
        where n.verified_missing
          and (n.unit is not null or n.period_end is distinct from a.period_end or not exists (
                select 1 from {{ ref('stg_earnings_ledger__statement_facts') }} s
                where s.entity_id = a.entity_id and s.disclosure_status = 'not_disclosed'
                  and s.statement = n.statement and s.concept = n.concept and s.value is null
                  and s."end"::date = a.period_end and s."end" = s.current_end and s.assurance = '監査済み'
                  and date_diff('day',s.start::date,s."end"::date) between 330 and 400
                  and s.source_date::date = n.filed_date
                  and s.source_url = n.source_url
                  and s.update_url = n.filing_url
                  and s.source_sha256 = n.source_sha256
            ))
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
