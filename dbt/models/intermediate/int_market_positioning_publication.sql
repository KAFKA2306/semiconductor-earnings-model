{% set path = var('market_publication_input', '') %}
{% set output = var('market_publication_export', '') %}
{{ config(post_hook=[
    "copy (select ordinal, series, is_latest from {{ this }} order by entity, metric, observed_date, source_id) to '"
      ~ (output | replace("'", "''")) ~ "' (format json, array true)"
] if output else []) }}

with incoming as (
{% if var('market_merge_source', false) %}
    select (j.value->>'ordinal')::bigint as ordinal, j.value->>'entity' as entity,
        j.value->>'metric' as metric, j.value->>'observed_date' as observed_date,
        j.value->>'source_id' as source_id
    from market_positioning_input, lateral json_each(doc) as j
{% elif path %}
    select * from read_ndjson('{{ path | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', entity: 'VARCHAR', metric: 'VARCHAR',
            observed_date: 'VARCHAR', source_id: 'VARCHAR'})
{% else %}
    select null::bigint as ordinal, null::varchar as entity, null::varchar as metric,
        null::varchar as observed_date, null::varchar as source_id where false
{% endif %}
), merged as (
    select *, entity || '::' || metric as series
    from incoming
    qualify row_number() over (
        partition by entity, metric, observed_date, source_id order by ordinal desc
    ) = 1
)
{% if var('market_merge_source', false) %}
{% set first_new = var('market_first_new_ordinal', none) %}
select ordinal, row_number() over (order by entity, metric, observed_date, source_id) as source_order,
    count(*) filter (where source_id = 'sia_wsts_monthly_sales'
        and ordinal >= {{ 'null' if first_new is none else first_new | int }}) over () as new_sia_count
from merged
{% else %}
select *, row_number() over (
    partition by series order by observed_date desc, entity, metric, source_id, ordinal
) = 1 as is_latest
from merged
{% endif %}
