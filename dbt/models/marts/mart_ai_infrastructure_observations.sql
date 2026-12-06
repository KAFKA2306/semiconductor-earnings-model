{% set manual_path = var('ai_infrastructure_manual_input', '') %}
{% set regulatory_path = var('ai_infrastructure_regulatory_input', '') %}
{% set export_path = var('ai_infrastructure_view_export', '') %}
{% set export_query %}
copy (
    select json_object(
        'schema_version', 'ai-infrastructure-view.v2',
        'comparison_rule', 'Only observations with the same concept_id, unit and compatible period definition may be compared. SEC PaymentsToAcquirePropertyPlantAndEquipment is cash PP&E and is not interchangeable with company-reported total CapEx.',
        'observations', coalesce(list(record order by ordinal) filter (where kind = 'observation'), [])
    ) as publication, first(record) filter (where kind = 'coverage') as coverage
    from {% raw %}{{ this }}{% endraw %}
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[
    export_query
] if export_path else []) }}

with input as (
    {% if manual_path and regulatory_path %}
    select e.value as record from read_text('{{ manual_path | replace("'", "''") }}'),
        lateral json_each(content::json->'observations') e
    union all
    select e.value as record from read_text('{{ regulatory_path | replace("'", "''") }}'),
        lateral json_each(content::json->'observations') e
    {% else %}
    select null::json as record where false
    {% endif %}
), observations as (
    select record, record->>'entity' as company, record->>'period_end' as period_end,
        record->>'concept_id' as concept, record->>'id' as id, record->>'value_type' as value_type,
        case concept
            when 'data_center_compute_revenue' then 'compute'
            when 'data_center_networking_revenue' then 'network'
            when 'data_center_ssd_revenue' then 'memory'
            when 'energy_capacity_added' then 'power'
            when 'capital_expenditures' then 'capital_investment'
            when 'cash_paid_for_property_plant_equipment' then 'capital_investment'
            else 'other' end as domain
    from input
), domains as (
    select domain, count(*) as observations from observations group by domain
), coverage as (
    select json_object(
        'observation_count', count(*),
        'company_count', count(distinct company),
        'companies', coalesce(list(distinct company order by company), []),
        'period_start', min(period_end),
        'period_end', max(period_end),
        'actual_count', count(*) filter (where value_type = 'actual'),
        'guidance_count', count(*) filter (where value_type = 'company_guidance'),
        'domains', (select coalesce(list(domain order by domain), []) from domains),
        'domain_counts', (select coalesce(to_json(map(list(domain order by domain), list(observations order by domain))),
            '{}'::json) from domains)
    ) as record
    from observations
)
select 'observation' as kind, row_number() over (order by period_end, company, concept, id) as ordinal, record
from observations
union all
select 'coverage', 0, record from coverage
