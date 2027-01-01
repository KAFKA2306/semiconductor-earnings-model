select
    accession_number,
    company_id,
    entity_id,
    ticker,
    metric,
    concept,
    taxonomy,
    document_type,
    fiscal_year,
    fiscal_period,
    filed_date,
    period_start,
    period_end,
    duration_days,
    frame,
    unit,
    value,
    source,
    source_url,
    evidence_id,
    source_payload_sha256,
    collection_mode,
    schema_version,
    'gold' as data_layer,
    'gold' as publication_tier
-- Gold requires evidence_id and the SHA-256 of the original CompanyFacts payload.
-- Legacy silver rows predating the backfill provenance enrichment carry neither
-- (and 699 also lack entity_id); their payloads were fetched before hashing,
-- so the hash cannot be recomputed from the ledger alone and must not be invented.
-- They remain in silver; excluding them from gold keeps the publication contract.
from {{ ref('stg_earnings_ledger__verified_revenue_actuals') }}
where metric = 'revenue'
  and schema_version = 'verified-revenue-actual.v1'
  and source = 'SEC Company Facts API'
  and source_url like 'https://data.sec.gov/%'
  and nullif(trim(accession_number), '') is not null
  and entity_id is not null
  and period_start is not null
  and period_end is not null
  and value is not null
  and nullif(trim(unit), '') is not null
  and nullif(trim(evidence_id), '') is not null
  and source_payload_sha256 is not null
  and length(source_payload_sha256) = 64
