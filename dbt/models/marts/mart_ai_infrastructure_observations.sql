{% set manual_path = var('ai_infrastructure_manual_input', '') %}
{% set regulatory_path = var('ai_infrastructure_regulatory_input', '') %}
{% set export_path = var('ai_infrastructure_view_export', '') %}
{% set export_query %}
copy (
    with outputs as (
        select json_object(
            'schema_version', 'ai-infrastructure-view.v2',
            'comparison_rule', 'Only observations with the same concept_id, unit and compatible period definition may be compared. SEC PaymentsToAcquirePropertyPlantAndEquipment is cash PP&E and is not interchangeable with company-reported total CapEx.',
            'observations', coalesce(list(record order by ordinal) filter (where kind = 'observation'), [])
        ) as publication, first(record) filter (where kind = 'coverage') as coverage
        from {% raw %}{{ this }}{% endraw %}
    )
    select publication, case
        when (coverage->>'company_count')::integer < 10
            or not list_has_all((coverage->'domains')::varchar[], ['compute', 'memory', 'network', 'power'])
        then error(format('coverage incomplete: companies={}, domains=[{}]',
            coverage->>'company_count',
            coalesce(array_to_string(list_transform((coverage->'domains')::varchar[], lambda d: '''' || d || ''''), ', '), '')))
        else coverage end as coverage
    from outputs
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[
    export_query
] if export_path else []) }}

with documents as (
    {% if manual_path and regulatory_path %}
    select 0 as source_ordinal, content::json as document
    from read_text('{{ manual_path | replace("'", "''") }}')
    union all
    select 1, content::json
    from read_text('{{ regulatory_path | replace("'", "''") }}')
    {% else %}
    select null::integer as source_ordinal, null::json as document where false
    {% endif %}
), input as (
    select source_ordinal, entry.id as source_row, entry.value as record
    from documents, lateral json_each(
        case when json_type(document, '$.observations') = 'ARRAY' then document->'observations'
             else error('AI infrastructure input requires an observations array') end
    ) entry
), observations as (
    select record, source_ordinal, source_row,
        record->>'entity' as company, record->>'period_end' as period_end,
        record->>'concept_id' as concept, record->>'value_type' as value_type,
        case when json_type(record, '$.id') = 'VARCHAR' then record->>'id' end as id,
        case
            when record->>'sec_concept' = 'PaymentsToAcquirePropertyPlantAndEquipment'
                and concept is distinct from 'cash_paid_for_property_plant_equipment'
                then id || ': SEC cash PP&E must not use a total-capex concept'
            when concept = 'capital_expenditures' and record->>'source_tier' = 'primary_regulatory'
                then id || ': primary regulatory cash-flow fact cannot be total CapEx'
        end as issue,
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
    select case
        when count(id) <> count(*) then error('AI infrastructure observation id is missing or not a string')
        when count(distinct id) <> count(*) then error('duplicate AI infrastructure observation id')
        when count(issue) > 0 then error(first(issue order by source_ordinal, source_row) filter (where issue is not null))
        else json_object(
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
    ) end as record
    from observations
)
select 'observation' as kind, row_number() over (order by period_end, company, concept, id) as ordinal, record
from observations
union all
select 'coverage', 0, record from coverage
