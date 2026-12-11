with eligible as (
    select * from (values
        ('US:ASML','ASML','supplier'), ('US:AMAT','Applied Materials','supplier'),
        ('US:LRCX','Lam Research','supplier'), ('US:KLAC','KLA','supplier'),
        ('JP:8035','東京エレクトロン','supplier'), ('JP:7735','SCREEN','supplier'),
        ('JP:6857','アドバンテスト','supplier'), ('JP:6146','ディスコ','supplier'),
        ('DE:AIXA','AIXTRON','supplier'), ('NL:BESI','Besi','supplier'), ('HK:0522','ASMPT','supplier'), ('US:ACLS','Axcelis','supplier'),
        ('JP:6266','タツモ','supplier'),
        ('sk-hynix','SK hynix','buyer'), ('JP:285A','キオクシア','buyer'),
        ('samsung-electronics','Samsung Electronics','buyer'), ('US:MU','Micron','buyer')
    ) t(entity_id, company, side)
), source_observations as (
    select *, coalesce(nand_equipment_revenue_share_pct, nand_new_equipment_sales_share_pct) as nand_revenue_share_pct
    from {{ ref('stg_infrastructure_ledger__orders_backlog') }}
), observations as (
    select * exclude (nand_new_equipment_sales_share_pct, nand_equipment_revenue_share_pct, nand_revenue_share_pct)
    from source_observations
    union all
    select * exclude (nand_new_equipment_sales_share_pct, nand_equipment_revenue_share_pct, nand_revenue_share_pct) replace (
        record_id || ':nand_calculated' as record_id,
        'nand' as end_market,
        (value * nand_revenue_share_pct / 100)::decimal(24, 6) as value,
        'calculated' as basis,
        case when nand_equipment_revenue_share_pct is null then
            'SPE新規装置売上の概算。開示合計×丸め表示のNAND構成比（受注・受注残ではない）'
            else definition || 'からNAND向け売上を概算。開示合計×丸め表示のNAND構成比（受注・受注残ではない）'
        end as definition
    )
    from source_observations
    where metric = 'equipment_revenue' and basis = 'reported'
        and nand_revenue_share_pct between 0 and 100
), editions as (
    select *, date_trunc('quarter', period_end)::date as quarter,
        metric in ('equipment_backlog', 'capex_commitment') as is_equipment_balance,
        metric in ('equipment_backlog', 'capex_commitment', 'capital_asset_commitment') as is_balance_metric,
        struct_pack(entity := entity_id, side := side, segment := segment,
            end_market := end_market, frequency := frequency, currency := currency, unit := unit) as reporting_scope
    from observations
    where quality_flag = 'primary_source_extracted'
        and metric is not null and (value is not null or null_reason = 'not_disclosed') and source_url is not null and published_at is not null
        and period_end is not null and definition is not null and source_locator is not null
), usable as (
    select *, case when metric = 'capex_plan' then lag(value) over edition end as previous_plan
    from editions
    window edition as (partition by reporting_scope, metric, definition, period_end order by published_at, source_doc_id, record_id)
    qualify row_number() over (partition by reporting_scope, metric, definition, quarter order by period_end desc, published_at desc, source_doc_id desc, record_id desc) = 1
), comparisons as (
    select o.*,
        previous.value as previous_quarter,
        previous.period_end as previous_quarter_end,
        previous.source_url as previous_quarter_source_url,
        previous.source_locator as previous_quarter_source_locator,
        previous.new_orders_gross as previous_new_orders_gross,
        previous.basis as previous_basis,
        case when o.frequency <> 'quarter' then 'not_quarterly'
             when o.value is null then 'not_disclosed'
             when previous.null_reason = 'not_disclosed' and previous.value is null then 'previous_not_disclosed'
             when previous.value is not null and previous.value = 0 then 'zero_base'
             when previous.value is not null then 'comparable'
             when exists (select 1 from usable p where p.entity_id = o.entity_id and p.metric = o.metric
                 and p.quarter + interval '3 months' = o.quarter) then 'not_comparable'
             else 'not_collected' end as comparison_status,
        annual.value as previous_year,
        annual.record_id as previous_year_record_id,
        annual.period_end as previous_year_end,
        annual.source_url as previous_year_source_url,
        annual.source_locator as previous_year_source_locator,
        round((o.value / nullif(previous.value, 0) - 1) * 100, 2) as qoq_pct,
        round((o.value / nullif(annual.value, 0) - 1) * 100, 2) as yoy_pct,
        case when o.is_balance_metric then o.value - (previous.value + o.new_orders_gross
            - o.backlog_consumed - o.cancellations + o.fx_scope_adjustment) end as unexplained_residual
    from usable o
    left join usable previous on o.reporting_scope = previous.reporting_scope
        and o.metric = previous.metric and o.definition = previous.definition and o.frequency = 'quarter'
        and o.quarter = previous.quarter + interval '3 months'
    left join usable annual on o.reporting_scope = annual.reporting_scope
        and o.metric = annual.metric and o.definition = annual.definition and o.quarter = annual.quarter + interval '1 year'
), interpreted as (
    select b.* exclude (reporting_scope, is_equipment_balance, previous_basis),
        b.value::double / display_divisor as display_value,
        b.previous_plan::double / display_divisor as display_previous_plan,
        coalesce(b.is_balance_metric and b.frequency = 'quarter', false) as opening_balance_applicable,
        b.is_balance_metric or b.metric = 'new_orders' as new_orders_applicable,
        case when b.is_balance_metric then b.previous_quarter end as opening_balance,
        case when b.is_balance_metric then b.value end as closing_balance,
        case when b.metric = 'new_orders' then b.value else b.new_orders_gross end as disclosed_orders,
        concat_ws('、',
            case when b.is_balance_metric and b.new_orders_gross < b.previous_new_orders_gross
                then '新規発注減（総額の開示値）'
                when b.metric = 'new_orders' and b.value < b.previous_quarter
                then case when contains(lower(b.definition), 'net bookings')
                    then '純受注減（新規発注総額は不明）'
                    else '新規受注減（開示値。総発注額とは限らない）' end end,
            case when b.backlog_consumed > 0 then '納入消化あり（単独要因とは限らない）' end,
            case when b.cancellations > 0 then '取消あり' end,
            case when b.delivery_postponements > 0 then '納期延期あり（取消とは別）' end,
            case when b.is_balance_metric and b.unexplained_residual is null
                 then '残高増減の判定材料不足'
                 when b.is_balance_metric and b.unexplained_residual <> 0
                 then '残差の要因不明' end
        ) as movement_evidence,
        b.metric = 'new_orders' and coalesce(movement_evidence, '') = ''
            and b.comparison_status is distinct from 'comparable' as new_orders_insufficient_evidence,
        case when b.metric = 'capex_commitment' and b.qoq_pct < 0 and exists (
                 select 1 from comparisons paid
                 where paid.metric = 'capex_cash' and paid.qoq_pct > 0
                     and paid.reporting_scope = b.reporting_scope and paid.period_end = b.period_end
             ) then 'balance_down_cash_up'
             when b.is_balance_metric and b.unexplained_residual is null then 'backlog_movement_unreconciled'
             when b.is_balance_metric then 'components_disclosed' end as interpretation,
        row_number() over (order by b.period_end desc, b.side, b.company, b.metric, b.record_id) as "order"
    from comparisons b
    cross join lateral (
        select case when b.currency in ('JPY', 'KRW') then 100 else 1 end as display_divisor
    ) display_scale
), latest_quarter as (
    select max(quarter) as quarter from comparisons
    where frequency = 'quarter' and value is not null and (is_equipment_balance or metric = 'new_orders')
), coverage as (
    select e.entity_id, e.company, e.side, l.quarter,
        count(*) filter (where c.value is not null and c.is_equipment_balance) > 0 as observed_balance,
        count(*) filter (where c.value is not null and c.is_equipment_balance and c.end_market = 'nand') > 0 as observed_nand,
        count(*) filter (where (c.is_equipment_balance or c.metric = 'new_orders')
            and c.end_market = 'nand' and c.value is not null and c.previous_quarter is not null) > 0 as comparable_nand
    from eligible e cross join latest_quarter l
    left join comparisons c on c.entity_id = e.entity_id and c.quarter = l.quarter
        and c.frequency = 'quarter'
    group by all
), coverage_totals as (
    select side, quarter, count(*) as targets,
        count(*) filter (where observed_balance) as observed,
        count(*) filter (where observed_nand) as observed_nand,
        count(*) filter (where comparable_nand) as comparable_nand,
        case when count(*) filter (where comparable_nand) = 0 then 'insufficient_nand_data'
            else 'partial_nand_data' end as nand_status
    from coverage group by all
), breadth as (
    select quarter, side, metric, end_market,
        count(distinct case when value is not null then entity_id end) as observed,
        count(distinct case when value is not null and previous_quarter is not null then entity_id end) as comparable,
        count(distinct case when value > previous_quarter then entity_id end) as up,
        count(distinct case when value < previous_quarter then entity_id end) as down
    from comparisons c join latest_quarter l using (quarter)
    where frequency = 'quarter' and (is_balance_metric or metric = 'new_orders')
    group by all
), nand_gross_by_company as (
    select c.entity_id, c.side,
        true as observed,
        bool_or(previous_basis = 'reported' and previous_new_orders_gross >= 0) as comparable,
        bool_or(previous_basis = 'reported' and previous_new_orders_gross >= 0
            and new_orders_gross > previous_new_orders_gross) as up,
        bool_or(previous_basis = 'reported' and previous_new_orders_gross >= 0
            and new_orders_gross < previous_new_orders_gross) as down
    from comparisons c join latest_quarter l using (quarter)
    where c.end_market = 'nand' and c.frequency = 'quarter' and c.basis = 'reported'
        and c.metric in ('new_orders', 'equipment_backlog', 'capex_commitment')
        and c.new_orders_gross >= 0
    group by c.entity_id, c.side
), nand_gross_scope as (
    select e.side, q.quarter, count(*) as targets,
        count(*) filter (where g.observed) as observed,
        count(*) filter (where g.comparable) as comparable,
        count(*) filter (where g.up and not g.down) as up,
        count(*) filter (where g.down and not g.up) as down,
        count(*) filter (where g.up and g.down) as mixed,
        count(*) filter (where g.comparable and not g.up and not g.down) as flat
    from eligible e cross join latest_quarter q
    left join nand_gross_by_company g on g.entity_id = e.entity_id and g.side = e.side
    group by e.side, q.quarter
), numeric_observation as (
    select * exclude (order_activity) from interpreted
)
select 'equipment_order_observation' as kind, record_id as id, to_json(numeric_observation) as record from numeric_observation
union all
select 'equipment_order_coverage', entity_id, to_json(coverage) from coverage
union all
select 'equipment_order_breadth', concat_ws(':', side, metric, end_market), to_json(breadth) from breadth
union all
select 'equipment_order_scope', side, to_json(coverage_totals) from coverage_totals
union all
select 'nand_gross_order_scope', side, to_json(nand_gross_scope) from nand_gross_scope
union all
select 'nand_order_activity', record_id, to_json(struct_pack(
    quarter := quarter, company := company, period_start := period_start, period_end := period_end,
    definition := definition, source_url := source_url
))
from interpreted
where metric = 'new_orders' and end_market = 'nand' and basis = 'reported'
    and order_activity = 'production_order_received' and period_start is not null
