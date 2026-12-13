{% set resilience_path = var('semiconductor_research_resilience', '') %}
{% if resilience_path %}
with expected as (
    select company.value->>'id' as entity_id
    from read_text('{{ resilience_path | replace("'", "''") }}') source,
        lateral json_each(source.content::json, '$.companies') company
), actual as (
    select entity_id
    from {{ ref('mart_semiconductor_research_comparison') }}
    where kind = 'db_entities'
)
select expected.entity_id as issue
from expected
left join actual using (entity_id)
where actual.entity_id is null
{% else %}
select 'semiconductor_research_resilience input is not configured' as issue
where false
{% endif %}
