{% set resilience_path = var('semiconductor_research_resilience', '') %}
{% if resilience_path %}
with expected as (
    select coalesce(company.value->>'research_entity_id', company.value->>'id') as entity_id
    from read_text('{{ resilience_path | replace("'", "''") }}') source,
        lateral json_each(source.content::json, '$.companies') company
), actual as (
    select entity_id
    from {{ ref('mart_semiconductor_research_comparison') }}
    where kind = 'db_entities'
)
select expected.entity_id as issue
from expected
left join actual using (entity_id)
where actual.entity_id is null
union all
select 'classification_requires_liquidity_debt_and_stress' as issue
where exists (
    select 1 from {{ ref('mart_semiconductor_research_comparison') }}
    where kind = 'classification' and record->'fields'->>'classification' <> 'incomplete'
      and (not (record->'fields'->'quality'->'required_checks'->>'cash')::boolean
        or not (record->'fields'->'quality'->'required_checks'->>'total_debt')::boolean
        or record->'fields'->'metrics'->>'severe_runway_band' is null)
)
union all
select 'japanese_annual_cash_flow_must_match_coverage' as issue
where exists (
    select 1 from {{ ref('mart_semiconductor_research_comparison') }} c
    join {{ ref('mart_semiconductor_company_research_coverage') }} coverage on coverage.entity_id = c.entity_id
    where c.kind = 'company' and c.entity_id in ('JP:285A', 'JP:8035', 'JP:6857', 'JP:6146')
      and c.record->'annual_history'->0->>'period_end' = coverage.annual_capex_period_end::varchar
      and (abs((c.record->'annual_history'->0->'capital_expenditures'->>'reported_value')::double)
              is distinct from coverage.annual_capex::double
        or (c.record->'annual_history'->0->'free_cash_flow'->>'reported_value')::double
              is distinct from coverage.annual_fcf::double)
)
union all
select 'japanese_equipment_issuers_must_use_the_equipment_peer_group' as issue
where exists (
    select 1 from {{ ref('mart_semiconductor_research_comparison') }}
    where kind = 'company' and entity_id in ('JP:8035', 'JP:6857', 'JP:6146')
      and record->>'role' <> 'semiconductor-equipment'
)
union all
select 'ifrs_usd_cash_must_keep_taxonomy_and_source_hash' as issue
where exists (
    select 1 from read_text('{{ resilience_path | replace("'", "''") }}') source,
        lateral json_each(source.content::json, '$.companies') company
    join {{ ref('mart_semiconductor_research_comparison') }} actual
        on actual.kind = 'company' and actual.entity_id = company.value->>'research_entity_id'
    where company.value->>'taxonomy' = 'ifrs-full'
      and json_array_length(company.value->'years') > 0
      and (actual.record->'annual_history'->0->'cash'->>'taxonomy' is distinct from 'ifrs-full'
        or actual.record->'annual_history'->0->'cash'->>'unit' is distinct from 'USD'
        or coalesce(length(actual.record->'annual_history'->0->'cash'->>'source_payload_sha256'), 0) <> 64)
)
union all
select 'quarter_older_than_annual_must_be_flagged' as issue
where exists (
    select 1 from {{ ref('mart_semiconductor_research_comparison') }} company
    join {{ ref('mart_semiconductor_research_comparison') }} classification using (entity_id)
    where company.kind = 'company' and classification.kind = 'classification'
      and company.record->'quarterly_history'->0->>'period_end' < company.record->'annual_history'->0->>'period_end'
      and not json_contains(classification.record->'fields'->'quality'->'flags', '"quarter_precedes_latest_annual"'::json)
)
{% else %}
select 'semiconductor_research_resilience input is not configured' as issue
where false
{% endif %}
