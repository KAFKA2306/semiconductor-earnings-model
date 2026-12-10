{% set input = var('earnings_source_state_input', '') %}
{% set destination = var('earnings_source_state_export', '') %}
{{ config(post_hook=[
    "copy (select kind, record from {{ this }} order by kind, ordinal) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

with input as (
    {% if input %}
    select content::json as payload from read_text('{{ input | replace("'", "''") }}')
    {% else %}
    select '{"ledgers":{},"sources":[],"source_status":[]}'::json as payload
    {% endif %}
), sources as (
    select s.key::bigint as ordinal, s.value as record, s.value->>'id' as source_id,
        s.value->>'adapter' as adapter,
        case json_type(s.value->'enabled')
            when 'NULL' then false
            when 'BOOLEAN' then (s.value->>'enabled')::boolean
            when 'VARCHAR' then (s.value->>'enabled') <> ''
            when 'OBJECT' then len(json_keys(s.value->'enabled')) > 0
            when 'ARRAY' then json_array_length(s.value->'enabled') > 0
            else coalesce((s.value->>'enabled')::double <> 0, true)
        end as enabled
    from input, lateral json_each(payload->'sources') s
), source_status as (
    select a.value->'source_id' as raw_source_id,
        a.value->>'source_id' as source_id, a.value->'status' as collection_status
    from input, lateral json_each(payload->'source_status') a
), coverage as (
    select case
        when json_type(payload->'sources') is distinct from 'ARRAY'
            or not exists (select 1 from sources)
            then 'source registry must contain sources'
        when exists (select 1 from sources group by source_id having count(*) > 1)
            or exists (select 1 from sources where json_type(record->'id') is distinct from 'VARCHAR'
                or source_id = '')
            then 'source registry ids must be unique and non-empty'
        when json_type(payload->'source_status') is distinct from 'ARRAY'
            then 'audit source_status must be a list'
        when exists (select 1 from source_status group by raw_source_id having count(*) > 1)
            then 'duplicate audit source status'
        when exists (select 1 from sources full join source_status a
            on sources.source_id = a.source_id and json_type(a.raw_source_id) = 'VARCHAR'
            where sources.source_id is null or a.source_id is null)
            then 'audit source_status must cover registry sources exactly'
        when exists (select 1 from source_status where collection_status = '"error"'::json)
            then 'cannot persist source cursor from failed source collection'
        end as reason
    from input
), observations as (
    select row_number() over (order by ledger.key <> 'accepted', o.key::bigint) - 1 as ordinal,
        o.value->>'event_id' as event_id, o.value->>'company_id' as company_id,
        o.value->>'source_adapter' as adapter, ledger.key as disposition,
        o.value->>'published_at' as published_text, published_text::timestamptz as published_at
    from input, lateral json_each(payload->'ledgers') ledger, lateral json_each(ledger.value) o
), invalid as (
    select coalesce(coverage.reason, (
        select 'future published_at in ledger row: ' || event_id from observations
        where published_at > (payload->>'run_at')::timestamptz + interval '5 minutes'
        order by ordinal limit 1
    )) as reason from coverage cross join input
), matched as (
    select o.*,
        coalesce(max(s.source_id) filter (where s.source_id = o.company_id),
            case when count(*) filter (where s.enabled) = 1
                then max(s.source_id) filter (where s.enabled) end) as source_id
    from observations o left join sources s on s.adapter = o.adapter
    group by all
), latest as (
    select * from matched where source_id is not null
    qualify row_number() over (
        partition by source_id order by published_at desc, event_id desc, ordinal
    ) = 1
)
select 'source' as kind, s.ordinal, json_object(
    'source_id', s.source_id, 'adapter', s.record->'adapter', 'enabled', s.enabled,
    'collection_status', a.collection_status,
    'last_seen_id', o.event_id, 'last_seen_published_at', o.published_text,
    'last_seen_disposition', o.disposition
) as record
from sources s join source_status a using (source_id)
left join latest o using (source_id)
where (select reason from invalid) is null
union all
select 'unmapped', ordinal, json_object('adapter', adapter, 'company_id', company_id)
from matched where source_id is null and (select reason from invalid) is null
{% if input %}
union all
select 'invalid', -1, json_object('reason', reason) from invalid where reason is not null
{% endif %}
