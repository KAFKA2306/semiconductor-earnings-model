{% set input = var('earnings_coherence_input', '') %}
{% set destination = var('earnings_coherence_export', '') %}
{{ config(post_hook=[
    "copy (select issue, artifact_row from {{ this }} order by stage, ordinal, check_order) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

with run_state as (
    {% if input %}
    select content::json as record from read_text('{{ input | replace("'", "''") }}')
    {% else %}
    select '{}'::json as record
    {% endif %}
), artifacts as (
    select a.key::bigint as ordinal, a.value->>'name' as name, a.value->>'read_issue' as read_issue,
        a.value->'status' as status, a.value->>'status_label' as status_label,
        a.value->'schema_version' as schema_version,
        json_type(a.value->'issues') = 'ARRAY' as issues_is_array,
        json_array_length(a.value->'issues') as issues_total
    from run_state s, lateral json_each(s.record->'artifacts') a
), artifact_issues as (
    select ordinal, check_order, issue
    from artifacts, lateral (values
        (0, read_issue),
        (1, case when read_issue is null and status is distinct from '"PASS"'::json
            then 'NON_PASS_STATUS:' || name || ':' || status_label end),
        (2, case when read_issue is null and not issues_is_array then 'INVALID_ISSUES_FIELD:' || name
            when read_issue is null and issues_total <> 0 then 'ARTIFACT_HAS_ISSUES:' || name || ':' || issues_total::varchar end),
        (3, case when read_issue is null and (json_type(schema_version) <> 'VARCHAR' or schema_version = '""'::json)
            then 'MISSING_SCHEMA_VERSION:' || name end)
    ) checks(check_order, issue)
), run_bound as (
    select r.key::bigint as ordinal, r.value->>'name' as artifact,
        r.value->>'error' as input_error,
        abs(date_diff('microseconds',
            (s.record->>'ledger_run_at')::timestamptz, (r.value->>'run_at')::timestamptz)) as skew_us,
        (s.record->>'max_skew_seconds')::bigint as max_skew_seconds
    from run_state s, lateral json_each(s.record->'run_bound') r
), publication_source as (
    select record->'publication' as publication, record->'publication'->'reported' as reported
    from run_state where json_type(record->'publication') = 'OBJECT'
), publication_counts as (
    select kind, raw::varchar as raw_count
    from publication_source,
    lateral (values
        ('accepted', publication->'accepted'),
        ('source_total', case
            when json_exists(reported, '$.ledger_accepted_events_total') then reported->'ledger_accepted_events_total'
            when json_exists(reported, '$.events_total') then reported->'events_total'
            else reported->'accepted_events_total' end),
        ('published', reported->'accepted_events_total'),
        ('expired', case when json_exists(reported, '$.expired_events_total')
            then reported->'expired_events_total' else '0'::json end)
    ) counts(kind, raw)
), integers as (
    select kind,
        case raw_count when 'true' then 1::hugeint when 'false' then 0::hugeint
            else case when regexp_full_match(raw_count, '-?[0-9]+') then raw_count::hugeint end end as number,
        case raw_count when 'true' then 'True' when 'false' then 'False'
            else case when regexp_full_match(raw_count, '-?[0-9]+') then raw_count end end as label
    from publication_counts
), publication as (
    select publication->>'ledger_run_at' as ledger_run_at, publication->>'source_run_at' as source_run_at, counts.*
    from publication_source cross join (
        pivot integers on kind in ('accepted', 'source_total', 'published', 'expired')
        using first(number) as number, first(label) as label
    ) counts
), issues as (
    select 0 as stage, ordinal, coalesce(input_error, case
        when skew_us > max_skew_seconds * 1000000 then
            'STALE_DERIVED_AUDIT_RUN:' || artifact || ':' || (skew_us // 1000000)::varchar || 's'
        end) as issue
    from run_bound
    union all
    select 1, 1, 'PUBLICATION_LEDGER_COUNT_MISMATCH:' || accepted_label || ':' || source_total_label
    from publication where accepted_number <> source_total_number
    union all
    select 1, 2, 'PUBLICATION_FRESHNESS_COUNT_MISMATCH:' || accepted_label || ':' || published_label || ':' || expired_label
    from publication where accepted_number <> published_number + expired_number
    union all
    select 1, 3, 'MISSING_LEDGER_RUN_AT' from publication where ledger_run_at is null
    union all
    select 1, 4, 'MISSING_PUBLICATION_SOURCE_RUN_AT' from publication where source_run_at is null
    union all
    select 1, 5, 'STALE_PUBLICATION_RUN:' || ledger_run_at || ':' || source_run_at
    from publication where ledger_run_at <> source_run_at
)
select -3 as stage, ordinal, check_order, issue, null::json as artifact_row
from artifact_issues where issue is not null
union all
select -2, ordinal, 0, null, json_object(
    'artifact', name, 'schema_version', schema_version, 'status', status,
    'issues_total', case when issues_is_array then issues_total end)
from artifacts where read_issue is null
union all
select -1, 0, 0, record->>'run_at_error', null from run_state
where record->>'run_at_error' is not null
union all
select stage, ordinal, 0, issue, null from issues where issue is not null
