{% set input_path = var('earnings_publication_input', '') %}
{% set export_path = var('earnings_publication_export', '') %}
{% set run_at = var('earnings_publication_run_at', '') %}
{% if input_path and not run_at %}{{ exceptions.raise_compiler_error("earnings_publication_run_at is required") }}{% endif %}
{% set export_query %}
copy (
    select coalesce(list(record order by ordinal) filter (where disposition = 'publish'), []) as events,
        count(*) filter (where disposition = 'expired') as expired_total,
        first(struct_pack(disposition := disposition, event_id := record->'event_id') order by ordinal)
            filter (where disposition in ('future', 'invalid')) as rejected
    from {% raw %}{{ this }}{% endraw %}
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with input as (
    {% if input_path %}
    select *
    from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', published_utc: 'TIMESTAMP', record: 'JSON'})
    {% else %}
    select null::bigint as ordinal, null::timestamp as published_utc, null::json as record where false
    {% endif %}
), classified as (
    select *,
        case
            when published_utc is null then 'invalid'
            {% if run_at %}
            when published_utc > '{{ run_at | replace("'", "''") }}'::timestamp then 'future'
            when published_utc < '{{ run_at | replace("'", "''") }}'::timestamp - interval '24 hours' then 'expired'
            {% endif %}
            else 'publish'
        end as disposition
    from input
)
select ordinal, disposition,
    case when disposition = 'publish' then json_object(
        'event_id', record->'event_id',
        'company_id', record->'company_id',
        'company_name', record->'company_name',
        'document_type', record->'document_type',
        'published_at', record->'published_at',
        'source_url', record->'source_url',
        'freshness', record->'freshness'
    ) else json_object('event_id', record->'event_id') end as record
from classified
