select *
from read_ndjson(
    '{{ var("repo_root") | replace("'", "''") }}/data/canonical/orders_backlog.jsonl',
    columns = {
        record_id: 'VARCHAR', entity_id: 'VARCHAR', company: 'VARCHAR', side: 'VARCHAR',
        metric: 'VARCHAR', segment: 'VARCHAR', end_market: 'VARCHAR', frequency: 'VARCHAR',
        period_start: 'DATE', period_end: 'DATE', published_at: 'DATE', fiscal_year: 'INTEGER',
        unit: 'VARCHAR', currency: 'VARCHAR', value: 'DECIMAL(24, 6)', basis: 'VARCHAR',
        definition: 'VARCHAR', source_url: 'VARCHAR', source_locator: 'VARCHAR',
        source_doc_id: 'VARCHAR', quality_flag: 'VARCHAR',
        new_orders_gross: 'DECIMAL(24, 6)', backlog_consumed: 'DECIMAL(24, 6)',
        cancellations: 'DECIMAL(24, 6)', fx_scope_adjustment: 'DECIMAL(24, 6)',
        delivery_postponements: 'DECIMAL(24, 6)', null_reason: 'VARCHAR', order_activity: 'VARCHAR',
        nand_new_equipment_sales_share_pct: 'DECIMAL(9, 6)',
        nand_equipment_revenue_share_pct: 'DECIMAL(9, 6)'
    }
)
