{% set input = var('metric_basis_input', '') %}
{% set destination = var('metric_basis_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }}) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

with rows as (
    {% if input %}
    select *
    from read_ndjson('{{ input | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', artifact: 'VARCHAR', event_id: 'VARCHAR',
            metric: 'VARCHAR', item: 'JSON', issue: 'JSON'})
    {% else %}
    select null::bigint as ordinal, null::varchar as artifact, null::varchar as event_id,
        null::varchar as metric, null::json as item, null::json as issue where false
    {% endif %}
), ranked as (
    select *, row_number() over (partition by event_id, metric order by ordinal) as identity_rank
    from rows
), classified as (
    select ordinal, artifact, event_id, metric,
        case when event_id is null or identity_rank = 1 then item end as item,
        case when event_id is not null and identity_rank > 1 then
            json_object('code', 'DUPLICATE_VERIFIED_METRIC', 'artifact', artifact, 'event_id', event_id)
        else issue end as issue
    from ranked
)
select
    count(item) as metrics_audited_total,
    coalesce(list(item order by artifact, event_id, metric) filter (where item is not null), []::json[]) as items,
    coalesce(list(issue order by ordinal) filter (where issue is not null), []::json[]) as issues
from classified
