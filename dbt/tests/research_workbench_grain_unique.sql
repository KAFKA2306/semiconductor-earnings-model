-- Documented grain is kind + id. quality_row deduplicates by kind + id + source_kind
-- so one quality summary remains per kind, id and source_kind.
select kind, id, record->>'source_kind' as source_kind, count(*) as rows_in_grain
from {{ ref('mart_research_workbench_projection') }}
group by kind, id, source_kind
having count(*) > 1
