{% set input = var('earnings_identity_input', '') %}
{% set destination = var('earnings_identity_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }}) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

{% set whitespace = '[\\x09-\\x0d\\x1c-\\x20\\x{0085}\\p{Z}]' %}
with input_rows as (
    {% if input %}
    select *
    from read_ndjson('{{ input | replace("'", "''") }}',
        columns = {ledger: 'VARCHAR', ordinal: 'BIGINT', record: 'JSON', normalized_url: 'VARCHAR'})
    {% else %}
    select null::varchar as ledger, null::bigint as ordinal, null::json as record,
        null::varchar as normalized_url where false
    {% endif %}
), identifiers as (
    select ledger, ordinal, normalized_url,
        case when json_type(record, '$.event_id') = 'VARCHAR' then record->>'event_id' end as event_id,
        case when (record->>'source_adapter') = 'sec_edgar' and json_type(record, '$.accession_number') = 'VARCHAR'
            then replace(record->>'accession_number', '-', '') end as accession
    from input_rows
), cleaned as (
    select *, nullif(regexp_replace(event_id, '^{{ whitespace }}+|{{ whitespace }}+$', '', 'g'), '') as event_key,
        nullif(regexp_replace(accession, '^{{ whitespace }}+|{{ whitespace }}+$', '', 'g'), '') as accession_key
    from identifiers
), filings as (
    select ledger, ordinal, case when event_key is not null then event_id end as event_id,
        list_filter(['event_id:' || event_key, 'sec_accession:' || accession_key,
            'source_url:' || normalized_url], lambda key: key is not null) as identities
    from cleaned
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
