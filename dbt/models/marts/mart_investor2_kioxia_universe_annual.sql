{% set input = var('investor2_kioxia_quarters_input', '') %}
{% set output = var('investor2_kioxia_annual_export', '') %}
{% set flow = ['revenue', 'operating_income', 'ordinary_income', 'net_income', 'profit_ifrs',
    'cf_operating', 'cf_investing', 'cf_financing', 'gross_profit', 'sga', 'capex'] %}
{% set stock = ['total_assets', 'net_assets', 'total_liabilities', 'total_equity',
    'shareholders_equity', 'cash', 'bps'] %}
{% set export_query %}
copy (
    select company_ordinal, list(record order by fiscal_year) as annual
    from {% raw %}{{ this }}{% endraw %} group by company_ordinal order by company_ordinal
) to '{{ output | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if output else []) }}

with input as (
    {% if input %}
    select company_ordinal, q.key::integer as ordinal, q.value as record
    from read_ndjson('{{ input | replace("'", "''") }}',
        columns = {company_ordinal: 'INTEGER', quarterly: 'JSON'}),
        lateral json_each(quarterly) q
    {% else %}
    select null::integer as company_ordinal, null::integer as ordinal, null::json as record where false
    {% endif %}
), quarters as (
    select *, (record->>'fiscal_year')::bigint as fiscal_year,
        case when json_type(record->'quarter') in ('BIGINT', 'UBIGINT', 'DOUBLE')
                and (record->>'quarter')::double in (1, 2, 3, 4)
             then (record->>'quarter')::double::integer end as quarter
    from input where json_type(record->'fiscal_year') in ('BIGINT', 'UBIGINT')
), selected as (
    select * from quarters
    qualify row_number() over (partition by company_ordinal, fiscal_year, quarter order by ordinal desc) = 1
), annual as (
    select company_ordinal, fiscal_year,
        count(quarter) = 4 as complete,
        count(quarter) = 4 and coalesce(bool_and((record->>'canonical_eligible')::boolean)
            filter (where quarter is not null), false) as canonical,
        coalesce(list(json_object('quarter', quarter, 'source_type', record->'source_type',
            'doc_id', record->'doc_id', 'edinet_filing_url', record->'edinet_filing_url')
            order by quarter) filter (where quarter is not null), []) as source_quarters,
        first(record) filter (where quarter = 4) as closing
        {% for name in flow %}
        , case when count(*) filter (where quarter is not null and (record->>'{{ name }}') is not null) = 4
            then case when count(*) filter (where quarter is not null
                and json_type(record->'{{ name }}') = 'DOUBLE') > 0
                then to_json(sum((record->>'{{ name }}')::double order by quarter) filter (where quarter is not null))
                else to_json(sum((record->>'{{ name }}')::hugeint) filter (where quarter is not null)) end
        end as {{ name }}
        {% endfor %}
    from selected group by company_ordinal, fiscal_year
)
select company_ordinal, fiscal_year,
    json_object('fiscal_year', fiscal_year, 'complete_four_quarters', complete,
        'canonical', canonical, 'source_quarters', source_quarters,
        {% for name in flow %}'{{ name }}', {{ name }}, {% endfor %}
        {% for name in stock %}'{{ name }}', closing->'{{ name }}', {% endfor %}
        'eps', null, 'eps_note', 'not_derived_from_standalone_quarters') as record
from annual
