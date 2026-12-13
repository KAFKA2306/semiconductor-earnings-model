{% set registry_path = var('repo_root') ~ '/data/registry/entities.json' %}

with registry as (
    select content::json as document
    from read_text('{{ registry_path | replace("'", "''") }}')
), universe as (
    select value
    from registry, lateral json_each(document, '$.research_universes')
    where value->>'id' = 'semiconductor-research-50'
), stages as (
    select stage.value->>'id' as value_chain_stage,
        stage.value->>'definition' as stage_definition
    from universe, lateral json_each(value, '$.value_chain_stages') stage
), members as (
    select member.value->>'value_chain_stage' as value_chain_stage,
        member.value->>'entity_id' as entity_id
    from universe, lateral json_each(value, '$.members') member
)
select
    stages.value_chain_stage,
    stages.stage_definition,
    count(members.entity_id)::integer as research_company_count,
    case when count(members.entity_id) = 0 then 'taxonomy_only_no_research_company_in_scope'
        else 'research_companies_classified' end as stage_coverage_status
from stages
left join members using (value_chain_stage)
group by stages.value_chain_stage, stages.stage_definition
