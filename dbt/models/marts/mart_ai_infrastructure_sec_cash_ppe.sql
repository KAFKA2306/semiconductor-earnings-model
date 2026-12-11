{% set context = var('ai_infrastructure_sec_context', '') %}
{% set sources = var('ai_infrastructure_sec_companyfacts', []) %}
{% set concept = var('ai_infrastructure_sec_concept', '') | replace("'", "''") %}
{% set export_path = var('ai_infrastructure_sec_export', '') %}
{% set export_query %}
copy (
    with companies as (
        select company_ordinal, ticker, source_sha256
        from read_ndjson('{{ context | replace("'", "''") }}',
            columns = {company_ordinal: 'INTEGER', ticker: 'VARCHAR', source_sha256: 'VARCHAR'})
    ), counts as (
        select company_ordinal, count(*) as observations
        from {% raw %}{{ this }}{% endraw %} group by company_ordinal
    ), issues as (
        select first(c.ticker || ': only ' || coalesce(n.observations, 0) ||
            ' complete quarterly cash-PP&E observations' order by c.company_ordinal)
            filter (where coalesce(n.observations, 0) < 4) as issue
        from companies c left join counts n using (company_ordinal)
    )
    select case when (select issue from issues) is not null then error((select issue from issues))
        else json_object(
            'schema_version', 'ai-infrastructure-sec-cash-ppe.v2',
            'publisher', 'U.S. Securities and Exchange Commission',
            'source_api', 'SEC Company Facts',
            'concept', '{{ concept }}',
            'concept_id', '{{ var("ai_infrastructure_sec_concept_id", "") | replace("'", "''") }}',
            'company_count', count(distinct record->>'ticker'),
            'observations', coalesce(list(record order by company_ordinal, period_end, annual_order, quarter), []),
            'source_hashes', (select to_json(map(list(ticker order by company_ordinal),
                list(source_sha256 order by company_ordinal))) from companies)
        ) end as publication
    from {% raw %}{{ this }}{% endraw %}
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with input as (
    {% if context %}
    select c.*, json_extract(s.content::json, '/facts/us-gaap/{{ concept }}/units/USD') as facts
    from read_ndjson('{{ context | replace("'", "''") }}',
        columns = {company_ordinal: 'INTEGER', ticker: 'VARCHAR', entity: 'VARCHAR', cik: 'VARCHAR',
            source_url: 'VARCHAR', source_sha256: 'VARCHAR', path: 'VARCHAR'}) c
    left join read_text([
        {% for path in sources %}'{{ path | replace("'", "''") }}'{{ ',' if not loop.last }}{% endfor %}
    ]) s on s.filename = c.path
    {% else %}
    select null::integer as company_ordinal, null::varchar as ticker, null::varchar as entity,
        null::varchar as cik, null::varchar as source_url, null::varchar as source_sha256,
        null::json as facts where false
    {% endif %}
), fields as (
    select company_ordinal, cast(f.key as bigint) as ordinal,
        f.value->>'start' as start_date, f.value->>'end' as end_date,
        f.value->>'filed' as filed, f.value->>'accn' as accession,
        f.value->>'form' as form, f.value->'val' as amount, f.value->'fy' as fiscal_year,
        json_object('start', f.value->'start', 'end', f.value->'end', 'val', f.value->'val',
            'accn', f.value->'accn', 'filed', f.value->'filed', 'form', f.value->'form',
            'fy', f.value->'fy', 'fp', f.value->'fp') as source_fact
    from input, lateral json_each(case when facts is null then error('{{ concept }} not found')
        else facts end) f
), reported as (
    select *, date_diff('day', start_date::date, end_date::date) as days,
        min(ordinal) over (partition by company_ordinal, start_date, end_date, form) as fact_order
    from fields
    where form in ('10-Q', '10-K') and nullif(start_date, '') is not null
        and nullif(end_date, '') is not null and nullif(filed, '') is not null
        and nullif(accession, '') is not null and json_type(amount) in ('BIGINT', 'UBIGINT', 'DOUBLE')
    qualify row_number() over (partition by company_ordinal, start_date, end_date, form
        order by filed, accession, ordinal) = 1
), fiscal_years as (
    select *, row_number() over (partition by company_ordinal order by end_date, fact_order) as annual_order
    from reported where form = '10-K' and days between 300 and 400
), complete as (
    select a.company_ordinal, a.annual_order, a.end_date as annual_end,
        a.source_fact as annual_fact, a.amount as annual_amount, a.filed as annual_filed,
        coalesce(nullif(a.fiscal_year::varchar, '0')::json, to_json(year(a.end_date::date))) as fiscal_year,
        list(q.end_date order by q.end_date, q.fact_order) as ends,
        list(q.amount order by q.end_date, q.fact_order) as amounts,
        list(q.source_fact order by q.end_date, q.fact_order) as sources,
        list(q.filed order by q.end_date, q.fact_order) as filings
    from fiscal_years a
    join reported q on a.company_ordinal = q.company_ordinal and a.start_date = q.start_date
        and q.form = '10-Q' and q.end_date < a.end_date and q.days between 60 and 300
    group by all
    having count(*) = 3
), inputs as (
    select company_ordinal, annual_order, quarter, fiscal_year,
        ([ends[1], ends[2], ends[3], annual_end])[quarter] as period_end,
        ([amounts[1], amounts[2], amounts[3], annual_amount])[quarter] as current_amount,
        ([0::json, amounts[1], amounts[2], amounts[3]])[quarter] as previous_amount,
        greatest(([filings[1], filings[2], filings[3], annual_filed])[quarter],
            (['', filings[1], filings[2], filings[3]])[quarter]) as as_of,
        ([ [sources[1]], [sources[2], sources[1]], [sources[3], sources[2]],
            [annual_fact, sources[3]] ])[quarter] as source_facts
    from complete cross join range(1, 5) periods(quarter)
), amounts as (
    select *, case when json_type(current_amount) != 'DOUBLE' and json_type(previous_amount) != 'DOUBLE'
        then to_json(current_amount::hugeint - previous_amount::hugeint)
        else to_json(current_amount::double - previous_amount::double) end as value
    from inputs
), eligible as (
    select * from amounts
    qualify min(value::double) over (partition by company_ordinal, annual_order) >= 0
)
select e.company_ordinal, period_end, annual_order, quarter, json_object(
    'id', lower(i.ticker) || ':' || period_end || ':cash-paid-for-property-plant-equipment:actual',
    'entity', i.entity, 'ticker', i.ticker, 'cik', i.cik,
    'concept_id', '{{ var("ai_infrastructure_sec_concept_id", "") | replace("'", "''") }}',
    'sec_concept', '{{ concept }}',
    'definition', 'Cash paid to acquire property, plant and equipment as reported under the SEC XBRL cash-flow concept; not total company CapEx when leases or other non-cash additions are included.',
    'value_type', 'actual', 'value', value, 'unit', 'USD', 'period_end', period_end, 'period_type', 'quarter',
    'fiscal_year', fiscal_year, 'fiscal_period', 'Q' || quarter, 'as_of', as_of,
    'source_tier', 'primary_regulatory', 'source_url', i.source_url, 'source_sha256', i.source_sha256,
    'formula', (['Q1 year-to-date', 'Q2 year-to-date - Q1 year-to-date',
        'Q3 year-to-date - Q2 year-to-date', 'FY - Q3 year-to-date'])[quarter],
    'source_facts', source_facts
) as record
from eligible e join input i on i.company_ordinal = e.company_ordinal
qualify row_number() over (partition by e.company_ordinal order by period_end desc, annual_order desc, quarter desc) <= 8
