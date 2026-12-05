{% set export_path = var('financial_views_export', '') %}
{{ config(post_hook=[
    "copy (select kind, record from {{ this }} " ~
      "order by kind, first_key, second_key, case when kind = 'observation' then record->>'concept_id' end, " ~
      "case when kind = 'observation' then record->>'id' end, ordinal) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    select * from {{ ref('stg_financial_database__view_inputs') }}
), observations as (
    select ordinal, record, record->>'entity_id' as first_key,
        coalesce(record->>'period_end', '') as second_key,
        'source:' || left(sha256(nullif(record->>'source_url', '')), 24) as source_id
    from {{ ref('int_financial_observations') }}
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
), latest_actuals as (
    select 'latest_actuals' as kind, record, ordinal,
        record->>'entity_id' as first_key, record->>'concept_id' as second_key
    from {{ ref('int_financial_observations') }}
    where (record->>'value_type') = 'actual'
    qualify row_number() over (
        partition by first_key, second_key
        order by coalesce(record->>'period_end', '') desc,
            coalesce(record->>'filed_at', '') desc,
            coalesce(try_cast(record->>'revision' as integer), 0) desc, record->>'id', ordinal
    ) = 1
), latest_metrics as (
    select 'latest_metrics' as kind, record, ordinal,
        record->>'issuer_id' as first_key, record->>'metric_id' as second_key
    from input
    where kind = 'metric'
    qualify row_number() over (
        partition by first_key, second_key
        order by coalesce(record->>'period_end', '') desc, ordinal
    ) = 1
), entity_lookup as (
    select 'entity_lookup' as kind,
        json_object('id', record->>'id', 'name', record->>'name',
            'ticker', record->>'ticker', 'role', record->>'role') as record,
        ordinal, record->>'id' as first_key, '' as second_key
    from input
    where kind = 'entity'
), nand_inputs as (
    select ordinal, json_object(
        {%- for key in ['id', 'value', 'value_low', 'value_high', 'unit', 'value_type', 'reported_text',
            'source_url', 'as_of', 'quality_flags', 'comparison_result'] %}
        '{{ key }}', record->'{{ key }}'{{ ', ' if not loop.last }}
        {%- endfor %}
    ) as compact, record->>'entity_id' as entity_id, record->>'period_end' as period_end,
        record->>'concept_id' as concept, record->>'value_type' as value_type
    from {{ ref('int_financial_observations') }}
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
)
select * from latest_actuals
union all
select * replace (coalesce(first_key, '') as first_key, coalesce(second_key, '') as second_key) from latest_metrics
union all
select * from entity_lookup
union all
select * from nand_comparisons

union all
select * from sources
union all
select 'observation' as kind,
    case when source_id is null then record
        else json_merge_patch(record, json_object('source_id', source_id)) end as record,
    ordinal, first_key, second_key
from observations
