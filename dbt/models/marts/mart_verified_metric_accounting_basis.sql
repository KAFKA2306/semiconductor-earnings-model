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
            metric: 'VARCHAR', is_raw: 'BOOLEAN', source: 'JSON', raw_concept: 'VARCHAR',
            input_concepts: 'JSON', derivation: 'VARCHAR', basis_repr: 'VARCHAR', issue: 'JSON'})
    {% else %}
    select null::bigint as ordinal, null::varchar as artifact, null::varchar as event_id,
        null::varchar as metric, null::boolean as is_raw, null::json as source,
        null::varchar as raw_concept, null::json as input_concepts, null::varchar as derivation,
        null::varchar as basis_repr, null::json as issue where false
    {% endif %}
), assessed as (
    select *,
        row_number() over (partition by event_id, metric order by ordinal) as identity_rank,
        case
            when source is null then null
            when is_raw and ((source->>'taxonomy') is distinct from 'us-gaap' or raw_concept = '')
                then 'RAW_METRIC_NOT_BOUND_TO_US_GAAP_XBRL'
            when is_raw and (source->>'accounting_basis') is not null
                and (source->>'accounting_basis') <> 'us-gaap-xbrl-fact'
                then 'RAW_METRIC_ACCOUNTING_BASIS_CONFLICT'
            when is_raw then null
            when (source->>'accounting_basis') is distinct from 'derived-non-gaap'
                then 'DERIVED_METRIC_MISSING_NON_GAAP_LABEL'
            when json_type(source, '$.inputs') is distinct from 'OBJECT'
                or list_sort(json_keys(source, '$.inputs')) <> ['capital_expenditures', 'operating_cash_flow']
                or (source->>'$.inputs.capital_expenditures.taxonomy') is distinct from 'us-gaap'
                or (source->>'$.inputs.operating_cash_flow.taxonomy') is distinct from 'us-gaap'
                or coalesce(input_concepts->>'capital_expenditures', '') = ''
                or coalesce(input_concepts->>'operating_cash_flow', '') = ''
                then 'DERIVED_METRIC_INPUT_PROVENANCE_INCOMPLETE'
            when derivation = '' then 'DERIVED_METRIC_DERIVATION_MISSING'
        end as code,
        json_object('artifact', artifact, 'event_id', event_id, 'metric', metric) as identity
    from rows
), classified as (
    select ordinal, artifact, event_id, metric,
        case when source is not null and identity_rank = 1 and code is null then
            json_merge_patch(identity, case when is_raw then
                json_object('accounting_basis', 'us-gaap-xbrl-fact', 'taxonomy', source->'taxonomy', 'concept', source->'concept')
            else json_object('accounting_basis', 'derived-non-gaap', 'inputs', ['capital_expenditures', 'operating_cash_flow'])
            end)
        end as item,
        case
            when event_id is not null and identity_rank > 1 then
                json_object('code', 'DUPLICATE_VERIFIED_METRIC', 'artifact', artifact, 'event_id', event_id)
            when code = 'RAW_METRIC_ACCOUNTING_BASIS_CONFLICT' then
                json_object('code', code, 'artifact', artifact, 'event_id', event_id,
                    'detail', 'unexpected accounting_basis=' || basis_repr)
            when code is not null then json_object('code', code, 'artifact', artifact, 'event_id', event_id)
            else issue
        end as issue
    from assessed
)
select
    count(item) as metrics_audited_total,
    coalesce(list(item order by artifact, event_id, metric) filter (where item is not null), []::json[]) as items,
    coalesce(list(issue order by ordinal) filter (where issue is not null), []::json[]) as issues
from classified
