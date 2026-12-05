{% set input_path = var('earnings_reporting_periods_input', '') %}
{% set export_path = var('earnings_reporting_periods_export', '') %}
{{ config(post_hook=[
    "copy (select kind, ordinal, record from {{ this }} order by kind, "
    ~ "case when kind = 'period' then record->>'period_end' end, "
    ~ "case when kind = 'period' then record->>'event_id' end, ordinal) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', event_key: 'VARCHAR', record: 'JSON'})
    {% else %}
    select null::bigint as ordinal, null::varchar as event_key, null::json as record where false
    {% endif %}
), by_event as (
    select *, row_number() over (partition by event_key order by ordinal) as event_rank,
        case record->>'document_type'
            when '10-K' then 'ANNUAL_REPORT_PERIOD_END'
            when '10-Q' then 'INTERIM_REPORT_PERIOD_END' end as period_kind
    from input
)
select 'period' as kind, ordinal, json_object(
    'event_id', record->'event_id',
    'company_id', record->'company_id',
    'document_type', record->'document_type',
    'accession_number', record->'accession_number',
    'period_end', record->'period_end',
    'period_source', 'SEC submissions reportDate',
    'period_kind', period_kind,
    'period_kind_source', 'SEC form type',
    'fiscal_year', null,
    'fiscal_quarter', null,
    'normalization_status', 'PRIMARY_PERIOD_END_AND_REPORT_KIND_ONLY'
) as record
from by_event where event_key <> '' and event_rank = 1
union all
select 'issue', ordinal, case when event_key = '' then json_object('code','MISSING_EVENT_ID')
    else json_object('code','DUPLICATE_NORMALIZED_EVENT','event_id',event_key) end
from by_event where event_key = '' or event_rank > 1
