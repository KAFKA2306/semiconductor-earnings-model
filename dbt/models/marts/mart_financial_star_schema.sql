{% set scope_key -%}
cast('0x' || substr(sha256(concat_ws('|', 'scope', coalesce(coalesce(nullif((record->>'scope'), ''), 'unknown'), ''), coalesce((record->>'segment'), ''), coalesce((record->>'geography'), ''))), 1, 15) as bigint)
{%- endset %}
{% set period_key -%}
cast('0x' || substr(sha256(concat_ws('|', 'period', coalesce((record->>'period_start'), ''), coalesce((record->>'period_end'), ''), coalesce(coalesce(nullif((record->>'period_type'), ''), 'unknown'), ''), coalesce((record->>'fiscal_year'), ''), coalesce((record->>'fiscal_period'), ''))), 1, 15) as bigint)
{%- endset %}
{% set input_path = var('financial_star_input', '') %}
{% set export_path = var('financial_star_export', '') %}
{% set fact_sources = {
    "fact_observation": "observations", "fact_derived_metric": "derived_metrics",
    "fact_evaluation": "evaluations", "fact_evidence_edge": "evidence_edges"
} %}
{% set dimension_names = ["dim_company", "dim_metric", "dim_period", "dim_source", "dim_value_type", "dim_scope", "dim_rule"] %}
{% set published_relations = {"dimensions": dimension_names, "facts": fact_sources.keys()} %}
{% set export_query %}
copy (
    with published as (
        select
        {% for section, relations in published_relations.items() %}
            struct_pack(
            {% for name in relations %}
                {{ name }} := coalesce(list(record order by row_key, ordinal)
                    filter (where relation = '{{ name }}'), []){{ ',' if not loop.last }}
            {% endfor %}
            ) as {{ section }},
        {% endfor %}
            any_value(record) filter (where relation = 'source') as source
        from {% raw %}{{ this }}{% endraw %}
    )
    select dimensions, facts,
        source->'schema_version' as source_schema_version,
        source->'content_hash' as source_content_hash,
        struct_pack(
        {% for fact_name, source_name in fact_sources.items() %}
            source_{{ source_name }} := (source->>'{{ source_name }}')::ubigint,
            fact_{{ source_name }} := array_length(published.facts.{{ fact_name }}),
        {% endfor %}
        {% for name in dimension_names %}
            {{ name }} := array_length(published.dimensions.{{ name }}){{ ',' if not loop.last }}
        {% endfor %}
        ) as counts
    from published
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

{% if input_path %}
-- Keep the published 60-bit IDs: hash the name and pipe-delimited identity.
with input as materialized (
    select content::json as doc
    from read_text('{{ input_path | replace("'", "''") }}')
),
array_documents as materialized (
    select json_extract(doc, ['$.entities', '$.observations', '$.derived_metrics', '$.evaluations', '$.evidence_edges', '$.catalog.concepts', '$.sources', '$.catalog.value_types']) as docs
    from input
),
source_metadata as (
    select json_object(
        'schema_version', case when (doc->>'schema_version') = 'financial-database.v3'
            then doc->'schema_version'
            else error('unsupported source schema: ' || coalesce(doc->>'schema_version', '(missing)')) end,
        'content_hash', doc->'content_hash'
        {% for source_name in fact_sources.values() %}
        , '{{ source_name }}', case
            when json_type(doc, '$.{{ source_name }}') <> 'ARRAY'
            then error('expected array: {{ source_name }}')
            else coalesce(json_array_length(doc, '$.{{ source_name }}'), 0)
        end
        {% endfor %}
    ) as record
    from input
),
entities as (
    select e.key::bigint as ordinal, e.value as record from array_documents, lateral json_each(docs[1]) e
),
observations as (
    select e.key::bigint as ordinal, e.value as record from array_documents, lateral json_each(docs[2]) e
),
metrics as (
    select e.key::bigint as ordinal, e.value as record from array_documents, lateral json_each(docs[3]) e
),
evaluations as (
    select e.key::bigint as ordinal, e.value as record from array_documents, lateral json_each(docs[4]) e
),
edges as (
    select e.key::bigint as ordinal, e.value as record from array_documents, lateral json_each(docs[5]) e
),
catalogue as (
    select e.key::bigint as ordinal, e.value as record from array_documents, lateral json_each(docs[6]) e
),
sources as (
    select e.key::bigint as ordinal, e.value as record from array_documents, lateral json_each(docs[7]) e
),
types as (
    select e.key::bigint as ordinal, e.value as record from array_documents, lateral json_each(docs[8]) e
),
companies as (
    select distinct cast('0x' || substr(sha256(concat_ws('|', 'company', coalesce((record->>'id'), ''))), 1, 15) as bigint) as row_key, (record->>'id') as identity,
        (record->'id') as company_id, (record->'name') as name, (record->'ticker') as ticker, (record->'cik') as cik, (record->'class') as "class", (record->'role') as role, (record->'peer_group_id') as peer_group_id, (record->'availability') as availability
    from entities
),
metric_candidates as (
    select (record->>'id') as identity, record, 0 as priority, -ordinal as ordinal from catalogue
    union all
    select (record->>'concept_id'), json_object('statement', 'uncatalogued', 'default_unit', (record->'unit'),
        'aggregation', 'unknown', 'status', 'observed_uncatalogued', 'formula', null), 1, ordinal from observations
    union all
    select (record->>'metric_id'), json_object('statement', 'derived', 'default_unit', (record->'unit'),
        'aggregation', 'derived', 'status', 'derived', 'formula', (record->'formula')), 2, ordinal
    from metrics where nullif((record->>'metric_id'), '') is not null
),
concepts as (
    select cast('0x' || substr(sha256(concat_ws('|', 'metric', coalesce(identity, ''))), 1, 15) as bigint) as row_key, identity,
        identity as metric_id, (record->'statement') as statement, (record->'default_unit') as default_unit, (record->'aggregation') as aggregation, (record->'status') as status, (record->'formula') as formula
    from metric_candidates qualify row_number() over (partition by identity order by priority, ordinal) = 1
),
provenance as (
    select cast('0x' || substr(sha256(concat_ws('|', 'source', coalesce((record->>'id'), ''))), 1, 15) as bigint) as row_key, (record->>'id') as identity,
        (record->'id') as source_id, (record->'name') as name, (record->'tier') as tier, (record->'url') as url, (record->'api_url') as api_url, (record->'document_form') as document_form, (record->'accession') as accession
    from sources qualify row_number() over (partition by (record->>'id') order by ordinal desc) = 1
),
value_types as (
    select json_extract_string(record, '$') as identity from types
    union
    select record->>'value_type' from observations where nullif(record->>'value_type', '') is not null
),
periods as (
    select distinct {{ period_key }} as row_key,
        (record->'period_start') as period_start, (record->'period_end') as period_end, coalesce(nullif((record->>'period_type'), ''), 'unknown') as period_type, (record->'fiscal_year') as fiscal_year, (record->'fiscal_period') as fiscal_period
    from (select record from observations union all select record from metrics union all select record from evaluations)
),
scopes as (
    select distinct {{ scope_key }} as row_key, coalesce(nullif((record->>'scope'), ''), 'unknown') as scope, (record->'segment') as segment, (record->'geography') as geography from observations
),
rules as (
    select distinct cast('0x' || substr(sha256(concat_ws('|', 'rule', coalesce((record->>'rule_id'), ''))), 1, 15) as bigint) as row_key, (record->>'rule_id') as identity
    from evaluations where nullif((record->>'rule_id'), '') is not null
),
relations as (
    select 'dim_company' as relation, row_key, 0 as ordinal,
        json_object('company_key', row_key,
            'company_id', company_id,
            'name', name,
            'ticker', ticker,
            'cik', cik,
            'class', class,
            'role', role,
            'peer_group_id', peer_group_id,
            'availability', availability) as record
    from companies
    union all
    select 'dim_metric' as relation, row_key, 0 as ordinal,
        json_object('metric_key', row_key,
            'metric_id', metric_id,
            'statement', statement,
            'default_unit', default_unit,
            'aggregation', aggregation,
            'status', status,
            'formula', formula) as record
    from concepts
    union all
    select 'dim_source' as relation, row_key, 0 as ordinal,
        json_object('source_key', row_key,
            'source_id', source_id,
            'name', name,
            'tier', tier,
            'url', url,
            'api_url', api_url,
            'document_form', document_form,
            'accession', accession) as record
    from provenance
    union all
    select 'dim_value_type' as relation, cast('0x' || substr(sha256(concat_ws('|', 'value_type', coalesce(identity, ''))), 1, 15) as bigint) as row_key, 0 as ordinal,
        json_object('value_type_key', row_key,
            'value_type', identity,
            'is_reported', identity in ('actual', 'reported_accounting_estimate'),
            'is_forward_looking', identity in ('reported_accounting_estimate', 'company_guidance', 'analyst_consensus', 'internal_estimate', 'scenario')) as record
    from value_types
    union all
    select 'dim_period' as relation, row_key, 0 as ordinal,
        json_object('period_key', row_key,
            'period_start', period_start,
            'period_end', period_end,
            'period_type', period_type,
            'fiscal_year', fiscal_year,
            'fiscal_period', fiscal_period) as record
    from periods
    union all
    select 'dim_scope' as relation, row_key, 0 as ordinal,
        json_object('scope_key', row_key,
            'scope', scope,
            'segment', segment,
            'geography', geography) as record
    from scopes
    union all
    select 'dim_rule' as relation, row_key, 0 as ordinal,
        json_object('rule_key', row_key,
            'rule_id', identity) as record
    from rules
    union all
    select 'fact_observation' as relation, cast('0x' || substr(sha256(concat_ws('|', 'observation', coalesce((record->>'id'), ''))), 1, 15) as bigint) as fact_key, ordinal as ordinal,
        json_object('observation_key', fact_key,
            'observation_id', (record->'id'),
            'company_key', coalesce(company.row_key, error('unknown company: ' || coalesce((record->>'id'), '(missing id)'))),
            'metric_key', coalesce(metric.row_key, error('unknown metric: ' || coalesce((record->>'id'), '(missing id)'))),
            'source_key', coalesce(source.row_key, error('unknown source: ' || coalesce((record->>'id'), '(missing id)'))),
            'value_type_key', coalesce(case when value_type.identity is not null then cast('0x' || substr(sha256(concat_ws('|', 'value_type', coalesce(value_type.identity, ''))), 1, 15) as bigint) end, error('unknown value type: ' || coalesce((record->>'id'), '(missing id)'))),
            'period_key', {{ period_key }},
            'scope_key', {{ scope_key }},
            'value', (record->'value'),
            'value_low', (record->'value_low'),
            'value_high', (record->'value_high'),
            'unit', (record->'unit'),
            'currency', (record->'currency'),
            'as_of', (record->'as_of'),
            'observed_at', (record->'observed_at'),
            'filed_at', (record->'filed_at'),
            'revision', coalesce(record->'revision', '0'::json)) as record
    from observations
    left join companies company on company.identity = (record->>'entity_id')
    left join concepts metric on metric.identity = (record->>'concept_id')
    left join provenance source on source.identity = (record->>'source_id')
    left join value_types value_type on value_type.identity = (record->>'value_type')
    union all
    select 'fact_derived_metric' as relation, cast('0x' || substr(sha256(concat_ws('|', 'derived_metric', coalesce((record->>'id'), ''))), 1, 15) as bigint) as fact_key, ordinal as ordinal,
        json_object('derived_metric_key', fact_key,
            'derived_metric_id', (record->'id'),
            'company_key', coalesce(company.row_key, error('unresolved company: ' || coalesce((record->>'id'), '(missing id)'))),
            'metric_key', coalesce(metric.row_key, error('unresolved metric: ' || coalesce((record->>'id'), '(missing id)'))),
            'period_key', {{ period_key }},
            'value', (record->'value'),
            'unit', (record->'unit'),
            'formula', (record->'formula')) as record
    from metrics
    left join companies company on company.identity = (record->>'issuer_id')
    left join concepts metric on metric.identity = (record->>'metric_id')
    union all
    select 'fact_evaluation' as relation, cast('0x' || substr(sha256(concat_ws('|', 'evaluation', coalesce((record->>'id'), ''))), 1, 15) as bigint) as fact_key, ordinal as ordinal,
        json_object('evaluation_key', fact_key,
            'evaluation_id', (record->'id'),
            'company_key', coalesce(company.row_key, error('unresolved company: ' || coalesce((record->>'id'), '(missing id)'))),
            'rule_key', coalesce(rule.row_key, error('unresolved rule: ' || coalesce((record->>'id'), '(missing id)'))),
            'period_key', {{ period_key }},
            'value', (record->'value'),
            'result', (record->'result')) as record
    from evaluations
    left join companies company on company.identity = (record->>'issuer_id')
    left join rules rule on rule.identity = (record->>'rule_id')
    union all
    select 'fact_evidence_edge' as relation, cast('0x' || substr(sha256(concat_ws('|', 'evidence_edge', coalesce((record->>'from_id'), ''), coalesce((record->>'relationship'), ''), coalesce((record->>'to_id'), ''))), 1, 15) as bigint) as fact_key, ordinal as ordinal,
        json_object('evidence_edge_key', fact_key,
            'from_id', (record->'from_id'),
            'relationship', (record->'relationship'),
            'to_id', (record->'to_id')) as record
    from edges
)
select relation, row_key, min(ordinal) as ordinal,
    case when relation like 'dim_%' and count(distinct record) > 1
        then error('surrogate key collision: ' || relation || '/' || row_key)
        else any_value(record) end as record
from relations
group by relation, row_key, case when relation like 'fact_%' then ordinal else 0 end
union all
select 'source', 0, 0, record from source_metadata
{% else %}
select null::varchar as relation, null::bigint as row_key, null::bigint as ordinal, null::json as record where false
{% endif %}
