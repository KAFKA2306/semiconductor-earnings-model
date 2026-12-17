{% set input = var('earnings_history_input', '') %}
{% set destination = var('earnings_history_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }}) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}
with source as (
    {% if input %}
    select content from read_text('{{ input | replace("'", "''") }}')
    {% else %}
    select ''::varchar as content
    {% endif %}
), lines as (
    select row_number() over (order by line_number) as ordinal, line::json as record
    from source, unnest(string_split(
        regexp_replace(content, '\r\n|[\r\x0b\x0c\x1c-\x1e\x{0085}\x{2028}\x{2029}]', chr(10), 'g'),
        chr(10)
    )) with ordinality as rows(line, line_number)
    where not regexp_full_match(line, '[\x09-\x0d\x1c-\x20\x{0085}\p{Z}]*')
), dates as (
    select ordinal,
        coalesce(record->>'report_date', '') as report_date,
        coalesce(record->>'published_at', '') as published_at
    from lines
)
select
    (select sha256(content) from source) as source_sha256,
    coalesce(list(ordinal order by report_date, published_at, ordinal), []::bigint[]) as history,
    coalesce(list(ordinal order by report_date desc, published_at desc, ordinal), []::bigint[]) as latest
from dates
