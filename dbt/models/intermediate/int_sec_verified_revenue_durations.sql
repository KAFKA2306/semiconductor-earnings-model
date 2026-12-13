{% set src = var('verified_revenue_duration_input', '') %}
{% set dest = var('verified_revenue_duration_export', '') %}
{{ config(post_hook=[
    "copy (select record from {{ this }} " ~
    "order by company_id, concept, end_raw, start_raw, accession, first_metric, first_row) to '"
    ~ (dest | replace("'", "''")) ~ "' (format json, array true)"
] if dest else []) }}

with candidates as (
    {% if src %}
    select * from read_ndjson('{{ src | replace("'", "''") }}',
        columns = {metric_ordinal: 'BIGINT', row_ordinal: 'BIGINT', company_id: 'VARCHAR',
            entity_id: 'VARCHAR', concept: 'VARCHAR', ticker: 'VARCHAR',
            unit: 'VARCHAR', taxonomy: 'VARCHAR', source_url: 'VARCHAR',
            value_key: 'VARCHAR', fact: 'JSON'})
    {% else %}
    select null::bigint as metric_ordinal, null::bigint as row_ordinal, null::varchar as company_id,
        null::varchar as entity_id, null::varchar as concept, null::varchar as ticker,
        null::varchar as unit, null::varchar as taxonomy, null::varchar as source_url,
        null::varchar as value_key,
        null::json as fact where false
    {% endif %}
), facts as (
    select *, fact->>'start' as start_raw, fact->>'end' as end_raw,
        fact->>'accn' as accession, fact->>'form' as form,
        {{ sec_revenue_source_date('fact', 'start') }} as start_date,
        {{ sec_revenue_source_date('fact', 'end') }} as end_date
    from candidates
), durations as (
    select *, date_diff('day', start_date, end_date) as duration_days,
        first_value(metric_ordinal) over original as first_metric,
        first_value(row_ordinal) over original as first_row
    from facts
    where end_date > start_date
      and form in ('10-Q', '10-K', '20-F', '40-F', '6-K')
      and nullif(accession, '') is not null
    window original as (
        partition by company_id, concept, start_raw, end_raw, value_key, accession, form
        order by metric_ordinal, row_ordinal
    )
    qualify row_number() over (
        partition by company_id, concept, start_raw, end_raw, value_key, accession, form
        order by metric_ordinal desc, row_ordinal desc
    ) = 1
)
select metric_ordinal, row_ordinal, duration_days, coalesce(company_id, 'None') as company_id,
    coalesce(concept, 'None') as concept, start_raw, end_raw, accession, first_metric, first_row,
    json_object(
        'schema_version', 'verified-revenue-actual.v1',
        'company_id', durations.company_id,
        'entity_id', coalesce(nullif(entity_id, ''), case when nullif(trim(ticker), '') is not null then 'US:' || upper(trim(ticker)) end),
        'ticker', ticker, 'metric', 'revenue',
        'value', fact->'val',
        'unit', coalesce(nullif(unit, ''), 'USD'),
        'taxonomy', coalesce(nullif(taxonomy, ''), 'us-gaap'),
        'concept', durations.concept,
        'period_start', fact->'start', 'period_end', fact->'end', 'duration_days', duration_days,
        'accession_number', fact->'accn', 'document_type', fact->'form', 'fiscal_year', fact->'fy',
        'fiscal_period', fact->'fp', 'filed', fact->'filed', 'frame', fact->'frame',
        'source', 'SEC Company Facts API', 'source_url', source_url
    ) as record
from durations
