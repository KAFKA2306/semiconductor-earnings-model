select
    accession_number,
    company_id,
    coalesce(
        nullif(trim(entity_id), ''),
        case
            when nullif(trim(ticker), '') is null then null
            else 'US:' || upper(trim(ticker))
        end
    ) as entity_id,
    upper(trim(ticker)) as ticker,
    metric,
    concept,
    taxonomy,
    document_type,
    try_cast(fiscal_year as integer) as fiscal_year,
    fiscal_period,
    try_cast(filed as date) as filed_date,
    try_cast(period_start as date) as period_start,
    try_cast(period_end as date) as period_end,
    try_cast(duration_days as integer) as duration_days,
    frame,
    unit,
    try_cast(value as decimal(38, 4)) as value,
    source,
    source_url,
    evidence_id,
    source_payload_sha256,
    collection_mode,
    schema_version,
    'silver' as data_layer
from read_ndjson('{{ var("repo_root") }}/data/earnings_ledger/verified_revenue_actuals.ndjson',
    columns = {
        accession_number: 'VARCHAR', company_id: 'VARCHAR', entity_id: 'VARCHAR', ticker: 'VARCHAR', metric: 'VARCHAR',
        concept: 'VARCHAR', taxonomy: 'VARCHAR', document_type: 'VARCHAR', fiscal_year: 'VARCHAR',
        fiscal_period: 'VARCHAR', filed: 'VARCHAR', period_start: 'VARCHAR', period_end: 'VARCHAR',
        duration_days: 'VARCHAR', frame: 'VARCHAR', unit: 'VARCHAR', value: 'VARCHAR', source: 'VARCHAR',
        source_url: 'VARCHAR', schema_version: 'VARCHAR', evidence_id: 'VARCHAR',
        source_payload_sha256: 'VARCHAR', collection_mode: 'VARCHAR'
    })
