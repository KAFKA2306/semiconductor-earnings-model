{% set input_path = var('financial_views_input', '') %}
{% if input_path %}
select *
from read_ndjson(
    '{{ input_path | replace("'", "''") }}',
    columns = {kind: 'VARCHAR', ordinal: 'BIGINT', record: 'JSON'}
)
{% else %}
select null::varchar as kind, null::bigint as ordinal, null::json as record where false
{% endif %}
