with reported as (
    select *
    from {{ ref('stg_earnings_ledger__verified_sec_financial_actuals') }}
    where schema_version = 'verified-sec-financial-actual.v1'
      and source = 'SEC Company Facts API'
      and collection_mode = 'historical_companyfacts_backfill'
      and taxonomy in ('us-gaap', 'ifrs-full')
      and document_type in ('10-K', '20-F', '40-F')
      and metric in ('operating_income', 'operating_cash_flow', 'capital_expenditures')
      and unit in ('USD', 'EUR', 'TWD')
      and value is not null
      and period_start is not null
      and period_end is not null
      and duration_days between 300 and 450
      and filed_date is not null
      and nullif(trim(accession_number), '') is not null
      and source_url like 'https://data.sec.gov/api/xbrl/companyfacts/CIK%'
      and filing_url like 'https://www.sec.gov/Archives/edgar/data/%'
      and length(source_payload_sha256) = 64
      and nullif(trim(evidence_id), '') is not null
), free_cash_flow as (
    select
        ocf.entity_id,
        ocf.company_id,
        ocf.ticker,
        ocf.cik,
        'free_cash_flow' as metric,
        'derived:OperatingCashFlowMinusAbsoluteCapEx' as concept,
        ocf.taxonomy as taxonomy,
        ocf.document_type,
        ocf.accession_number,
        ocf.fiscal_year,
        ocf.fiscal_period,
        ocf.period_start,
        ocf.period_end,
        ocf.duration_days,
        ocf.filed_date,
        ocf.unit,
        ocf.value - abs(capex.value) as value,
        'SEC Company Facts API' as source,
        ocf.source_url,
        ocf.filing_url,
        'derived:' || ocf.evidence_id || ':' || capex.evidence_id as evidence_id,
        ocf.source_payload_sha256,
        'historical_companyfacts_backfill' as collection_mode,
        'operating cash flow - absolute capital expenditures' as formula,
        [ocf.evidence_id, capex.evidence_id] as input_evidence_ids
    from reported ocf
    join reported capex
      on capex.entity_id = ocf.entity_id
     and capex.document_type = ocf.document_type
     and capex.taxonomy = ocf.taxonomy
     and capex.accession_number = ocf.accession_number
     and capex.period_start = ocf.period_start
     and capex.period_end = ocf.period_end
     and capex.unit = ocf.unit
     and capex.source_url = ocf.source_url
     and capex.filing_url = ocf.filing_url
     and capex.source_payload_sha256 = ocf.source_payload_sha256
    where ocf.metric = 'operating_cash_flow'
      and capex.metric = 'capital_expenditures'
)
select
    entity_id, company_id, ticker, cik, metric, concept, taxonomy, document_type, accession_number,
    fiscal_year, fiscal_period, period_start, period_end, duration_days, filed_date, unit, value,
    source, source_url, filing_url, evidence_id, source_payload_sha256, collection_mode,
    null::varchar as formula, []::varchar[] as input_evidence_ids
from reported
union all by name
select * from free_cash_flow
