{% set company_input = var('investor2_kioxia_quarters_input', '') %}
{% set output = var('investor2_kioxia_annual_export', '') %}
{% set flow = ['revenue', 'operating_income', 'ordinary_income', 'net_income', 'profit_ifrs',
    'cf_operating', 'cf_investing', 'cf_financing', 'gross_profit', 'sga', 'capex'] %}
{% set stock = ['total_assets', 'net_assets', 'total_liabilities', 'total_equity',
    'shareholders_equity', 'cash', 'bps'] %}
{% set canonical_sources = edinetdb_canonical_quarter_sources() %}
{% set export_query %}
copy (
    with companies as (
        select company_ordinal, company
        from read_ndjson('{{ company_input | replace("'", "''") }}',
            columns = {company_ordinal: 'INTEGER', company: 'JSON'})
    ), quarters as (
        select company_ordinal, list((
            select json_group_object(key, value) from (
                select key,
                    case key
                        when 'canonical_eligible' then to_json(q.canonical_eligible)
                        when 'quarantine_reason' then to_json(q.quarantine_reason)
                        else value
                    end as value, 0 as field_group, id as position
                from json_each(case when json_type(q.record) = 'OBJECT' then q.record
                    else error('EDINET quarterly record must be an object') end)
                union all
                select 'canonical_eligible', to_json(q.canonical_eligible), 1, 0
                where not json_exists(q.record, '$.canonical_eligible')
                union all
                select 'quarantine_reason', to_json(q.quarantine_reason), 2, 0
                where not json_exists(q.record, '$.quarantine_reason')
                order by field_group, position
            )
        ) order by ordinal) as quarterly,
            count(*) as total, count(*) filter (where canonical_eligible) as eligible
        from {% raw %}{{ ref('stg_edinetdb__investor2_kioxia_quarters') }}{% endraw %} q group by company_ordinal
    ), annual_records as (
        select company_ordinal, list(record order by fiscal_year) as annual
        from {% raw %}{{ this }}{% endraw %} group by company_ordinal
    )
    select [{% for source in canonical_sources %}'{{ source }}'{{ ',' if not loop.last }}{% endfor %}]::varchar[] as allowlisted_source_types,
        json_object('fetched_quarter_rows', coalesce(sum(q.total), 0),
            'canonical_eligible_quarter_rows', coalesce(sum(q.eligible), 0),
            'quarantined_quarter_rows', coalesce(sum(q.total - q.eligible), 0)) as counts,
        coalesce(list(json_merge_patch(company, json_object(
            'quarterly', coalesce(q.quarterly, []),
            'annual_derived_from_quarters', coalesce(a.annual, [])
        )) order by c.company_ordinal), []) as companies,
        max(nullif(company->>'$.projection.fetched_at', '')) as retrieved_at_max
    from companies c left join quarters q using (company_ordinal)
    left join annual_records a using (company_ordinal)
) to '{{ output | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if output else []) }}

with input as (
    select * from {{ ref('stg_edinetdb__investor2_kioxia_quarters') }}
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
        count(quarter) = 4 and coalesce(bool_and(canonical_eligible)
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
