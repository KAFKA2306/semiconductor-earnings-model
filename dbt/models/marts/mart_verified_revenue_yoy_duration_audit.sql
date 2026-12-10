{% set input = var('verified_growth_audit_input', '') %}
{% set destination = var('verified_growth_audit_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }}) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

with rows as (
    {% if input %}
    select * from read_ndjson('{{ input | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', event_id: 'JSON', guard_code: 'VARCHAR',
            current_start: 'DATE', current_end: 'DATE', prior_start: 'DATE', prior_end: 'DATE',
            not_calculated: 'BOOLEAN', uncomputed: 'JSON'})
    {% else %}
    select null::bigint as ordinal, null::json as event_id, null::varchar as guard_code,
        null::date as current_start, null::date as current_end,
        null::date as prior_start, null::date as prior_end,
        null::boolean as not_calculated, null::json as uncomputed where false
    {% endif %}
), spans as (
    select *, current_end - current_start as current_days, prior_end - prior_start as prior_days,
        current_end - prior_end as end_gap
    from rows
), diagnosed as (
    select ordinal, case when not_calculated then uncomputed->'event_id' else event_id end as event_id,
        coalesce(not_calculated, false) as not_calculated, end_gap,
        abs(current_days - prior_days) as duration_gap,
        case
            when not_calculated then
                case when json_type(uncomputed) = 'OBJECT' and (
                    json_exists(uncomputed, '$.yoy_percent')
                    or json_exists(uncomputed, '$.current_value')
                    or json_exists(uncomputed, '$.prior_value')
                ) then 'UNCALCULATED_ROW_CONTAINS_GROWTH_VALUE' end
            when guard_code is not null then guard_code
            when current_days is null or prior_days is null then 'INVALID_PERIOD_DATE'
            when current_days <= 0 or prior_days <= 0 then 'NON_POSITIVE_PERIOD_DURATION'
            when end_gap not between 350 and 380 then 'INVALID_YOY_END_GAP'
            when abs(current_days - prior_days) > 7 then 'INVALID_YOY_DURATION_GAP'
        end as issue_code
    from spans
)
select count(*) filter (where issue_code is null and not not_calculated) as checked,
    coalesce(list(case issue_code
        when 'INVALID_YOY_END_GAP' then json_object('code', issue_code, 'event_id', event_id, 'days', end_gap)
        when 'INVALID_YOY_DURATION_GAP' then json_object('code', issue_code, 'event_id', event_id, 'days', duration_gap)
        else json_object('code', issue_code, 'event_id', event_id)
    end order by ordinal) filter (where issue_code is not null), []::json[]) as issues
from diagnosed
