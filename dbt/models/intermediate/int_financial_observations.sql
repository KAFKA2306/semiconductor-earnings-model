{% set export_path = var('financial_observations_export', '') %}
{{ config(post_hook=[
    "copy (select kind, record from {{ this }} order by record->>'entity_id', coalesce(record->>'period_end', ''), record->>'concept_id', record->>'id') to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with scored as (
    select kind, ordinal, record, (
        select count(*)
        from json_each(record)
        where cast(value as varchar) not in ('null', '""', '[]', '{}')
    ) as completeness
    from {{ ref('stg_financial_database__view_inputs') }}
    where kind = 'observation'
)
select kind, ordinal, record
from scored
qualify row_number() over (
    partition by record->>'entity_id', record->>'concept_id', record->>'value_type',
        record->>'period_start', record->>'period_end', record->>'fiscal_period',
        record->>'scope', record->>'segment', record->>'geography', record->>'unit',
        record->>'source_url', record->>'accession',
        case when json_exists(record, '$.revision') then record->>'revision' else '0' end
    order by completeness desc, ordinal
) = 1
