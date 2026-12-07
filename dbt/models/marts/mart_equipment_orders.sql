with eligible as (
    select * from (values
        ('US:ASML','ASML','supplier'), ('US:AMAT','Applied Materials','supplier'),
        ('US:LRCX','Lam Research','supplier'), ('US:KLAC','KLA','supplier'),
        ('JP:8035','東京エレクトロン','supplier'), ('JP:7735','SCREEN','supplier'),
        ('JP:6857','アドバンテスト','supplier'), ('JP:6146','ディスコ','supplier'),
        ('DE:AIXA','AIXTRON','supplier'), ('NL:BESI','Besi','supplier'), ('HK:0522','ASMPT','supplier'), ('US:ACLS','Axcelis','supplier'),
        ('sk-hynix','SK hynix','buyer'), ('JP:285A','キオクシア','buyer'),
        ('samsung-electronics','Samsung Electronics','buyer'), ('US:MU','Micron','buyer')
    ) t(entity_id, company, side)
), editions as (
    select *, date_trunc('quarter', period_end)::date as quarter,
        struct_pack(entity := entity_id, side := side, segment := segment,
            end_market := end_market, frequency := frequency, currency := currency, unit := unit) as reporting_scope
    from {{ ref('stg_infrastructure_ledger__orders_backlog') }}
    where quality_flag = 'primary_source_extracted'
        and metric is not null and value is not null and source_url is not null and published_at is not null
        and period_end is not null
), usable as (
    select *, case when metric = 'capex_plan' then lag(value) over edition end as previous_plan
    from editions
    window edition as (partition by reporting_scope, metric, period_end order by published_at, source_doc_id, record_id)
    qualify row_number() over (partition by reporting_scope, metric, quarter order by period_end desc, published_at desc, source_doc_id desc, record_id desc) = 1
), comparisons as (
    select o.*,
        previous.value as previous_quarter,
        annual.value as previous_year,
        round((o.value / nullif(previous.value, 0) - 1) * 100, 2) as qoq_pct,
        round((o.value / nullif(annual.value, 0) - 1) * 100, 2) as yoy_pct,
        case when o.metric = 'equipment_backlog' then o.value - (previous.value + o.new_orders_gross
            - o.backlog_consumed - o.cancellations + o.fx_scope_adjustment) end as unexplained_residual
    from usable o
    left join usable previous on o.reporting_scope = previous.reporting_scope
        and o.metric = previous.metric and o.frequency = 'quarter'
        and o.quarter = previous.quarter + interval '3 months'
    left join usable annual on o.reporting_scope = annual.reporting_scope
        and o.metric = annual.metric and o.quarter = annual.quarter + interval '1 year'
), interpreted as (
    select b.* exclude (reporting_scope),
        b.value::double / display_divisor as display_value,
        b.previous_plan::double / display_divisor as display_previous_plan,
        case when b.metric = 'capex_commitment' and b.qoq_pct < 0 and exists (
                 select 1 from comparisons paid
                 where paid.metric = 'capex_cash' and paid.qoq_pct > 0
                     and paid.reporting_scope = b.reporting_scope and paid.period_end = b.period_end
             ) then 'balance_down_cash_up'
             when b.metric = 'equipment_backlog' and b.unexplained_residual is null then 'backlog_movement_unreconciled'
             when b.metric = 'equipment_backlog' then 'components_disclosed' end as interpretation,
        row_number() over (order by b.period_end desc, b.side, b.company, b.metric, b.record_id) as "order"
    from comparisons b
    cross join lateral (
        select case when b.currency in ('JPY', 'KRW') then 100 else 1 end as display_divisor
    ) display_scale
), latest_quarter as (
    select max(quarter) as quarter from comparisons where frequency = 'quarter' and value is not null
), coverage as (
    select e.entity_id, e.company, e.side, l.quarter,
        count(*) filter (where c.metric in ('equipment_backlog', 'capex_commitment')) > 0 as observed_balance,
        count(*) filter (where c.metric in ('equipment_backlog', 'capex_commitment') and c.end_market = 'nand') > 0 as observed_nand
    from eligible e cross join latest_quarter l
    left join comparisons c on c.entity_id = e.entity_id and c.quarter = l.quarter
        and c.frequency = 'quarter'
    group by all
), coverage_totals as (
    select side, quarter, count(*) as targets,
        count(*) filter (where observed_balance) as observed,
        count(*) filter (where observed_nand) as observed_nand,
        case when count(*) filter (where observed_nand) = 0 then 'insufficient_nand_data'
            else 'partial_nand_data' end as nand_status
    from coverage group by all
), breadth as (
    select quarter, side, metric, end_market,
        count(distinct entity_id) as observed,
        count(distinct case when qoq_pct is not null then entity_id end) as comparable,
        count(distinct case when qoq_pct > 0 then entity_id end) as up,
        count(distinct case when qoq_pct < 0 then entity_id end) as down
    from comparisons c join latest_quarter l using (quarter)
    where frequency = 'quarter' and metric in ('equipment_backlog', 'capex_commitment', 'new_orders')
    group by all
)
select 'equipment_order_observation' as kind, record_id as id, to_json(interpreted) as record from interpreted
union all
select 'equipment_order_coverage', entity_id, to_json(coverage) from coverage
union all
select 'equipment_order_breadth', concat_ws(':', side, metric, end_market), to_json(breadth) from breadth
union all
select 'equipment_order_scope', side, to_json(coverage_totals) from coverage_totals
