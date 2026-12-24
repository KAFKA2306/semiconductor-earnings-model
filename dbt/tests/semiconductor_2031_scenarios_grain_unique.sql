-- grain: 研究対象の発行体 × 2031年シナリオ。同じ組が2行以上あれば失敗する。
select entity_id, scenario, count(*) as rows_in_grain
from {{ ref('mart_semiconductor_2031_scenarios') }}
group by entity_id, scenario
having count(*) > 1
