{% set input_path = var('financial_views_input', '') %}
{% if input_path %}
with input as (
    select *
    from read_ndjson(
        '{{ input_path | replace("'", "''") }}',
        columns = {kind: 'VARCHAR', ordinal: 'BIGINT', record: 'JSON'}
    )
), research_fields as (
    select ordinal, json_object(
        'id', case when json_exists(record, '$.id') then record->'id' else error('Research fact requires an ID') end,
        'entity_id', case when json_exists(record, '$.issuer_id') then record->'issuer_id' else error('Research fact requires an issuer ID') end,
        'concept_id', case when json_exists(record, '$.concept_id') then record->'concept_id' else error('Research fact requires a concept ID') end,
        'value_type', 'actual', 'value', record->'value', 'unit', record->'unit',
        'currency', case when record->>'unit' in ('USD', 'JPY', 'EUR', 'KRW', 'TWD') then record->'unit' end,
        'period_start', record->'period_start', 'period_end', record->'period_end',
        'period_type', case
            when cast(record->'period_type' as varchar) not in ('null', '""', 'false', '0', '0.0', '[]', '{}') then record->'period_type'
            when record->>'period_start' is not null then to_json('duration'::varchar)
            when record->>'period_end' is not null then to_json('instant'::varchar)
            else to_json('unknown'::varchar)
        end,
        'as_of', record->'period_end', 'source_tier', 'primary_regulatory', 'source_name', 'SEC EDGAR',
        'source_url', record->'source_url', 'document_form', record->'form',
        'accession', record->'accession', 'source_tag', record->'xbrl_tag'
    ) as fields
    from input
    where kind = 'research_fact'
), research_observations as (
    select 'observation' as kind, ordinal, (
        select json_group_object(key, value)
        from (
            select key, value from json_each(fields)
            union all
            select key, value from json_each(coalesce(
                (select record from input where kind = 'observation_defaults'),
                error('Research observation defaults are required')
            )) as defaults
            where not list_contains(json_keys(fields), defaults.key)
        )
    ) as record
    from research_fields
)
select kind,
    ordinal + case when kind = 'observation' then (select count(*) from research_fields) else 0 end as ordinal,
    record
from input
where kind <> 'research_fact'
union all
select * from research_observations
{% else %}
select null::varchar as kind, null::bigint as ordinal, null::json as record where false
{% endif %}
