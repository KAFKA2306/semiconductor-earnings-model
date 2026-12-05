{% set input = var('earnings_semantic_input', '') %}
{% set destination = var('earnings_semantic_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }}) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

with filings as (
    {% if input %}
    select *
    from read_ndjson('{{ input | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', event_id: 'VARCHAR', source_adapter: 'VARCHAR',
            company_id: 'VARCHAR', report_date: 'VARCHAR', document_type: 'VARCHAR'})
    {% else %}
    select null::bigint as ordinal, null::varchar as event_id, null::varchar as source_adapter,
        null::varchar as company_id, null::varchar as report_date, null::varchar as document_type
    where false
    {% endif %}
), sec as (
    select *,
        company_id || '|' || report_date || '|' || document_type as semantic_key,
        list_filter([
            case when company_id is null then 'company_id' end,
            case when report_date is null then 'report_date' end,
            case when document_type is null then 'document_type' end
        ], lambda column_name: column_name is not null) as missing_fields
    from filings
    where source_adapter = 'sec_edgar'
), keyed as (
    select *, first_value(event_id) over (partition by semantic_key order by ordinal) as first_event_id
    from sec
    where semantic_key is not null
), issues as (
    select ordinal, 0 as issue_group, json_object('code', 'UNKEYABLE_SEC_EARNINGS_EVENT',
        'event_id', event_id, 'missing_fields', missing_fields) as issue
    from sec where semantic_key is null
    union all
    select ordinal, 1, json_object('code', 'DUPLICATE_SEMANTIC_EARNINGS_EVENT',
        'semantic_key', semantic_key, 'first_event_id', first_event_id, 'duplicate_event_id', event_id)
    from keyed where event_id <> first_event_id
)
select
    (select count(*) from filings) as events_total,
    (select count(*) from sec) as sec_events_total,
    (select count(*) from keyed) as events_with_primary_period_key,
    count(*) filter (where issue_group = 0) as unkeyable_sec_event_count,
    coalesce(list(issue order by ordinal) filter (where issue_group = 0), []::json[]) as unkeyable_sec_events,
    count(*) filter (where issue_group = 1) as duplicate_count,
    coalesce(list(issue order by ordinal) filter (where issue_group = 1), []::json[]) as duplicates,
    coalesce(list(issue order by issue_group, ordinal), []::json[]) as issues,
    case when count(*) = 0 then 'PASS' else 'FAIL' end as status
from issues
