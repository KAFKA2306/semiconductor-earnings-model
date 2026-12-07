{% set export_path = var('financial_views_export', '') %}
{% set export_query -%}
with grouped as (
    select kind, list(record order by first_key, second_key,
        case when kind = 'observation' then record->>'concept_id' end,
        case when kind = 'observation' then record->>'id' end, ordinal) as records
    from {{ '{{ this }}' }}
    group by kind
), sections as (
    select coalesce(map(list(kind), list(records)), map()) as records from grouped
)
select
    coalesce(records['entity'], []::json[]) as entities,
    coalesce(records['source'], []::json[]) as sources,
    coalesce(records['observation'], []::json[]) as observations,
    coalesce(records['evidence_edge'], []::json[]) as evidence_edges,
    json_object(
        {% for kind in ['latest_actuals','workbench_history','latest_metrics','nand_kpi_comparisons'] %}
        '{{ kind }}', coalesce(records['{{ kind }}'], []::json[]),
        {% endfor %}
        'entity_lookup', case when len(records['entity_lookup']) = 1 then records['entity_lookup'][1]
            else error('Financial database requires one entity lookup') end,
        'recipes', '[
            {"id": "latest_company_snapshot", "inputs": ["entity_id"], "uses": ["latest_actuals", "latest_metrics", "evaluations"]},
            {"id": "earnings_comparison", "inputs": ["entity_id", "period_end"], "comparisons": ["yoy", "qoq", "vs_company_guidance", "vs_analyst_consensus"]},
            {"id": "capex_roi_review", "inputs": ["entity_id"], "uses": ["capital_expenditures", "operating_cash_flow", "free_cash_flow", "revenue", "depreciation_amortization", "remaining_performance_obligations"]},
            {"id": "semiconductor_cycle_review", "inputs": ["entity_id"], "uses": ["revenue", "operating_margin", "inventory", "memory_asp_change", "bit_shipments_change", "fab_utilization", "backlog"]},
            {"id": "downside_resilience", "inputs": ["entity_id", "scenario_id"], "uses": ["liquid_reserve", "total_debt", "free_cash_flow", "evaluations"]}
        ]'::json
    ) as views,
    case when len(records['audit']) = 1 then records['audit'][1]
        else error('Financial database requires one audit') end as audit
