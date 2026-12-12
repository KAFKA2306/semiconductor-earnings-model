{% set holdings = var('sp500_holdings', '') %}
{% set facts = var('sp500_facts_paths', []) %}
{% set filings = var('sp500_filings_paths', []) %}
{% set export = var('sp500_company_export', '') %}
{{ config(enabled=holdings != '', post_hook=[
    "copy (select * from {{ this }} order by issuer_key, metric) to '" ~
    (export | replace("'", "''")) ~ "' (format parquet)"
] if export else []) }}

with securities as (
    select * from read_ndjson('{{ holdings | replace("'", "''") }}', columns={
        ticker: 'VARCHAR', name: 'VARCHAR', sector: 'VARCHAR', market_weight: 'VARCHAR',
        cik: 'BIGINT', mapping_status: 'VARCHAR', holdings_as_of: 'DATE', observed_at: 'TIMESTAMPTZ',
        holdings_source_url: 'VARCHAR', holdings_sha256: 'VARCHAR', ticker_map_sha256: 'VARCHAR',
        facts_path: 'VARCHAR', facts_sha256: 'VARCHAR', filings_path: 'VARCHAR', filings_sha256: 'VARCHAR'})
), issuers as (
    select coalesce('cik:' || cik, 'ticker:' || ticker) as issuer_key, cik,
        list(ticker order by ticker) as tickers, min(name) as name,
        case when count(distinct sector) = 1 then min(sector) else error('inconsistent issuer sector') end as sector,
        sum(market_weight::decimal(12,6)) as ivv_market_weight,
        count(*) as security_count,
        min(mapping_status) as mapping_status, min(holdings_as_of) as holdings_as_of,
        min(observed_at) as observed_at, min(holdings_source_url) as holdings_source_url,
        min(holdings_sha256) as holdings_sha256, min(ticker_map_sha256) as ticker_map_sha256,
        min(facts_path) as facts_path, min(facts_sha256) as facts_sha256,
        min(filings_path) as filings_path, min(filings_sha256) as filings_sha256
    from securities group by 1, 2
), metric_tags(metric, tag, priority) as (
    values ('revenue', 'RevenueFromContractWithCustomerExcludingAssessedTax', 1),
        ('revenue', 'Revenues', 2), ('revenue', 'SalesRevenueNet', 3),
        ('gross_profit', 'GrossProfit', 1),
        ('operating_income', 'OperatingIncomeLoss', 1),
        ('net_income', 'NetIncomeLoss', 1),
        ('research_and_development', 'ResearchAndDevelopmentExpense', 1),
        ('operating_cash_flow', 'NetCashProvidedByUsedInOperatingActivities', 1),
        ('capital_expenditures', 'PaymentsToAcquirePropertyPlantAndEquipment', 1)
), metrics as (select distinct metric from metric_tags),
raw_filings as (
    {% if filings %}
    select filename as path, content::json as payload from read_text([
        {% for path in filings %}'{{ path | replace("'", "''") }}'{{ ', ' if not loop.last }}{% endfor %}])
    {% else %}
    select null::varchar as path, null::json as payload where false
    {% endif %}
), report_rows as (
    select i.issuer_key, j.value->>'$' as form,
        try_cast(json_extract_string(f.payload, '$.filings.recent.reportDate[' || j.key || ']') as date) as report_date,
        try_cast(json_extract_string(f.payload, '$.filings.recent.filingDate[' || j.key || ']') as date) as filed,
        json_extract_string(f.payload, '$.filings.recent.accessionNumber[' || j.key || ']') as accession
    from issuers i join raw_filings f on i.filings_path = f.path,
        lateral json_each(f.payload, '$.filings.recent.form') j
    where j.value->>'$' in ('10-Q','10-K','10-Q/A','10-K/A','20-F','20-F/A','40-F','40-F/A')
), latest_report as (
    select * from report_rows where report_date is not null and filed is not null and accession is not null
    qualify row_number() over (partition by issuer_key order by report_date desc, filed desc, accession desc) = 1
), raw_facts as (
    {{ sec_companyfacts_us_gaap(facts, allow_missing=true) }}
), observations as (
    select i.issuer_key, t.metric, t.tag, t.priority,
        try_cast(j.value->>'start' as date) as period_start, try_cast(j.value->>'end' as date) as period_end,
        try_cast(j.value->>'filed' as date) as filed, j.value->>'accn' as accession,
        try_cast(j.value->>'val' as decimal(38,6)) as reported_value
    from issuers i join raw_facts f on i.facts_path = f.path
    cross join metric_tags t, lateral json_each(json_extract(f.facts, '$."' || t.tag || '".units.USD')) j
    where j.value->>'form' in ('10-Q','10-K','10-Q/A','10-K/A','20-F','20-F/A','40-F','40-F/A')
      and try_cast(j.value->>'filed' as date) <= cast(i.observed_at as date)
), discrete as (
    select issuer_key, metric, tag, priority, period_start, period_end, filed, accession,
        date_diff('day', period_start, period_end) as duration_days,
        case when count(distinct reported_value) = 1 then min(reported_value) end as value
    from observations
    where date_diff('day', period_start, period_end) between 70 and 110 and accession is not null
    group by all
), pairs as (
    select c.issuer_key, c.metric, c.tag, c.period_start, c.period_end, c.filed, c.accession,
        c.value as current_value, p.period_start as prior_start, p.period_end as prior_end, p.value as prior_value
    from discrete c join latest_report r on c.issuer_key = r.issuer_key and c.period_end = r.report_date
    left join discrete p on p.issuer_key = c.issuer_key and p.tag = c.tag and p.accession = c.accession
        and p.filed = c.filed and date_diff('day', p.period_end, c.period_end) between 350 and 380
        and abs(p.duration_days - c.duration_days) <= 7
    qualify row_number() over (partition by c.issuer_key, c.metric order by
        (c.value is not null and p.value is not null) desc, (c.value is not null) desc,
        c.filed desc, c.priority, abs(date_diff('day', p.period_end, c.period_end) - 365) nulls last,
        c.accession desc, c.period_start desc, p.period_start desc) = 1
)
select i.* exclude (facts_path, filings_path), m.metric, r.report_date, r.form as latest_report_form,
    r.accession as latest_report_accession,
    p.tag, p.period_start, p.period_end, p.prior_start, p.prior_end, p.filed, p.accession,
    p.current_value, p.prior_value, p.current_value - p.prior_value as delta_usd,
    case when p.prior_value > 0 then (p.current_value - p.prior_value) / p.prior_value end as growth,
    case when p.accession is not null then 'https://www.sec.gov/Archives/edgar/data/' || i.cik || '/'
        || replace(p.accession, '-', '') || '/' || p.accession || '-index.html' end as source_url,
    case when i.cik is null then i.mapping_status
        when i.facts_path is null or i.filings_path is null then 'missing_sec_original'
        when r.report_date is null then 'missing_periodic_filing'
        when p.current_value is null then 'missing_discrete_current'
        when p.prior_value is null then 'missing_comparable_prior'
        else 'comparable' end as status
from issuers i cross join metrics m
left join latest_report r using (issuer_key)
left join pairs p on p.issuer_key = i.issuer_key and p.metric = m.metric
