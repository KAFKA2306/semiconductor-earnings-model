with projects as (
    select
        *,
        try_cast(json_extract(to_json(capex_plan), '$.low') as double) as capex_plan_low,
        try_cast(json_extract(to_json(capex_plan), '$.high') as double) as capex_plan_high,
        try_cast(capex_actual as double) as actual,
        try_cast(capacity_before as double) as capacity_before_value,
        try_cast(capacity_after as double) as capacity_after_value
    from {{ ref('stg_infrastructure_ledger__capex_projects') }}
),
commitments as (
    select entity_id, count(*) as customer_commitment_count
    from {{ ref('stg_infrastructure_ledger__customer_commitments') }}
    group by entity_id
),
orders as (
    select entity_id, count(*) as orders_backlog_rows
    from {{ ref('stg_infrastructure_ledger__orders_backlog') }}
    group by entity_id
)
select p.*,
    coalesce(c.customer_commitment_count, 0) as customer_commitment_count,
    coalesce(o.orders_backlog_rows, 0) as orders_backlog_rows
from projects p
left join commitments c using (entity_id)
left join orders o using (entity_id)
