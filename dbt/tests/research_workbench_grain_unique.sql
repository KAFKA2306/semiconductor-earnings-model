{{ config(severity='warn') }}
-- 既知の未解消（Issue #377）: 文書化された grain は kind と id の組み合わせ。
-- 修正まで warn で件数を出す。修正後は severity を error に上げる。
select kind, id, count(*) as rows_in_grain
from {{ ref('mart_research_workbench_projection') }}
group by kind, id
having count(*) > 1
