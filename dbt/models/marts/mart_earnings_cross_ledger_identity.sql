{% set input = var('earnings_identity_input', '') %}
{% set destination = var('earnings_identity_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }}) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

with filings as (
    {% if input %}
    select *
    from read_ndjson('{{ input | replace("'", "''") }}',
        columns = {ledger: 'VARCHAR', ordinal: 'BIGINT', event_id: 'VARCHAR', identities: 'VARCHAR[]'})
    {% else %}
    select null::varchar as ledger, null::bigint as ordinal, null::varchar as event_id,
        null::varchar[] as identities where false
    {% endif %}
), identity_index as (
    select ledger, identity, arg_min(event_id, ordinal) as first_event_id
    from filings, lateral unnest(identities) as k(identity)
    where event_id is not null
    group by ledger, identity
), collisions as (
    select a.identity, a.first_event_id as accepted_event_id, r.first_event_id as rejected_event_id
    from identity_index a
    join identity_index r using (identity)
    where a.ledger = 'accepted' and r.ledger = 'rejected'
), issues as (
    select ledger, ordinal, '' as identity,
        case when event_id is null then
            json_object('code', 'MISSING_EVENT_ID', 'ledger', ledger, 'row_number', ordinal)
        else
            json_object('code', 'MISSING_STABLE_IDENTITY', 'ledger', ledger, 'event_id', event_id)
        end as detail
    from filings
    where event_id is null or len(identities) = 0
    union all
    select 'collision', 0, identity,
        json_object('code', 'ACCEPTED_REJECTED_IDENTITY_COLLISION', 'identity', identity,
            'accepted_event_id', accepted_event_id, 'rejected_event_id', rejected_event_id)
    from collisions
)
select
    (select count(*) from filings where ledger = 'accepted') as accepted_events_total,
    (select count(*) from filings where ledger = 'rejected') as rejected_events_total,
    (select count(*) from identity_index where ledger = 'accepted') as accepted_identity_keys_total,
    (select count(*) from identity_index where ledger = 'rejected') as rejected_identity_keys_total,
    (select count(*) from collisions) as collision_count,
    coalesce((select list(detail order by
        case ledger when 'accepted' then 0 when 'rejected' then 1 else 2 end,
        ordinal, identity) from issues), []::json[]) as issues,
    case when exists(select 1 from issues) then 'FAIL' else 'PASS' end as status
