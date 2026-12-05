{% set export_path = var('workbench_projection_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }} order by kind, cast(record->>'order' as bigint), id) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

-- Use the same Silver snapshots as the workbench, not the Gold-only coverage.
with projects as (
    select p.value as record
    from read_text('{{ var("repo_root") | replace("'", "''") }}/site/public/api/v2/projects/index.json'),
        lateral json_each(content::json, '$.projects') p
), coverage as (
    select record->>'entity_id' as id,
        count(*) as project_count,
        count(*) filter (where record->>'capacity_before' is not null
            or record->>'capacity_after' is not null) as capacity_projects,
        count(*) filter (where record->>'quality_flag' = 'primary_source_extracted') as primary_evidence
    from projects group by id
), event_text as (
    select e.value->>'event_id' as id,
        row_number() over (order by
            coalesce(nullif(e.value->>'period_end', ''), e.value->>'announcement_date', '') desc,
            coalesce(e.value->'provenance'->0->>'imported_at', '') desc,
            e.key::bigint
        ) as activity_order,
        lower(concat_ws(' ', e.value->>'event_type', e.value->>'status',
            e.value->>'project_name', e.value->>'evidence_text')) as description
    from read_text('{{ var("repo_root") | replace("'", "''") }}/site/public/api/v2/events/index.json'),
        lateral json_each(content::json, '$.events') e
), classified as (
    select id, activity_order, case
        when regexp_matches(description, 'guidance|forecast|outlook') then 'new_guidance'
        when regexp_matches(description, 'commitment|agreement|lta|customer') then 'customer_commitment'
        when regexp_matches(description, 'capacity|wafer|production capacity') then 'capacity_change'
        when regexp_matches(description, 'facility|fab|plant|site') then 'facility_change'
        when regexp_matches(description, 'stale|refresh|supersed') then 'source_refresh'
        when regexp_matches(description, 'conflict|reject') then 'quality_change'
        when regexp_matches(description, 'project|construction|build|ramp|production') then 'project_update'
        else 'disclosure_update' end as change_type
    from event_text
)
select 'company_coverage' as kind, id,
    json_object('project_count', project_count, 'capacity_projects', capacity_projects,
        'primary_evidence', primary_evidence) as record
from coverage
union all
select 'activity', id, json_object('change_type', change_type, 'order', activity_order)
from classified
union all
select 'capacity_project', record->>'project_id', json_object()
from projects
where record->>'capacity_before' is not null
   or record->>'capacity_after' is not null
   or coalesce(record->>'capacity_metric', '') <> ''