from sections
{%- endset %}
{{ config(post_hook=[
    "copy (" ~ export_query ~ ") to '" ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    select * from {{ ref('stg_financial_database__view_inputs') }}
), derived as (
    select record, row_number() over (order by kind = 'year' desc, row_order, date_order) as ordinal
    from {{ ref('int_nand_kpi_changes') }}
), candidates as (
    select kind, ordinal, record from {{ ref('int_financial_observations') }}
    union all
    select 'observation', ordinal + (select count(*) from input where kind = 'observation'), record
    from derived
), accepted as (
    {{ distinct_financial_observations('candidates') }}
), evidence_edges as (
    select 'evidence_edge' as kind, record, ordinal, '1' as first_key, '' as second_key
    from input where kind = 'research_evidence_edge'
    union all
    select 'evidence_edge',
        json_object('from_id', d.record->'id', 'relationship', 'derived_from', 'to_id', evidence.value) as record,
        row_number() over (order by d.ordinal, cast(evidence.key as bigint)) as ordinal,
        '2', ''
    from derived d, lateral json_each(d.record->'evidence_ids') as evidence
), observations as (
    select ordinal, case
        when coalesce(json_type(record->'id'), 'NULL') <> 'VARCHAR'
            then error('Observation requires a string ID')
        when count(*) over (partition by record->>'id') > 1
            then error('Observation IDs are not unique')
        else record end as record,
        record->>'entity_id' as first_key,
        coalesce(record->>'period_end', '') as second_key,
        'source:' || left(sha256(nullif(record->>'source_url', '')), 24) as source_id
    from accepted
), sources as (
    select 'source' as kind,
        json_object('id', source_id, 'name', record->'source_name', 'tier', record->'source_tier',
            'url', record->'source_url', 'api_url', record->'source_api_url',
            'document_form', record->'document_form', 'accession', record->'accession') as record,
        ordinal, source_id as first_key, '' as second_key
    from observations
    where source_id is not null
    qualify row_number() over (
        partition by source_id
        order by observations.first_key, observations.second_key,
            observations.record->>'concept_id', observations.record->>'id', ordinal
    ) = 1
), sourced_observations as (
    select 'observation' as kind,
        case when source_id is null then record
            else json_merge_patch(record, json_object('source_id', source_id)) end as record,
        ordinal, first_key, second_key
    from observations
), latest_actuals as (
    select 'latest_actuals' as kind, record, ordinal,
        record->>'entity_id' as first_key, record->>'concept_id' as second_key
    from sourced_observations
    where (record->>'value_type') = 'actual'
    qualify row_number() over (
        partition by record->>'entity_id', record->>'concept_id'
        order by coalesce(record->>'period_end', '') desc,
            coalesce(record->>'filed_at', '') desc,
            coalesce(try_cast(record->>'revision' as integer), 0) desc, record->>'id', ordinal
    ) = 1
), history_candidates as (
    select ordinal, record, record->>'entity_id' as entity_id, record->>'concept_id' as concept_id,
        coalesce(nullif(record->>'period_end', ''), record->>'as_of', '') as chart_date,
        coalesce(record->>'period_end', '') as observation_date
    from observations
    where record->>'value_type' = 'actual' and record->>'value' is not null
    qualify row_number() over (
        partition by entity_id, concept_id
        order by chart_date desc, observation_date desc, record->>'id' desc, ordinal desc
    ) <= 12
), workbench_history as (
    select 'workbench_history' as kind,
        json_object('entity_id', entity_id, 'concept_id', concept_id, 'history',
            list(json_object('id', record->'id', 'period_end', chart_date, 'value', record->'value',
                'unit', record->'unit', 'source_url', record->'source_url',
                'source_tier', record->'source_tier', 'value_type', record->'value_type')
                order by chart_date, observation_date, record->>'id', ordinal)) as record,
        0::bigint as ordinal, entity_id as first_key, concept_id as second_key
    from history_candidates
    group by entity_id, concept_id
), latest_metrics as (
    select 'latest_metrics' as kind, record, ordinal,
        record->>'issuer_id' as first_key, record->>'metric_id' as second_key
    from input
    where kind = 'metric'
    qualify row_number() over (
        partition by first_key, second_key
        order by coalesce(record->>'period_end', '') desc, ordinal
    ) = 1
), primary_entities as (
    select ordinal, record->>'id' as entity_id,
        json_object('id', record->'id', 'type', 'issuer', 'name', record->'name',
            'ticker', record->'ticker', 'cik', record->'cik', 'class', record->'class',
            'role', record->'role', 'peer_group_id', null, 'availability', record->'availability') as record
    from input
    where kind = 'primary_entity'
    qualify row_number() over (partition by entity_id order by ordinal desc) = 1
), entity_patches as (
    select ordinal, entity_id, record, 1 as precedence from primary_entities
    union all
    select ordinal, record->>'id', record, case when kind = 'research_entity' then 2 else 3 end
    from input
    where kind in ('research_entity', 'industry_entity')
    union all
    select 0, 'micron', '{"industry_peer_group_ids":["nand-manufacturers"]}'::json, 4
    where exists (
        select 1 from input
        where kind in ('primary_entity', 'research_entity', 'industry_entity') and record->>'id' = 'micron'
    )
    union all
    select distinct 0, record->>'id', '{"type":"issuer"}'::json, 0
    from input
    where kind in ('research_entity', 'industry_entity')
), entity_fields as (
    select entity_id, field.key, field.value
    from entity_patches, lateral json_each(record) as field
    where precedence = 1 or cast(field.value as varchar) <> 'null'
    qualify row_number() over (partition by entity_id, field.key order by precedence desc, ordinal desc) = 1
), entity_records as (
    select 'entity' as kind, json_group_object(key, value) as record,
        0::bigint as ordinal, entity_id as first_key, '' as second_key
    from entity_fields
    group by entity_id
), entity_lookup as (
    select 'entity_lookup' as kind,
        coalesce(json_group_object(first_key, json_object('name', record->>'name',
            'ticker', record->>'ticker', 'role', record->>'role')), '{}'::json) as record,
        0::bigint as ordinal, '' as first_key, '' as second_key
    from entity_records
), coverage_counts as (
    select first_key as entity_id, count(*) as observation_count,
        count(*) filter (where record->>'value_type' = 'actual') as actual_count,
        max(nullif(second_key, '')) as latest_period_end
    from observations
    group by first_key
), audit_context as (
    select cast(record->>'generated_date' as date) as generated_date
    from input where kind = 'audit_context'
), coverage_age as (
    select e.first_key as entity_id, coalesce(c.observation_count, 0) as observation_count,
        coalesce(c.actual_count, 0) as actual_count, c.latest_period_end,
        date_diff('day', cast(c.latest_period_end as date), a.generated_date) as age_days
    from entity_records e
    left join coverage_counts c on c.entity_id = e.first_key
    cross join audit_context a
), audit_coverage as (
    select 'audit_coverage' as kind,
        json_object('entity_id', entity_id, 'observation_count', observation_count,
            'actual_count', actual_count, 'latest_period_end', latest_period_end,
            'age_days', age_days, 'status', case when age_days is null or age_days > 550
                then 'stale' else 'current' end) as record,
        0::bigint as ordinal, entity_id as first_key, '' as second_key
    from coverage_age
), audit_summary as (
    select 'audit_summary' as kind,
        json_object('generated_date', generated_date, 'entities', (select count(*) from entity_records),
            'observations', o.total, 'metrics', (select count(*) from input where kind = 'metric'),
            'actual_observations', o.actuals, 'manual_observations', o.manual,
            'concepts_populated', o.concepts) as record,
        0::bigint as ordinal, '' as first_key, '' as second_key
    from audit_context cross join (
        select count(*) as total,
            count(*) filter (where record->>'value_type' = 'actual') as actuals,
            count(*) filter (where (record->>'source_tier') is distinct from 'primary_regulatory') as manual,
            count(distinct coalesce(cast(record->'concept_id' as varchar), 'null')) as concepts
        from observations
    ) o
), catalogue as (
    select distinct record->>'id' as concept_id from input where kind = 'audit_concept'
), observation_checks as (
    select o.record, e.first_key is null as unknown_entity,
        c.concept_id is null as uncatalogued_concept,
        coalesce(o.record->>'source_url', '') = '' as missing_source_url,
        row_number() over (order by o.first_key, o.second_key,
            o.record->>'concept_id', o.record->>'id', o.ordinal) as row_order
    from sourced_observations o
    left join entity_records e on e.first_key = o.first_key
    left join catalogue c on c.concept_id = (o.record->>'concept_id')
), nand_inputs as (
    select ordinal, json_object(
        {%- for key in ['id', 'value', 'value_low', 'value_high', 'unit', 'value_type', 'reported_text',
            'source_url', 'as_of', 'quality_flags', 'comparison_result'] %}
        '{{ key }}', record->'{{ key }}'{{ ', ' if not loop.last }}
        {%- endfor %}
    ) as compact, record->>'entity_id' as entity_id, record->>'period_end' as period_end,
        record->>'concept_id' as concept, record->>'value_type' as value_type
    from accepted
    where record->>'period_end' is not null
      and record->>'concept_id' in ('nand_asp_change_qoq', 'nand_bit_shipments_change_qoq',
          'nand_asp_change_yoy', 'nand_bit_shipments_change_yoy',
          'nand_asp_vs_company_guidance', 'nand_bit_shipments_vs_company_guidance')
    qualify row_number() over (
        partition by entity_id, period_end, concept, value_type
        order by record->>'id' desc, ordinal desc
    ) = 1
), nand_pivots as (
    select entity_id, period_end, indicator,
        any_value(compact) filter (where concept = prefix || '_change_qoq' and value_type = 'actual') as actual,
        any_value(compact) filter (where concept = prefix || '_change_qoq' and value_type = 'company_guidance') as guidance,
        any_value(compact) filter (where concept = prefix || '_change_yoy' and value_type = 'internal_estimate') as yoy,
        any_value(compact) filter (where concept = prefix || '_vs_company_guidance' and value_type = 'internal_estimate') as comparison
    from nand_inputs cross join (values ('asp', 'nand_asp'), ('bit_shipments', 'nand_bit_shipments')) as names(indicator, prefix)
    group by entity_id, period_end, indicator
), nand_indicators as (
    select entity_id, period_end, indicator, actual is not null as has_actual,
        json_object(
            'qoq_actual', actual,
            'yoy_derived', yoy,
            'company_guidance', guidance,
            'vs_company_guidance', comparison,
            'guidance_status', case when guidance is not null and comparison is not null
                then 'comparable' else 'not_disclosed_or_not_comparable' end
        ) as summary
    from nand_pivots
), nand_comparisons as (
    select 'nand_kpi_comparisons' as kind,
        json_object('entity_id', entity_id, 'period_end', period_end,
            'asp', any_value(summary) filter (where indicator = 'asp'),
            'bit_shipments', any_value(summary) filter (where indicator = 'bit_shipments')) as record,
        0::bigint as ordinal, entity_id as first_key, period_end as second_key
    from nand_indicators
    group by entity_id, period_end
    having bool_or(has_actual)
), nand_actuals as (
    select record, row_number() over (
        order by first_key, second_key, record->>'concept_id', record->>'id', ordinal
    ) as row_order
    from sourced_observations
    where record->>'value_type' = 'actual'
      and record->>'concept_id' in ('nand_asp_change_qoq', 'nand_bit_shipments_change_qoq')
), nand_issues as (
    select 'nand_issue' as kind,
        json_object('severity', 'error', 'code', 'nand_kpi_actuals_missing') as record,
        0::bigint as ordinal, '' as first_key, '' as second_key
    where not exists (select 1 from nand_actuals)
    union all
    select 'nand_issue', json_object('severity', 'error', 'code', problem.code, 'record_id', a.record->'id'),
        a.row_order * 2 + problem.position, '', ''
    from nand_actuals a
    cross join lateral (
        select 0 as position, 'nand_reported_text_missing' as code
        where coalesce(a.record->>'reported_text', '') = ''
        union all
        select 1, 'nand_normalization_policy_missing'
        where coalesce(a.record->>'normalization_method', '') = ''
          and json_contains(a.record->'quality_flags', '"normalized_qualitative_band"'::json)
    ) problem
    union all
    select 'nand_issue', json_object('severity', 'warning',
            'code', warning.code, 'entity_id', n.first_key, 'period_end', n.second_key),
        warning.position, n.first_key, n.second_key
    from nand_comparisons n
    cross join (values
        (0, 'asp', 'nand_asp_guidance_not_disclosed'),
        (1, 'bit_shipments', 'nand_bit_guidance_not_disclosed')
    ) as warning(position, indicator, code)
    where json_type(n.record, '$.' || warning.indicator || '.qoq_actual') = 'OBJECT'
      and json_type(n.record, '$.' || warning.indicator || '.company_guidance') = 'NULL'
), nand_counts as (
    select 'nand_counts' as kind,
        json_object('nand_actual_observations', (select count(*) from nand_actuals),
            'nand_derived_observations', (select count(*) from derived),
            'nand_comparison_periods', (select count(*) from nand_comparisons)) as record,
        0::bigint as ordinal, '' as first_key, '' as second_key
), audit_issues as (
    select 0 as section, '' as first_key, '' as second_key, o.row_order * 3 + v.position as ordinal,
        case when v.position = 1 then
            json_object('severity', 'warning', 'code', v.code, 'record_id', o.record->'id',
                'concept_id', o.record->'concept_id')
        else json_object('severity', 'error', 'code', v.code, 'record_id', o.record->'id') end as record
    from observation_checks o
    cross join lateral (values
        (0, 'unknown_entity', o.unknown_entity), (1, 'uncatalogued_concept', o.uncatalogued_concept),
        (2, 'missing_source_url', o.missing_source_url)
    ) v(position, code, present)
    where v.present
    union all
    select 1, c.first_key, '', 0, json_object('severity', 'warning',
        'code', 'stale_or_missing_public_entity', 'entity_id', c.first_key, 'age_days', c.record->'age_days')
    from audit_coverage c join entity_records e using (first_key)
    where c.record->>'status' = 'stale' and e.record->>'class' = 'public'
    union all
    select 2, first_key, second_key, ordinal, record from nand_issues
), issue_totals as (
    select count(*) filter (where record->>'severity' = 'error') as errors,
        count(*) filter (where record->>'severity' = 'warning') as warnings,
        coalesce(list(record order by section, first_key, second_key, ordinal), []) as issues
    from audit_issues
), audit as (
    select 'audit' as kind,
        json_object('status', case when i.errors = 0 then 'PASS' else 'FAIL' end,
            'generated_date', a.record->'generated_date',
            'entity_coverage', (select coalesce(list(record order by first_key), []) from audit_coverage),
            'issues', i.issues, 'counts', json_merge_patch(a.record, n.record,
                json_object('generated_date', null, 'concepts_catalogued', (select count(*) from catalogue),
                    'errors', i.errors, 'warnings', i.warnings))) as record,
        0::bigint as ordinal, '' as first_key, '' as second_key
    from audit_summary a cross join nand_counts n cross join issue_totals i
)
select * from latest_actuals
union all
select * from workbench_history
union all
select * replace (coalesce(first_key, '') as first_key, coalesce(second_key, '') as second_key) from latest_metrics
union all
select * from entity_lookup
union all
select * from entity_records
union all
select * from nand_comparisons

union all
select * from sources
union all
select * from sourced_observations
union all
select * from evidence_edges
union all
select * from audit
