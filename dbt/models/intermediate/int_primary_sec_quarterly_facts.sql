{% set input_path = var('primary_sec_quarter_input', '') %}
{% set export_path = var('primary_sec_quarter_export', '') %}
{{ config(post_hook=[
    "copy (select entity_id, metric, record from {{ this }} order by entity_id, metric) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {entity_id: 'VARCHAR', metric: 'VARCHAR', tag: 'VARCHAR', record: 'JSON'})
    {% else %}
    select null::varchar as entity_id, null::varchar as metric, null::varchar as tag,
        null::json as record where false
    {% endif %}
), dated as (
    select *, (record->>'end')::date as period_end,
        date_diff('day', (record->>'start')::date, period_end) as days
    from input
    where record->>'form' = '10-Q'
      and nullif(record->>'start', '') is not null and nullif(record->>'end', '') is not null
), latest as (
    select * from dated where days between 70 and 110
    qualify dense_rank() over (partition by entity_id, metric order by period_end desc) = 1
)
select entity_id, metric,
    case when count(*) = 1
         then json_merge_patch(any_value(record), json_object('tag', any_value(tag), 'unit', 'USD',
             'duration_days', any_value(days)))
         else error('ambiguous quarterly fact candidates: ' || entity_id || '/' || metric)
    end as record
from latest
group by entity_id, metric
