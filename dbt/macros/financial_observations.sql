{% macro distinct_financial_observations(relation) %}
with scored as (
    select kind, ordinal, record, (
        select count(*)
        from json_each(record)
        where cast(value as varchar) not in ('null', '""', '[]', '{}')
    ) as completeness
    from {{ relation }}
    where kind = 'observation'
)
select kind, ordinal, record
from scored
qualify row_number() over (
    partition by record->>'entity_id', record->>'concept_id', record->>'value_type',
        record->>'period_start', record->>'period_end', record->>'fiscal_period',
        record->>'scope', record->>'segment', record->>'geography', record->>'unit',
        record->>'source_url', record->>'accession',
        case when json_exists(record, '$.revision') then record->>'revision' else '0' end
    order by completeness desc, ordinal
) = 1
{% endmacro %}

{% macro sec_quarter_fact(fact, entity, context, source_kind, kind=none, include_fiscal_year=true) %}
json_object(
            'entity_id', {{ entity }},
            {% if kind is not none %}'kind', '{{ kind }}',{% endif %}
            'fact_tag', {{ fact }}->'tag',
            'unit', {{ fact }}->'unit',
            'reported_value', {{ fact }}->'val',
            'period_start', {{ fact }}->'start',
            'period_end', {{ fact }}->'end',
            'duration_days', {{ fact }}->'duration_days',
            'form', {{ fact }}->'form',
            {% if include_fiscal_year %}'fiscal_year', {{ fact }}->'fy',{% endif %}
            'fiscal_period', {{ fact }}->'fp',
            'filed', {{ fact }}->'filed',
            'accession', {{ fact }}->'accn',
            'source_url', case when json_type({{ fact }}->'accn') = 'VARCHAR' then
                'https://www.sec.gov/Archives/edgar/data/' || {{ context }}.cik || '/'
                || replace({{ fact }}->>'accn', '-', '') || '/' || ({{ fact }}->>'accn') || '-index.html'
                else error('Missing or invalid SEC accession') end,
            'source_api_url', {{ context }}.source_api_url,
            'source_kind', '{{ source_kind }}',
            'retrieved_at', {{ context }}.retrieved_at
        )
{% endmacro %}

{% macro sec_companyfacts_us_gaap(sec_paths, allow_missing=false) %}
    {% if sec_paths %}
    select filename as path,
        case when json_type(content::json, '$.facts."us-gaap"') = 'OBJECT'
            then json_extract(content::json, '$.facts."us-gaap"')
            {% if allow_missing %}when not json_exists(content::json, '$.facts."us-gaap"') then null{% endif %}
            else error('Missing or invalid SEC US GAAP facts: ' || filename)
        end as facts
    from read_text([
        {% for path in sec_paths %}'{{ path | replace("'", "''") }}'{{ ',' if not loop.last }}{% endfor %}
    ])
    {% else %}
    select null::varchar as path, null::json as facts where false
    {% endif %}
{% endmacro %}

{% macro financial_observation(fields) %}
(
    select json_group_object(key, value)
    from (
        select key, value from json_each({{ fields }})
        union all
        select key, value from json_each(json_object(
            'value', null, 'value_low', null, 'value_high', null, 'currency', null,
            'period_start', null, 'period_end', null, 'period_type', 'unknown', 'fiscal_year', null,
            'fiscal_period', null, 'scope', 'consolidated', 'segment', null, 'geography', null,
            'as_of', null, 'observed_at', null, 'filed_at', null, 'revision', 0,
            'source_name', null, 'source_api_url', null, 'document_form', null, 'accession', null,
            'source_tag', null, 'model_id', null, 'formula', null, 'assumptions', '[]'::json,
            'evidence_ids', '[]'::json, 'supersedes_id', null, 'quality_flags', '[]'::json
        )) as defaults
        where not list_contains(json_keys({{ fields }}), defaults.key)
    ) attributes
)
{% endmacro %}

{% macro verified_sec_fact_date(fact, field, overrides=none) -%}
    {%- set overrides = fact if overrides is none else overrides %}
    case
        when json_exists({{ overrides }}, '{{ field }}_date') then cast(({{ overrides }})->>'{{ field }}_date' as date)
        when left(({{ fact }})->>'{{ field }}', 4) <> '0000'
            then try_strptime(({{ fact }})->>'{{ field }}', '%Y-%m-%d')::date
    end
{%- endmacro %}

{% macro flat_sec_facts(companies) %}
select coalesce(list(fact.value order by company.company_ordinal, fact.key::bigint), [])
from ({{ companies }}) company, lateral json_each(
    case when json_type(company.record, '$.facts') = 'ARRAY' then company.record->'facts'
         else error('Missing SEC company facts array') end
) fact
{% endmacro %}

