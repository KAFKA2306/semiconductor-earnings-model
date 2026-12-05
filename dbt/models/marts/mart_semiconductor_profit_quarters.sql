{% set input_path = var('semiconductor_profit_input', '') %}
{% set export_path = var('semiconductor_profit_export', '') %}
{{ config(post_hook=[
    "copy (select kind, record from {{ this }} order by kind, company_ordinal, period_end desc, period_start desc) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {company_ordinal: 'BIGINT', entity_id: 'VARCHAR', metric: 'VARCHAR',
            ordinal: 'BIGINT', record: 'JSON'})
    {% else %}
    select null::bigint as company_ordinal, null::varchar as entity_id, null::varchar as metric,
        null::bigint as ordinal, null::json as record where false
    {% endif %}
), direct_quarters as (
    select *, (record->>'start')::date as period_start, (record->>'end')::date as period_end,
        date_diff('day', period_start, period_end) as days
    from input
    where (record->>'form') = '10-Q'
        and nullif(record->>'start', '') is not null and nullif(record->>'end', '') is not null
), latest as (
    select *, min(ordinal) over (
        partition by entity_id, metric, period_start, period_end
    ) as first_ordinal
    from direct_quarters
    where days between 70 and 110
    qualify row_number() over (
        partition by entity_id, metric, period_start, period_end
        order by coalesce(record->>'filed', '') desc, coalesce(record->>'accn', '') desc, ordinal
    ) = 1
), recent as (
    select * replace (json_merge_patch(record, json_object('duration_days', days)) as record)
    from latest
    qualify row_number() over (
        partition by entity_id, metric order by period_end desc, first_ordinal
    ) <= 20
), paired as (
    select r.company_ordinal, entity_id, period_start, period_end, r.record as revenue, p.record as operating_income
    from recent r join recent p using (entity_id, period_start, period_end)
    where r.metric = 'revenue' and p.metric = 'operating_income'
), coverage as (
    select period_start, period_end, list(entity_id order by company_ordinal) as company_ids
    from paired
    group by period_start, period_end
    qualify rank() over (order by count(*) desc) = 1
), cohort as (
    select case count(*) when 0 then 'no_common_period' when 1 then 'unique' else 'ambiguous' end as status,
        case when count(*) = 1 then min(period_start) end as period_start,
        case when count(*) = 1 then min(period_end) end as period_end,
        case when count(*) = 1 then first(company_ids) else []::varchar[] end as company_ids,
        coalesce(list(struct_pack(period_start := period_start, period_end := period_end)
            order by period_start, period_end), []) as candidate_periods
    from coverage
)
select 'quarter' as kind, company_ordinal, period_start, period_end,
    json_object('entity_id', entity_id, 'period_start', period_start, 'period_end', period_end,
        'revenue', revenue, 'operating_income', operating_income) as record
from paired
union all
select 'cohort', null, null, null, to_json(cohort) from cohort

