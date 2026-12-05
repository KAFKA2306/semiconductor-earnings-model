{% set input_path = var('earnings_publication_input', '') %}
{% set export_path = var('earnings_publication_export', '') %}
{{ config(post_hook=[
    "copy (select * exclude (ordinal) from {{ this }} order by ordinal) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with fresh_events as (
    {% if input_path %}
    select *
    from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', record: 'JSON'})
    {% else %}
    select null::bigint as ordinal, null::json as record where false
    {% endif %}
)
select ordinal,
    record->'event_id' as event_id,
    record->'company_id' as company_id,
    record->'company_name' as company_name,
    record->'document_type' as document_type,
    record->'published_at' as published_at,
    record->'source_url' as source_url,
    record->'freshness' as freshness
from fresh_events
