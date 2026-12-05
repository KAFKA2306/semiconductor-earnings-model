{% macro distinct_financial_observations(relation) %}
with scored as (
    select kind, ordinal, record, (
        select count(*)
        from json_each(record)
        where cast(value as varchar) not in ('null', '""', '[]', '{}')
    ) as completeness
    from {{ relation }}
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
{% endmacro %}
