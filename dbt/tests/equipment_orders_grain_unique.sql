-- grain: kind と id の組み合わせが1行。同じ組が2行以上あれば失敗する。
select kind, id, count(*) as rows_in_grain
from {{ ref('mart_equipment_orders') }}
group by kind, id
having count(*) > 1