{% macro export_sec_flat_facts(index_paths, export_paths) %}
    {% for index_path, export_path in zip(index_paths, export_paths) %}
        {% set query %}
            copy (
                with companies as (
                    select company.key::bigint as company_ordinal, company.value as record
                    from read_text('{{ index_path | replace("'", "''") }}') source,
                    lateral json_each(case when json_type(content::json, '$.companies') = 'ARRAY'
                        then content::json->'companies' else error('Missing SEC companies array') end) company
                )
                select ({{ flat_sec_facts('select company_ordinal, record from companies') }}) as facts
            ) to '{{ export_path | replace("'", "''") }}' (format json, array true)
        {% endset %}
        {% do run_query(query) %}
    {% endfor %}
{% endmacro %}

{% macro export_google_sheets_tables(source, output, aliases, derived_metrics) %}
    {% set query %}
        copy (
            with fields as (
                select sheet.key::bigint as sheet, sheet.value->>'name' as sheet_name,
                    data_row.key::bigint + 2 as source_row, header.key::bigint as column_number,
                    json_extract_string(header.value, '$') as column_name,
                    json_extract(data_row.value, '/' || header.key) as cell
                from read_text('{{ source | replace("'", "''") }}'),
                    lateral json_each(content::json) sheet,
                    lateral json_each(sheet.value->'cells') data_row,
                    lateral json_each(sheet.value->'headers') header
                where (json_extract_string(header.value, '$')) <> ''
            ), unique_fields as (
                select sheet, sheet_name, source_row, column_name, min(column_number) as first_column,
                    last(cell order by column_number) as cell
                from fields
                group by sheet, sheet_name, source_row, column_name
            ), rows as (
                select sheet, sheet_name, source_row,
                    to_json(map(list(column_name order by first_column), list(cell order by first_column))) as row
                from unique_fields
                group by sheet, sheet_name, source_row
                having count(*) filter (where cell is not null and cell <> 'null'::json) > 0
            ), wide_financials as (
                select f.sheet, f.source_row,
                    list(struct_pack(header := f.column_name, metric := a.value->>'$', raw := f.cell)
                        order by f.first_column) as facts
                from unique_fields f
                join rows r using (sheet, source_row)
                join json_each('{{ aliases | tojson | replace("'", "''") }}'::json) a on a.key = f.column_name
                where f.sheet_name in ('financials', 'annual_financials', 'latest_capex')
                    and r.row->>'metric' is null and f.cell is not null and f.cell <> 'null'::json
                    and not list_contains(from_json('{{ derived_metrics | tojson | replace("'", "''") }}', '["VARCHAR"]'),
                        a.value->>'$')
                group by f.sheet, f.source_row
            )
            select sheet, source_row, row, facts,
                coalesce(nullif(row->'company_name', 'null'::json), nullif(row->'security_name', 'null'::json),
                    row->'name') as company_name,
                case when sheet_name in ('index_membership', 'us_index_master') then json_object(
                    'index_name', coalesce(nullif(row->'index_name', 'null'::json), row->'index'),
                    'security_ticker_or_code', coalesce(nullif(row->'security_ticker_or_code', 'null'::json),
                        nullif(row->'ticker', 'null'::json), row->'security_code'),
                    'security_name', row->'security_name',
                    'source_url', coalesce(nullif(row->'source_url', 'null'::json), nullif(row->'url', 'null'::json),
                        nullif(row->'original_source_url', 'null'::json), row->'source'),
                    'verification_status', row->'verification_status'
                ) end as membership
            from rows left join wide_financials using (sheet, source_row)
            order by sheet, source_row
        ) to '{{ output | replace("'", "''") }}' (format json, array true)
    {% endset %}
    {% do run_query(query) %}
{% endmacro %}

{% macro export_merged_earnings_ledger(source, output) %}
    {% set query %}
        copy (
            with batches as (
                select batch.key::integer as batch, item.key::bigint as ordinal, item.value as record,
                    case when json_type(item.value, '$.event_id') = 'VARCHAR' then item.value->>'event_id'
                         else error('Missing or invalid earnings event_id') end as event_id
                from read_text('{{ source | replace("'", "''") }}') source,
                    lateral json_each(content::json) batch, lateral json_each(batch.value) item
            ), eligible as (
                select *, batch < 2 as accepted
                from batches
                where batch < 3 or not exists (
                    select 1 from batches prior where prior.batch < 2 and prior.event_id = batches.event_id
                )
            ), merged as (
                select accepted, event_id,
                    first(record order by batch desc, ordinal desc) as record,
                    min(row(batch, ordinal)) as first_position
                from eligible
                group by accepted, event_id
            )
            select coalesce(list(record order by first_position) filter (where accepted), []) as accepted,
                coalesce(list(record order by first_position) filter (where not accepted), []) as rejected
            from merged
        ) to '{{ output | replace("'", "''") }}' (format json, array true)
    {% endset %}
    {% do run_query(query) %}
{% endmacro %}

{% macro edinetdb_canonical_quarter_sources() %}
    {{ return(['edinet_annual', 'edinet_quarterly', 'quarterly_disclosure']) }}
{% endmacro %}
