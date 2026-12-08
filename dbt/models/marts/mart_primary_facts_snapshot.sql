{% set input_path = var('primary_snapshot_input', '') %}
{% set export_path = var('primary_snapshot_export', '') %}
{% set export_query %}
copy (
    select any_value(record) filter (where kind = 'header') as header,
        coalesce(to_json(list(record order by ordinal) filter (where kind = 'period')), '[]'::json) as periods,
        coalesce(to_json(list(record order by ordinal) filter (where kind = 'source')), '[]'::json) as sources
    from {% raw %}{{ this }}{% endraw %}
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with document as materialized (
    {% if input_path %}
    select content::json as api from read_text('{{ input_path | replace("'", "''") }}')
    {% else %}
    select null::json as api where false
    {% endif %}
), input as (
    select e.key::bigint as company_ordinal, e.value as company
    from document, lateral json_each(api, '$.companies') e
), facts as (
    select company_ordinal, company, f.key::bigint as fact_ordinal, f.value as fact,
        f.value->>'kind' as kind, f.value->>'period_start' as period_start, f.value->>'period_end' as period_end
    from input, lateral json_each(company, '$.facts') f
    where (company->>'class') = 'public'
        and (company->>'quantitative_status') = 'reported_facts_same_period'
), company_periods as (
    select company_ordinal, period_start, period_end
    from facts
    where kind in ('operating_cash_flow','capital_expenditures')
    group by company_ordinal, period_start, period_end
    having count(distinct kind) = 2
), winning_periods as (
    select period_start, period_end
    from company_periods
    group by period_start, period_end
    qualify rank() over (order by count(*) desc) = 1
), candidates as (
    select count(*) as candidates from winning_periods
), latest_facts as (
    select f.*
    from facts f join winning_periods w using (period_start, period_end)
    where (select candidates from candidates) = 1
    qualify row_number() over (partition by company_ordinal, kind order by fact_ordinal desc) = 1
), selected as (
    select company_ordinal, any_value(company) as company,
        any_value(period_start) as period_start, any_value(period_end) as period_end,
        any_value(fact) filter (where kind = 'operating_cash_flow') as ocf,
        any_value(fact) filter (where kind = 'capital_expenditures') as capex
    from latest_facts
    group by company_ordinal
    having count(*) = 2 and count(*) filter (where kind in ('operating_cash_flow','capital_expenditures')) = 2
)
select 'period' as kind, row_number() over (order by period_start, period_end) as ordinal,
    json_object('start', period_start, 'end', period_end) as record
from winning_periods
union all
select 'source', company_ordinal,
    json_object('id', company->'id', 'label', company->'name', 'ticker', company->'ticker',
        'period_start', period_start, 'period_end', period_end,
        'operating_cash_flow_usd', ocf->'reported_value', 'capital_expenditures_usd', capex->'reported_value',
        'operating_cash_flow_fact_tag', ocf->'fact_tag', 'capital_expenditures_fact_tag', capex->'fact_tag',
        'operating_cash_flow_accession', ocf->'accession', 'capital_expenditures_accession', capex->'accession',
        'operating_cash_flow_source_url', ocf->'source_url', 'capital_expenditures_source_url', capex->'source_url',
        'source_api_url', capex->'source_api_url', 'source_kind', 'SEC EDGAR Companyfacts / 10-Q')
from selected

union all
select 'header', 0,
    case when json_exists(api, '$.generated_at') and json_exists(api, '$.content_hash')
        then json_object('generated_at', api->'generated_at', 'content_hash', api->'content_hash')
        else error('primary API is missing generation time or content hash') end
from document
