-- grain: 提出書類 × 期間開始・終了 × 指標。同じ組が2行以上あれば失敗する。
select accession_number, period_start, period_end, metric, count(*) as rows_in_grain
from {{ ref('mart_verified_revenue_actuals') }}
group by accession_number, period_start, period_end, metric
having count(*) > 1
