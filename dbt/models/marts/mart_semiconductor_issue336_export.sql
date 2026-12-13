{% set export_path = var('semiconductor_issue336_export', '') %}
{% set export_query %}
copy (
    select
        coalesce(list(record order by ordinal) filter (where kind = 'company_research_coverage'), []::json[]) as company_research_coverage,
        coalesce(list(record order by ordinal) filter (where kind = 'product_demand_inputs'), []::json[]) as product_demand_inputs,
        coalesce(list(record order by ordinal) filter (where kind = 'scenarios_2031'), []::json[]) as scenarios_2031,
        coalesce(list(record order by ordinal) filter (where kind = 'value_chain_stage_coverage'), []::json[]) as value_chain_stage_coverage
    from {% raw %}{{ this }}{% endraw %}
)
to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with coverage as (
    select 'company_research_coverage' as kind, scope_ordinal as ordinal, to_json(coverage_row) as record
    from {{ ref('mart_semiconductor_company_research_coverage') }} as coverage_row
), product_demand as (
    select 'product_demand_inputs' as kind,
        row_number() over (order by demand_row.scope_ordinal, demand_row.entity_id, demand_row.demand_type,
            demand_row.metric_id, demand_row.product_or_segment) as ordinal,
        to_json(demand_row) as record
    from {{ ref('mart_semiconductor_product_demand_inputs') }} as demand_row
), scenarios as (
    select 'scenarios_2031' as kind,
        row_number() over (order by scenario_row.scope_ordinal, scenario_row.entity_id, scenario_row.scenario) as ordinal,
        to_json(scenario_row) as record
    from {{ ref('mart_semiconductor_2031_scenarios') }} as scenario_row
), value_chain as (
    select 'value_chain_stage_coverage' as kind,
        row_number() over (order by chain_row.value_chain_stage) as ordinal,
        to_json(chain_row) as record
    from {{ ref('mart_semiconductor_value_chain_stage_coverage') }} as chain_row
)
select * from coverage
union all by name
select * from product_demand
union all by name
select * from scenarios
union all by name
select * from value_chain
