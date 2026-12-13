with staged as (
    select * from {{ ref('stg_earnings_ledger__verified_sec_financial_actuals') }}
), reported as (
    select * from {{ ref('int_verified_sec_financial_actuals') }}
    where metric in ('operating_income', 'operating_cash_flow', 'capital_expenditures')
), fcf as (
    select * from {{ ref('int_verified_sec_financial_actuals') }} where metric = 'free_cash_flow'
), violations as (
    select 'backfilled_financial_rows_must_have_verified_primary_identity_and_period' as issue
    where exists (
        select 1 from staged
        where schema_version is distinct from 'verified-sec-financial-actual.v1'
           or nullif(trim(entity_id), '') is null
           or ticker is null or cik is null or metric not in ('operating_income','operating_cash_flow','capital_expenditures')
           or taxonomy not in ('us-gaap', 'ifrs-full') or document_type not in ('10-K', '20-F', '40-F')
           or unit not in ('USD', 'EUR', 'TWD') or value is null
           or accession_number is null or period_start is null or period_end is null
           or duration_days not between 300 and 450 or filed_date is null or filed_date > current_date
           or period_end > current_date or source is distinct from 'SEC Company Facts API'
           or collection_mode is distinct from 'historical_companyfacts_backfill'
           or source_url is distinct from 'https://data.sec.gov/api/xbrl/companyfacts/CIK'
                || lpad(cast(cik as varchar), 10, '0') || '.json'
           or filing_url is null or filing_url not like 'https://www.sec.gov/Archives/edgar/data/%'
           or evidence_id is null or source_payload_sha256 is null or length(source_payload_sha256) <> 64
    )
    union all
    select 'one_sec_accession_period_metric_must_not_have_conflicting_reported_values'
    where exists (
        select entity_id, metric, concept, accession_number, period_start, period_end, unit
        from reported
        group by all
        having count(distinct value) > 1
    )
    union all
    select 'derived_fcf_requires_exact_same_filing_period_inputs_and_formula'
    where exists (
        select 1 from fcf
        left join reported ocf on ocf.entity_id = fcf.entity_id and ocf.metric = 'operating_cash_flow'
            and ocf.accession_number = fcf.accession_number and ocf.period_start = fcf.period_start
            and ocf.period_end = fcf.period_end and ocf.unit = fcf.unit
        left join reported capex on capex.entity_id = fcf.entity_id and capex.metric = 'capital_expenditures'
            and capex.accession_number = fcf.accession_number and capex.period_start = fcf.period_start
            and capex.period_end = fcf.period_end and capex.unit = fcf.unit
        where ocf.entity_id is null or capex.entity_id is null
           or fcf.value is distinct from ocf.value - abs(capex.value)
           or fcf.formula is distinct from 'operating cash flow - absolute capital expenditures'
           or fcf.input_evidence_ids is null or array_length(fcf.input_evidence_ids) <> 2
           or fcf.source_payload_sha256 is distinct from ocf.source_payload_sha256
           or fcf.source_payload_sha256 is distinct from capex.source_payload_sha256
    )
)
select issue from violations
