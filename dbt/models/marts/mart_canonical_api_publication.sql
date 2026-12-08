{% set input_path = var('canonical_quality_input', '') %}
{% set export_path = var('canonical_verified_export', '') %}
{% set read_input %}
    {% if input_path %}
    select content::json as payload from read_text('{{ input_path | replace("'", "''") }}')
    {% else %}
    select '{}'::json as payload
    {% endif %}
{% endset %}
{% set export_query %}
copy (
    with raw as ({{ read_input }}),
    project_payloads as (
        select case when count(*) > 0 then json_object(
                'schema_version', 'project-economics.v1',
                'projects', to_json(list(project_economics order by project_id)),
                'assumptions', first(project_economics.assumptions order by project_id))
            else json_object('schema_version', 'project-economics.v1', 'projects', '[]'::json)
            end as economics,
            json_object('schema_version', 'earnings-inputs.v1', 'inputs',
                coalesce(to_json(list(earnings_inputs order by project_id)), '[]'::json)) as earnings
        from {% raw %}{{ ref('mart_capex_project_analysis') }}{% endraw %}
    ), verified as (
        select dataset, to_json(list(record order by ordinal)) as records
        from {% raw %}{{ this }}{% endraw %} group by dataset
    ), routes as (
        select * from (values
            (1, 'facts', 'facts', 'facts'),
            (2, 'events', 'events', 'events'),
            (3, 'projects', 'capex', 'capex-projects'),
            (4, 'facilities', 'facilities', 'facilities'),
            (5, 'commitments', 'customer-commitments', 'customer-commitments'),
            (6, 'backlog', 'orders-backlog', 'orders-backlog'),
            (7, 'projects', 'projects', 'semiconductor-project-view')
        ) r(ordinal, dataset, route, schema_name)
    ), publications as (
        select (case when tier = 'gold' then 'gold/' else '' end) || route || '/index.json' as path,
            case when route = 'projects' then schema_name || '.v1'
                else 'canonical-' || schema_name || '.v1' end as schema_version,
            r.ordinal, tier, route, r.dataset,
            case when tier = 'gold' then coalesce(v.records, '[]'::json)
                else raw.payload->'datasets'->r.dataset end as records
        from routes r cross join raw cross join (values ('silver'), ('gold')) tiers(tier)
        left join verified v on v.dataset = r.dataset
    ), export_rows as (
        select path,
            case when tier = 'silver' and route = 'projects' then json_object(
                'schema_version', schema_version, 'publication_tier', tier, dataset, records,
                'economics', economics, 'earnings_inputs', earnings
            ) else json_object('schema_version', schema_version, 'publication_tier', tier, dataset, records) end as payload,
            json_array_length(records) as record_count,
            case when tier = 'silver' then ordinal
                else 7 + list_position(['facts', 'facilities', 'customer-commitments', 'orders-backlog',
                    'events', 'capex', 'projects'], route) end as export_order
        from publications cross join project_payloads
        union all
        select 'entities/index.json', payload->'entity_registry',
            case
                when json_type(payload->'entity_registry'->'entities') = 'ARRAY'
                    then json_array_length(payload->'entity_registry'->'entities')
                when not json_exists(payload->'entity_registry', '$.entities') then 0
                else error('entity registry entities must be an array')
            end,
            0
        from raw
    )
    {% if var('canonical_site_export', false) %}
    select path,
        case when path in ('orders-backlog/index.json', 'gold/orders-backlog/index.json') then payload
             else json_merge_patch(payload, '{"publication_tier":null}'::json) end as payload,
        record_count
    from export_rows
    where path in ('facts/index.json', 'events/index.json', 'capex/index.json', 'facilities/index.json',
                   'customer-commitments/index.json', 'orders-backlog/index.json', 'projects/index.json',
                   'gold/orders-backlog/index.json')
    order by export_order
    {% else %}
    select path, payload, record_count from export_rows order by export_order
    {% endif %}
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

-- depends_on: {{ ref('mart_capex_project_analysis') }}
with raw as ({{ read_input }})
select datasets.key as dataset, records.key::bigint as ordinal, records.value as record
from raw, lateral json_each(payload->'datasets') datasets, lateral json_each(datasets.value) records
where json_type(records.value->'quality_flag') = 'VARCHAR'
  and (records.value->>'quality_flag') = 'primary_source_extracted'
