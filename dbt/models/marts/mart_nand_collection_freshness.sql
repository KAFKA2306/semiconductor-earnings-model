{% set input_path = var('nand_collection_input', '') %}
{% set export_path = var('nand_collection_export', '') %}
{{ config(post_hook=[
    "copy (select kind, record from {{ this }} order by kind, ordinal) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select content::json as payload from read_text('{{ input_path | replace("'", "''") }}')
    {% else %}
    select '{"observations":[],"sources":[]}'::json as payload
    {% endif %}
), observations as (
    select o.value->'record'->>'entity_id' as entity_id, o.value->'record'->>'period_end' as period_end,
        o.value->'record'->>'id' as id, o.value->'record'->>'concept_id' as concept_id,
        (o.value->>'observed_day')::date as observed_day, o.value->'record' as record
    from input, lateral json_each(payload->'observations') as o
), latest as (
    select entity_id,
        max(observed_day) as latest_period_end
    from observations
    group by entity_id
), ages as (
    select s.key::bigint as ordinal, s.value as record, l.latest_period_end,
        (payload->>'today')::date - l.latest_period_end as age,
        (s.value->>'required')::boolean as required,
        (s.value->>'max_age_days')::bigint as max_age_days
    from input cross join lateral json_each(payload->'sources') s
    left join latest l on l.entity_id = s.value->>'entity_id'
)
select 'observation' as kind,
    row_number() over (order by entity_id, period_end, concept_id, id) as ordinal, record
from observations
union all
select 'freshness', ordinal, json_object(
    'entity_id', record->>'entity_id',
    'required', required,
    'max_observation_age_days', record->'max_observation_age_days',
    'latest_period_end', latest_period_end,
    'age_days', age,
    'status', case when not required then 'not_enforced'
        when latest_period_end is null then 'missing'
        when age > max_age_days then 'stale' else 'fresh' end
)
from ages
