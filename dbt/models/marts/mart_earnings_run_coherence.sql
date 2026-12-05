{% set input = var('earnings_coherence_input', '') %}
{% set destination = var('earnings_coherence_export', '') %}
{{ config(post_hook=[
    "copy (select issue from {{ this }} order by stage, ordinal) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

with run_state as (
    {% if input %}
    select content::json as record from read_text('{{ input | replace("'", "''") }}')
    {% else %}
    select '{}'::json as record
    {% endif %}
), run_bound as (
    select r.key::bigint as ordinal, r.value->>'name' as artifact,
        r.value->>'error' as input_error,
        abs(date_diff('microseconds',
            (s.record->>'ledger_run_at')::timestamptz, (r.value->>'run_at')::timestamptz)) as skew_us,
        (s.record->>'max_skew_seconds')::bigint as max_skew_seconds
    from run_state s, lateral json_each(s.record->'run_bound') r
), publication as (
    select
        (record->'publication'->'accepted'->>'value')::hugeint as accepted,
        (record->'publication'->'source_total'->>'value')::hugeint as source_total,
        (record->'publication'->'published'->>'value')::hugeint as published,
        (record->'publication'->'expired'->>'value')::hugeint as expired,
        record->'publication'->'accepted'->>'label' as accepted_label,
        record->'publication'->'source_total'->>'label' as total_label,
        record->'publication'->'published'->>'label' as published_label,
        record->'publication'->'expired'->>'label' as expired_label,
        record->'publication'->>'ledger_run_at' as ledger_run_at,
        record->'publication'->>'source_run_at' as source_run_at
    from run_state where json_type(record->'publication') = 'OBJECT'
), issues as (
    select 0 as stage, ordinal, coalesce(input_error, case
        when skew_us > max_skew_seconds * 1000000 then
            'STALE_DERIVED_AUDIT_RUN:' || artifact || ':' || (skew_us // 1000000)::varchar || 's'
        end) as issue
    from run_bound
    union all
    select 1, 1, 'PUBLICATION_LEDGER_COUNT_MISMATCH:' || accepted_label || ':' || total_label
    from publication where accepted <> source_total
    union all
    select 1, 2, 'PUBLICATION_FRESHNESS_COUNT_MISMATCH:' || accepted_label || ':' || published_label || ':' || expired_label
    from publication where accepted <> published + expired
    union all
    select 1, 3, 'MISSING_LEDGER_RUN_AT' from publication where ledger_run_at is null
    union all
    select 1, 4, 'MISSING_PUBLICATION_SOURCE_RUN_AT' from publication where source_run_at is null
    union all
    select 1, 5, 'STALE_PUBLICATION_RUN:' || ledger_run_at || ':' || source_run_at
    from publication where ledger_run_at <> source_run_at
)
select * from issues where issue is not null
