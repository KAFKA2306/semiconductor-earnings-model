{% set input_path = var('financial_views_input', '') %}
{% if input_path %}
with input as (
    select *
    from read_ndjson(
        '{{ input_path | replace("'", "''") }}',
        columns = {kind: 'VARCHAR', ordinal: 'BIGINT', record: 'JSON'}
    )
), facts as (
    select *, kind = 'primary_fact' as is_primary,
        case when kind <> 'research_fact' then record->>'fiscal_period' end as fiscal_period
    from input where kind in ('primary_fact', 'research_fact', 'manual_fact')
), classified as (
    select *, case
        when record->>'period_start' is null then case when record->>'period_end' is null then 'unknown' else 'instant' end
        when fiscal_period = 'FY' then 'annual'
        when starts_with(fiscal_period, 'Q') then 'quarter'
        else 'duration'
    end as inferred_period_type
    from facts
), observation_fields as (
    select kind, ordinal, json_object(
        'id', case
            when is_primary then to_json('observation:' || left(sha256(concat_ws('|',
                {%- for key in ['issuer_id', 'kind', 'period_start', 'period_end', 'fiscal_period', 'unit', 'source_url', 'accession'] %}
                coalesce(record->>'{{ key }}', ''){{ ',' if not loop.last }}
                {%- endfor %}
            )), 24))
            when json_exists(record, '$.id') then record->'id'
            else error('Research fact requires an ID')
        end,
        'entity_id', case when json_exists(record, '$.issuer_id') then record->'issuer_id' else error('Reported fact requires an issuer ID') end,
        'concept_id', case
            when is_primary then record->'kind'
            when json_exists(record, '$.concept_id') then record->'concept_id'
            else error('Research fact requires a concept ID')
        end,
        'value_type', 'actual',
        'value', case when is_primary then record->'reported_value' else record->'value' end,
        'unit', record->'unit',
        'currency', case when record->>'unit' in ('USD', 'JPY', 'EUR', 'KRW', 'TWD') then record->'unit' end,
        'period_start', record->'period_start', 'period_end', record->'period_end',
        'period_type', case
            when not is_primary and cast(record->'period_type' as varchar) not in ('null', '""', 'false', '0', '0.0', '[]', '{}') then record->'period_type'
            else to_json(inferred_period_type)
        end,
        'fiscal_year', case when is_primary then record->'fiscal_year' end,
        'fiscal_period', case when is_primary then record->'fiscal_period' end,
        'as_of', record->'period_end',
        'observed_at', case when is_primary then record->'retrieved_at' end,
        'filed_at', case when is_primary then record->'filed' end,
        'source_tier', 'primary_regulatory', 'source_name', 'SEC EDGAR',
        'source_url', record->'source_url',
        'source_api_url', case when is_primary then record->'source_api_url' end,
        'document_form', record->'form', 'accession', record->'accession',
        'source_tag', case when is_primary then record->'fact_tag' else record->'xbrl_tag' end
    ) as fields
    from classified where kind <> 'manual_fact'
    union all
    select kind, ordinal, case
        when not json_exists(record, '$.period_type') or record->>'period_type' = 'unknown'
            then json_merge_patch(record, json_object('period_type', inferred_period_type))
        else record
    end as fields
    from classified where kind = 'manual_fact'
), observations as (
    select kind, ordinal, (
        select json_group_object(key, value)
        from (
            select key, value from json_each(fields)
            union all
            select key, value from json_each(coalesce(
                (select record from input where kind = 'observation_defaults'),
                error('Financial observation defaults are required')
            )) as defaults
            where not list_contains(json_keys(fields), defaults.key)
        )
    ) as record
    from observation_fields
)
select kind, ordinal, record
from input where kind not in ('primary_fact', 'research_fact', 'manual_fact')
union all
select 'observation',
    row_number() over (order by case kind when 'research_fact' then 1 when 'primary_fact' then 2 else 3 end, ordinal) - 1,
    record
from observations
{% else %}
select null::varchar as kind, null::bigint as ordinal, null::json as record where false
{% endif %}
