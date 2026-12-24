-- grain: 発行体 × 財務指標（最新実績は1行）。同じ組が2行以上あれば失敗する。
select entity_id, metric, count(*) as rows_in_grain
from {{ ref('mart_verified_sec_financial_actuals') }}
group by entity_id, metric
having count(*) > 1
