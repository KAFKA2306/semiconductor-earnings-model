{% set input_path = var('factor_inputs_source', '') %}
{% set export_path = var('factor_inputs_export', '') %}
{% set max_age = var('factor_inputs_max_age', 550) | int %}
{{ config(post_hook=[
    "copy (select * from {{ this }} order by as_of, factor_name, entity_id) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select o.key::bigint as ordinal, o.value as record
    from read_text('{{ input_path | replace("'", "''") }}'),
        lateral json_each(content::json, '$.observations') o
    {% else %}
    select null::bigint as ordinal, null::json as record where false
    {% endif %}
), eligible as (
    select ordinal, record->>'entity_id' as entity_id, record->>'id' as evidence_id,
        record->>'source_tier' as source_tier, record->>'value_type' as source_type,
        record->'unit' as unit, (record->'value')::double as value,
        nullif(record->>'filed_at', '') as filed_at,
        nullif(record->>'observed_at', '') as observed_at,
        nullif(record->>'as_of', '') as observation_as_of,
        concat_ws(':',
            replace(coalesce(nullif(record->>'value_type',''), 'unknown'), ':', '_'),
            replace(coalesce(nullif(record->>'concept_id',''), 'unknown'), ':', '_'),
            replace(coalesce(nullif(record->>'unit',''), 'unit_unknown'), ':', '_'),
            replace(coalesce(nullif(record->>'period_type',''), 'period_unknown'), ':', '_'),
            replace(coalesce(nullif(record->>'scope',''), 'scope_unknown'), ':', '_'),
            replace(coalesce(nullif(record->>'segment',''), 'all_segments'), ':', '_')
        ) as factor_name
    from input
    where json_type(record->'value') in ('BIGINT', 'UBIGINT', 'DOUBLE')
        and (record->>'value_type') in ('actual', 'company_guidance', 'analyst_consensus', 'market_observation')
        and nullif(record->>'id','') is not null
        and nullif(record->>'entity_id','') is not null
), known as (
    select entity_id, evidence_id, factor_name, ordinal, unit, value, source_type,
        left(case
            when source_tier = 'primary_regulatory' then coalesce(filed_at, observed_at)
            when source_type = 'market_observation' then coalesce(observed_at, observation_as_of)
            else coalesce(observed_at, filed_at, observation_as_of)
        end, 10)::date as known_at
    from eligible
), daily as (
    select * from known where known_at is not null
    qualify row_number() over (partition by factor_name, entity_id, known_at
        order by evidence_id desc, ordinal desc) = 1
), intervals as (
    select *, lead(known_at) over (partition by factor_name, entity_id order by known_at) as next_known
    from daily
)
select entity_id, factor_name, day as as_of, value, known_at, date_diff('day', known_at, day) as age_days,
    unit, source_type, [evidence_id] as evidence_ids
from intervals,
    lateral (
        select last_day(month) as day
        from generate_series(date_trunc('month', known_at),
            least((select date_trunc('month', max(known_at)) from daily),
                date_trunc('month', next_known - 1),
                date_trunc('month', known_at + {{ max_age }})), interval '1 month') as dates(month)
    )
where day >= known_at and (next_known is null or day < next_known)
    and date_diff('day', known_at, day) <= {{ max_age }}
