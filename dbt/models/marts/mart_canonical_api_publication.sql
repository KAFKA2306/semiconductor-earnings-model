{% set sources = var('canonical_source_files', {}) %}
{% set registry_path = var('canonical_entity_registry', '') %}
{% set export_path = var('canonical_verified_export', '') %}
{% set orders_only = var('canonical_orders_only', false) %}
{% set export_query %}
copy (
    with entity_registry as (
        {% if registry_path %}
        select content::json as payload from read_text('{{ registry_path | replace("'", "''") }}')
        {% else %}
        select '{"entities":[]}'::json as payload
        {% endif %}
    ),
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
            coalesce(case when tier = 'gold' then data.verified else data.records end, '[]'::json) as records
        from routes r cross join (values ('silver'), ('gold')) tiers(tier)
        left join {% raw %}{{ this }}{% endraw %} data on data.dataset = r.dataset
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
        select 'entities/index.json', payload,
            case
                when json_type(payload->'entities') = 'ARRAY'
                    then json_array_length(payload->'entities')
                when not json_exists(payload, '$.entities') then 0
                else error('entity registry entities must be an array')
            end,
            0
        from entity_registry
    )
    select path,
        {% if var('canonical_site_export', false) %}
        case when path in ('orders-backlog/index.json', 'gold/orders-backlog/index.json') then payload
             else json_merge_patch(payload, '{"publication_tier":null}'::json) end as payload,
        {% else %}
        payload,
        {% endif %}
        record_count
    from export_rows
    {% if orders_only %}
    where path in ('orders-backlog/index.json', 'gold/orders-backlog/index.json')
    {% elif var('canonical_site_export', false) %}
    where path in ('entities/index.json', 'facts/index.json', 'events/index.json', 'capex/index.json', 'facilities/index.json',
                   'customer-commitments/index.json', 'orders-backlog/index.json', 'projects/index.json',
                   'gold/orders-backlog/index.json')
    {% endif %}
    order by export_order
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

-- depends_on: {{ ref('mart_capex_project_analysis') }}
with records as (
    select null::varchar as dataset, null::bigint as ordinal, null::json as record where false
    {% for dataset, stem in [('facts', 'facts'), ('events', 'events'), ('projects', 'capex_projects'),
        ('facilities', 'facilities'), ('commitments', 'customer_commitments'), ('backlog', 'orders_backlog')] %}
    {% if stem in sources %}
    union all
    select '{{ dataset }}', row.ordinal, row.line::json
    from read_text('{{ sources[stem] | replace("'", "''") }}') source,
        unnest(regexp_split_to_array(source.content, '\r\n|[\n\r]')) with ordinality row(line, ordinal)
    where not regexp_full_match(row.line, '\s*')
    {% endif %}
    {% endfor %}
)
select dataset,
    to_json(list(record order by ordinal)) as records,
    to_json(list(record order by ordinal) filter (
        where json_type(record->'quality_flag') = 'VARCHAR'
            and (record->>'quality_flag') = 'primary_source_extracted')) as verified
from records group by dataset
