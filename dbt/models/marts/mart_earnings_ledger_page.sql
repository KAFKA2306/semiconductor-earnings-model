{% set export_path = var('earnings_ledger_page_export', '') %}
{% set ledger_root = var('repo_root') | replace("'", "''") ~ '/data/earnings_ledger' %}
{{ config(post_hook=[
    "copy (select * from {{ this }}) to '" ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

-- One row for /ledger/. Every publication gate must pass, or the model fails and no export is written.
-- Only events still inside the 24-hour gate, with complete SEC provenance, reach the page.
with publication_doc as (
    select content::json as doc from read_text('{{ ledger_root }}/publication_latest.json')
), revenue_doc as (
    select content::json as doc from read_text('{{ ledger_root }}/verified_revenue_latest.json')
), lineage_doc as (
    select content::json as doc from read_text('{{ ledger_root }}/verified_revenue_lineage_audit_latest.json')
), events as (
    select e.value->>'event_id' as event_id,
        e.value->>'company_id' as company_id,
        e.value->>'company_name' as company_name,
        e.value->>'document_type' as document_type,
        e.value->>'published_at' as published_at
    from publication_doc, lateral json_each(doc, '$.events') e
    qualify row_number() over (partition by e.value->>'event_id' order by e.key::bigint) = 1
), metrics as (
    select m.key::bigint as ordinal, m.value as record
    from revenue_doc, lateral json_each(doc, '$.metrics') m
), missing_provenance as (
    select count(*) as n
    from metrics
    where nullif(record->>'event_id', '') is null
        or nullif(record->>'accession_number', '') is null
        or nullif(record->>'period_end', '') is null
        or nullif(record->>'document_type', '') is null
        or nullif(record->>'taxonomy', '') is null
        or nullif(record->>'concept', '') is null
        or nullif(record->>'source_url', '') is null
        or record->>'unit' is distinct from 'USD'
        or try_cast(record->>'value' as double) is null
), gates as (
    select
        coalesce(p.doc->>'$.schema_version' = 'earnings-ledger-publication.v1', false) as publication_schema,
        coalesce(p.doc->>'$.audit_status' = 'PASS', false) as publication_audit,
        coalesce((p.doc->>'$.contract.primary_sources_only')::boolean
            and (p.doc->>'$.contract.freshness_gate_hours')::integer = 24
            and (p.doc->>'$.contract.publication_rechecks_freshness')::boolean
            and (p.doc->>'$.contract.fail_closed')::boolean
            and not (p.doc->>'$.contract.unverified_values_published')::boolean, false) as publication_contract,
        coalesce((p.doc->>'$.accepted_events_total')::bigint = json_array_length(p.doc, '$.events')
            and (p.doc->>'$.ledger_accepted_events_total')::bigint
                = (p.doc->>'$.accepted_events_total')::bigint + (p.doc->>'$.expired_events_total')::bigint, false) as publication_counts,
        not exists (select 1 from events where nullif(event_id, '') is null) as event_ids,
        coalesce(r.doc->>'$.status' = 'PASS' and json_array_length(r.doc, '$.issues') = 0, false) as revenue_audit,
        coalesce(l.doc->>'$.status' = 'PASS' and json_array_length(l.doc, '$.issues') = 0
            and (l.doc->>'$.checked_metrics_total')::bigint = (r.doc->>'$.verified_metrics_total')::bigint, false) as lineage_audit,
        coalesce((r.doc->>'$.verified_metrics_total')::bigint = (select count(*) from metrics), false) as metric_count,
        coalesce(mp.n = 0, false) as provenance_complete
    from publication_doc p
    cross join revenue_doc r
    cross join lineage_doc l
    cross join missing_provenance mp
), failed as (
    select coalesce(concat_ws(', ',
        case when not publication_schema then 'publication schema' end,
        case when not publication_audit then 'publication audit' end,
        case when not publication_contract then 'publication contract' end,
        case when not publication_counts then 'publication counts' end,
        case when not event_ids then 'event ids' end,
        case when not revenue_audit then 'revenue audit' end,
        case when not lineage_audit then 'lineage audit' end,
        case when not metric_count then 'metric count' end,
        case when not provenance_complete then 'provenance' end
    ), '') as names
    from gates
), visible as (
    select m.ordinal, m.record, ev.company_id, ev.company_name, ev.published_at
    from metrics m
    join events ev on ev.event_id = m.record->>'event_id'
), metric_list as (
    select coalesce(list(struct_pack(
        event_id := record->>'event_id',
        company_id := company_id,
        company_name := company_name,
        ticker := record->>'ticker',
        document_type := record->>'document_type',
        published_at := published_at,
        metric := record->>'metric',
        period_end := record->>'period_end',
        fiscal_year := (record->>'fiscal_year')::integer,
        fiscal_period := record->>'fiscal_period',
        value_usd := (record->>'value')::double,
        display_value := trunc((record->>'value')::double / 1000000)::bigint,
        display_unit := 'USD M',
        taxonomy := record->>'taxonomy',
        concept := record->>'concept',
        accession_number := record->>'accession_number',
        source_url := record->>'source_url'
    ) order by ordinal), []) as metrics
    from visible
), counts as (
    select (select count(*) from metrics) as metrics_total,
        (select count(*) from visible) as visible_total
)
select
    case when f.names = '' then 'PASS'
        else error('earnings ledger page gate failed: ' || f.names) end as gate_status,
    (p.doc->>'$.contract.freshness_gate_hours')::integer as freshness_gate_hours,
    r.doc->>'$.run_at' as run_at,
    p.doc->>'$.generated_from_run_at' as publication_generated_at,
    p.doc->>'$.audit_status' as publication_audit_status,
    r.doc->>'$.status' as revenue_audit_status,
    l.doc->>'$.status' as lineage_audit_status,
    (p.doc->>'$.ledger_accepted_events_total')::integer as ledger_accepted_events_total,
    (p.doc->>'$.accepted_events_total')::integer as accepted_events_total,
    (p.doc->>'$.expired_events_total')::integer as expired_events_total,
    (p.doc->>'$.rejected_events_total')::integer as rejected_events_total,
    c.metrics_total as metrics_total,
    c.visible_total as visible_metrics_total,
    c.metrics_total - c.visible_total as hidden_by_freshness_total,
    p.doc->'$.unsupported_or_disabled_sources' as unsupported_or_disabled_sources,
    ml.metrics as metrics
from failed f, counts c, metric_list ml, publication_doc p, revenue_doc r, lineage_doc l
