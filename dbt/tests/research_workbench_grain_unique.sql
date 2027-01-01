-- Documented grain is kind + id. quality_workbench deduplicates by id
-- (project_row wins over evidence_row) so one quality summary remains per id.
select kind, id, count(*) as rows_in_grain
from {{ ref('mart_research_workbench_projection') }}
group by kind, id
having count(*) > 1
