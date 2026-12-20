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

{% macro sec_companyfacts_documents(sec_paths) %}
    {% if sec_paths %}
    select filename as path, content::json as doc from read_text([
        {% for path in sec_paths %}'{{ path | replace("'", "''") }}'{{ ',' if not loop.last }}{% endfor %}
    ])
    {% else %}
    select null::varchar as path, null::json as doc where false
    {% endif %}
{% endmacro %}

{% macro sec_companyfacts_taxonomy(doc, taxonomy, path) %}
    case
        when {{ taxonomy }} = 'us-gaap' and json_type({{ doc }}, '$.facts."us-gaap"') = 'OBJECT'
            then json_extract({{ doc }}, '$.facts."us-gaap"')
        when {{ taxonomy }} = 'ifrs-full' and json_type({{ doc }}, '$.facts."ifrs-full"') = 'OBJECT'
            then json_extract({{ doc }}, '$.facts."ifrs-full"')
        else error('Missing or invalid SEC ' || {{ taxonomy }} || ' facts: ' || {{ path }})
    end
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

{% macro verified_sec_fact_date(fact, field) -%}
    case
        when json_exists({{ fact }}, '{{ field }}_date') then cast(({{ fact }})->>'{{ field }}_date' as date)
        when left(({{ fact }})->>'{{ field }}', 4) <> '0000'
            then try_strptime(({{ fact }})->>'{{ field }}', '%Y-%m-%d')::date
    end
{%- endmacro %}

{# Preserve date.fromisoformat for raw SEC revenue periods, without changing the disclosed string. #}
{% macro sec_revenue_source_date(fact, field) -%}
    {%- set text = "(" ~ fact ~ ")->>'" ~ field ~ "'" -%}
    {%- set week = "rpad(replace(" ~ text ~ ", '-', ''), 8, '1')" -%}
    {%- set parsed = "try_strptime(" ~ week ~ ", '%GW%V%u')::date" %}
    case
        when json_type(({{ fact }}), '$.{{ field }}') is distinct from 'VARCHAR' or left({{ text }}, 4) = '0000' then null
        when regexp_full_match({{ text }}, '[0-9]{4}-[0-9]{2}-[0-9]{2}') then try_strptime({{ text }}, '%Y-%m-%d')::date
        when regexp_full_match({{ text }}, '[0-9]{8}') then try_strptime({{ text }}, '%Y%m%d')::date
        when regexp_full_match({{ text }}, '[0-9]{4}(-W[0-9]{2}(-[1-7])?|W[0-9]{2}[1-7]?)')
            and {{ parsed }} between date '0001-01-01' and date '9999-12-31'
            and strftime({{ parsed }}, '%GW%V%u') = {{ week }} then {{ parsed }}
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

{% macro workbook_cell(row, names) -%}
    {%- if names | length > 1 %} coalesce( {% endif -%}
    {%- for name in names -%}
      nullif({{ row }}->'{{ name }}', 'null'::json){{ ',' if not loop.last }}
    {%- endfor -%}
    {%- if names | length > 1 %} ) {% endif -%}
{%- endmacro %}

{% macro workbook_optional_value(cell) -%}
(select case json_type(v)
    when 'NULL' then null
    when 'VARCHAR' then case when (v->>'$') <> '' then v end
    when 'BOOLEAN' then case when v::boolean then v end
    when 'BIGINT' then case when v::bigint <> 0 then v end
    when 'UBIGINT' then case when v::ubigint <> 0 then v end
    when 'DOUBLE' then case when v::double <> 0 then v end
    when 'ARRAY' then case when json_array_length(v) > 0 then v end
    when 'OBJECT' then case when len(json_keys(v)) > 0 then v end
    else v end from (select {{ cell }} as v))
{%- endmacro %}

{% macro workbook_date(cell, whitespace) -%}
(select case when regexp_full_match(v, '[0-9]{4}/[0-9]{1,2}/[0-9]{1,2}')
    then split_part(v, '/', 1) || '-' || lpad(split_part(v, '/', 2), 2, '0') ||
        '-' || lpad(split_part(v, '/', 3), 2, '0')
    else v end from (select nullif(regexp_replace(
      case when json_type({{ cell }}) = 'BOOLEAN' then case when ({{ cell }})::boolean then 'True' else 'False' end
        else ({{ cell }})->>'$' end, '^{{ whitespace }}+|{{ whitespace }}+$', '', 'g'), '') as v))
{%- endmacro %}

{% macro workbook_number(cell, whitespace) -%}
{# Keep exact integral strings, including trailing zeroes and exponents. Use
   binary floats only for fractional cells, as the workbook adapter did. #}
(select case
    when v is null or json_type(v) = 'NULL' then null
    when json_type(v) = 'BOOLEAN' then to_json(v::boolean::integer)
    when json_type(v) in ('BIGINT', 'UBIGINT', 'DOUBLE') then v
    when not regexp_full_match(t, '[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?') then null
    when digits = '' then '0'::json
    when shifts is null or shifts > 4000 then error('Workbook numeric exponent exceeds import range')
    when shifts >= 0 then (sgn || digits || repeat('0', shifts))::json
    when cut > 0 and regexp_full_match(substr(digits, cut + 1), '0+')
        then (sgn || left(digits, cut))::json
    when isfinite(try_cast(t as double)) then to_json(t::double)
    else error('Workbook numeric value is not finite')
    end
    from (select {{ cell }} as v) raw
    cross join lateral (select replace(replace(regexp_replace(v->>'$', '^{{ whitespace }}+|{{ whitespace }}+$', '', 'g'), ',', ''), '_', '') as t)
    cross join lateral (select regexp_extract(t, '^[+-]?([0-9]*)', 1) as whole,
        regexp_extract(t, '\.([0-9]*)', 1) as fraction,
        regexp_extract(t, '[eE]([+-]?[0-9]+)$', 1) as exponent)
    cross join lateral (select ltrim(whole || fraction, '0') as digits,
        case when starts_with(t, '-') then '-' else '' end as sgn,
        cast(try_cast(coalesce(nullif(exponent, ''), '0') as integer) as bigint) - length(fraction) as shifts)
    cross join lateral (select length(digits) + shifts as cut))
{%- endmacro %}

{% macro export_google_sheets_tables(source, output, aliases, derived_metrics, event_types, backlog_fields, backlog_numeric_fields) %}
    {% set event_whitespace = '[\\s\\x{000B}\\x{001C}-\\x{001F}\\x{0085}\\x{00A0}\\x{1680}\\x{2000}-\\x{200A}\\x{2028}\\x{2029}\\x{202F}\\x{205F}\\x{3000}]' %}
    {% set query %}
        copy (
            with sheets as (
                select sheet.key::bigint as sheet, sheet.value->>'name' as sheet_name, sheet.value as tab
                from read_text('{{ source | replace("'", "''") }}'), lateral json_each(content::json) sheet
            ), classified_sheets as (
                select sheet, case
                    when sheet_name in ('readme', 'index_membership', 'us_index_master', 'decision_framework', 'coverage',
                        'data_dictionary', 'data_quality', 'sources', 'ingestion_status') then 'metadata'
                    when sheet_name in ('dashboard') then 'presentation'
                    when sheet_name in ('issuer_master', 'company_master', 'financials', 'annual_financials', 'latest_capex',
                        'capex_events', 'capex_plans', 'project_capex', 'capex_projects', 'facilities',
                        'orders_backlog', 'main_customers', 'demand_commitments', 'customer_commitments', 'capacity_metrics') then 'canonical'
                    when sheet_name in ('decision_evidence', 'decision_view', 'economics_model', 'project_lifecycle') then 'derived'
                    when list_has_all(headers, ['entity_id', 'metric', 'value'])
                      or (list_has_any(headers, ['company', 'ticker']) and list_has_any(headers, ['country', 'currency']))
                        then 'canonical'
                    when list_has_any(headers, from_json('{{ derived_metrics | tojson | replace("'", "''") }}', '["VARCHAR"]'))
                        then 'derived'
                    else 'metadata' end as classification
                from (select *, from_json(tab->'headers', '["VARCHAR"]') as headers from sheets)
            ), fields as (
                select sheet, sheet_name, data_row.key::bigint + 2 as source_row, header.key::bigint as column_number,
                    json_extract_string(header.value, '$') as column_name,
                    json_extract(data_row.value, '/' || header.key) as cell
                from sheets, lateral json_each(tab->'cells') data_row, lateral json_each(tab->'headers') header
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
            ), metric_aliases as (
                select key, value->>'$' as metric
                from json_each('{{ aliases | tojson | replace("'", "''") }}'::json)
            ), financial_inputs as (
                select f.sheet, f.source_row, f.first_column, f.column_name as header, a.metric, f.cell as raw
                from unique_fields f
                join rows r using (sheet, source_row)
                join metric_aliases a on a.key = f.column_name
                where f.sheet_name in ('financials', 'annual_financials', 'latest_capex')
                    and r.row->>'metric' is null and f.cell is not null and f.cell <> 'null'::json
                    and not list_contains(from_json('{{ derived_metrics | tojson | replace("'", "''") }}', '["VARCHAR"]'),
                        a.metric)
                union all
                select sheet, source_row, 0, null, a.metric, row->'value'
                from rows
                left join metric_aliases a on json_type(row->'metric') = 'VARCHAR' and a.key = trim(regexp_replace(
                    lower(replace(row->>'metric', chr(304), 'i' || chr(775))), '[^0-9a-z]+', '_', 'g'), '_')
                where sheet_name in ('financials', 'annual_financials', 'latest_capex')
                    and row->>'metric' is not null
            ), financial_context as (
                select f.*, r.row,
                    {{ workbook_date("r.row->'period_start'", event_whitespace) }} as period_start,
                    {{ workbook_date(workbook_cell('r.row', ['period_end', 'as_of_date']), event_whitespace) }} as period_end,
                    try_cast(regexp_extract(({{ workbook_cell('r.row', ['fiscal_year','fiscal_period','period_end']) }})->>'$',
                        '20[0-9]{2}') as integer) as fiscal_year,
                    {{ workbook_cell('r.row', ['currency','reporting_currency']) }} as currency,
                    {{ workbook_number('f.raw', event_whitespace) }} as number_value
                from financial_inputs f join rows r using (sheet,source_row)
            ), financials as (
                select sheet, source_row,
                    list(struct_pack(header := header, raw := raw, value := number_value,
                        metric := coalesce(metric, trim(regexp_replace(
                            lower(replace(row->>'metric', chr(304), 'i' || chr(775))),
                            '[^0-9a-z]+', '_', 'g'), '_')),
                        period_start := period_start, period_end := period_end,
                        fiscal_year := fiscal_year, period_type := coalesce(
                            {{ workbook_optional_value("row->'period_type'") }},
                            case when fiscal_year is not null then to_json('FY') end),
                        unit := case when header is null then coalesce({{ workbook_optional_value("row->'unit'") }},currency)
                            when ends_with(header, '_mm') then to_json(coalesce(
                                ({{ workbook_optional_value('currency') }})->>'$' || '_million', 'million'))
                            else currency end,
                        native := case when header is null then {{ workbook_cell('row', ['native_concept','concept','xbrl_tag']) }}
                            else coalesce({{ workbook_optional_value("coalesce(nullif(json_extract(row, '/' || header || '_native_concept'), 'null'::json), nullif(row->'native_concept', 'null'::json))") }},
                                to_json(header)) end
                    ) order by first_column) as facts
                from financial_context group by sheet, source_row
            ), event_inputs as (
                select sheet, source_row, sheet_name, lower(regexp_replace(
                    replace(coalesce(row->>'event_type', row->>'type'), chr(304), 'i' || chr(775)),
                    '^{{ event_whitespace }}+|{{ event_whitespace }}+$', '', 'g'
                )) as event_text
                from rows
                where sheet_name in ('capex_events', 'capex_plans', 'project_capex', 'capex_projects', 'project_lifecycle')
            ), event_candidates as (
                select *, case event_text
                    when 'expansion' then 'capacity_expansion'
                    when 'lta' then 'long_term_agreement'
                    when 'annual capex guidance' then 'capex_plan'
                    when 'committed capex' then 'capex_plan'
                    else trim(regexp_replace(event_text, '[^0-9a-z]+', '_', 'g'), '_')
                end as event_candidate
                from event_inputs
            ), project_events as (
                select sheet, source_row, case
                    when list_contains(from_json('{{ event_types | tojson | replace("'", "''") }}', '["VARCHAR"]'),
                        event_candidate) then event_candidate
                    when sheet_name in ('capex_plans', 'project_capex', 'capex_events') then 'capex_plan'
                end as event_type,
                    sheet_name <> 'capex_projects' or not exists (
                        select 1 from sheets where sheet_name = 'project_lifecycle'
                    ) as emit_event,
                    sheet_name <> 'project_lifecycle' as emit_project
                from event_candidates
            ), projected_rows as (
                select sheet, source_row, case when sheet_name = 'orders_backlog' then json_merge_patch(row, json_object(
                        'fiscal_year', coalesce(nullif(row->'fiscal_year', 'null'::json), row->'period'),
                        'orders_received', coalesce(nullif(row->'orders_received', 'null'::json), row->'orders'),
                        'order_backlog', coalesce(nullif(row->'order_backlog', 'null'::json), row->'backlog')
                    )) else row end as row, facts,
                    coalesce(identity.explicit_id, case when identity.prefix is not null then identity.ticker end)
                        as entity_value,
                    case when identity.explicit_id is null then coalesce(identity.prefix, '') else '' end as entity_prefix,
                    case when sheet_name = 'capacity_metrics' then json_object(
                        'as_of', capacity.as_of, 'metric_label', row->'metric',
                        'fiscal_year', try_cast(regexp_extract(capacity.as_of, '20[0-9]{2}') as integer),
                        'business', row->'business_or_process', 'site', row->'site', 'unit', row->'unit',
                        'facts', list_filter([
                            json_object('metric', 'capacity', 'value', capacity.current_value, 'unit', row->'unit', 'suffix', ''),
                            json_object('metric', 'utilization', 'value', capacity.utilization, 'unit', 'percent', 'suffix', ':utilization_pct'),
                            json_object('metric', 'yield', 'value', capacity.yield_rate, 'unit', 'percent', 'suffix', ':yield_pct')
                        ], lambda fact: (fact->>'value') is not null),
                        'expansion', case when capacity.target is not null and
                            not regexp_matches(lower(replace(coalesce(row->>'metric', ''), chr(304), 'i' || chr(775))),
                                'utilization|yield|allocation')
                            and not regexp_matches(lower(coalesce(row->>'unit', '')), '^%|percent')
                            and (capacity.current_value is null or case when capacity.integers
                                then capacity.target::hugeint > capacity.current_value::hugeint
                                else capacity.target::double > capacity.current_value::double end)
                            then json_object('before', capacity.current_value, 'after', capacity.target,
                                'change', case when capacity.integers then to_json(capacity.target::hugeint - capacity.current_value::hugeint)
                                    else to_json(capacity.target::double - capacity.current_value::double) end,
                                'target_date', {{ workbook_date("row->'target_date'", event_whitespace) }},
                                'evidence', {{ workbook_cell('row', ['bottleneck','source_note']) }},
                                'quality_flag', coalesce({{ workbook_optional_value("row->'quality_flag'") }}, to_json('imported_unverified')))
                        end) end as capacity_metrics,
                    case when project_events.sheet is not null then json_object('event_type', event_type,
                        'emit_event', emit_event, 'event', case when event_type is not null and entity_value is not null then
                            json_object('announcement_date', dates.announcement_date,
                                'period_start', dates.period_start, 'period_end', dates.period_end,
                                'project_name', {{ workbook_cell('row', ['project_name', 'project', 'business_or_process']) }},
                                'status', coalesce({{ workbook_optional_value("row->'status'") }}, to_json('imported_unverified')),
                                'evidence_text', {{ workbook_cell('row', ['management_rationale', 'source_note', 'evidence_text']) }},
                                'quality_flag', coalesce({{ workbook_optional_value("row->'quality_flag'") }}, to_json('imported_unverified')))
                        end,
                        'project', case when event_type in ('capex_plan', 'capacity_expansion', 'new_factory',
                            'capex_avoidance', 'production_start') and entity_value is not null and emit_project then json_object(
                            'project_name', {{ workbook_optional_value(workbook_cell('row', ['project_name', 'project'])) }},
                            'product', {{ workbook_cell('row', ['product', 'business_or_process']) }},
                            'technology', row->'technology',
                            'capacity_metric', {{ workbook_cell('row', ['capacity_metric', 'metric']) }},
                            'facility_id', row->'facility_id',
                            'location', {{ workbook_cell('row', ['region', 'location', 'site']) }},
                            'capex_plan', case when amounts.low is not null or amounts.high is not null
                                then json_object('low', amounts.low, 'high', amounts.high, 'currency', row->'currency', 'scale', 'million') end,
                            {% for target, aliases in [
                                ('capex_actual', ['capex_actual']), ('capacity_before', ['capacity_before', 'capacity_current']),
                                ('capacity_after', ['capacity_after', 'capacity_target']), ('capacity_change', ['capacity_change']),
                                ('subsidy', ['subsidy']), ('debt', ['debt']), ('customer_deposit', ['customer_deposit', 'prepayment'])
                            ] %}
                            '{{ target }}', {{ workbook_number(workbook_cell('row', aliases), event_whitespace) }},
                            {% endfor %}
                            'currency', row->'currency', 'capacity_unit', row->'capacity_unit',
                            'planned_start', {{ workbook_date("row->'planned_start'", event_whitespace) }},
                            'production_start', {{ workbook_date("case when event_type = 'production_start' then " ~ workbook_cell('row', ['production_start', 'target_date']) ~ " else row->'production_start' end", event_whitespace) }},
                            'demand_evidence', {{ workbook_cell('row', ['management_rationale', 'demand_evidence']) }},
                            'customer_commitment', row->'customer_commitment',
                            'orders_backlog_reference', row->'orders_backlog_reference',
                            'funding_source', row->'funding_source')
                        end) end as project_event,
                    case when sheet_name = 'facilities' then json_object(
                        'kind', 'facility', 'skip', false,
                        'record', case when entity_value is not null and inventory.facility_name is not null then json_object(
                            'facility_name', inventory.facility_name,
                            'location', row->'location', 'country', row->'country',
                            'prefecture', row->'prefecture', 'municipality', row->'municipality',
                            {% for name in ['book_value_total', 'buildings', 'machinery', 'land', 'land_area_m2', 'employees'] %}
                            '{{ name }}', {{ workbook_number(workbook_cell('row', [name]), event_whitespace) }},
                            {% endfor %}
                            'fiscal_year', try_cast(regexp_extract(row->>'fiscal_year', '20[0-9]{2}') as integer),
                            'quality_flag', inventory.quality_flag) end)
                    when sheet_name in ('demand_commitments', 'customer_commitments', 'main_customers') then json_object(
                        'kind', 'commitment',
                        'skip', regexp_matches(lower(coalesce({{ workbook_cell('row', ['status', 'note']) }}->>'$', '')),
                            'no_order_disclosure|no >=10%|not disclosed'),
                        'key_type', inventory.commitment_type,
                        'record', case when entity_value is not null and inventory.customer_name is not null then json_object(
                            'customer_name', inventory.customer_name,
                            'commitment_type', coalesce(inventory.commitment_type, to_json('customer_relationship')),
                            'amount', {{ workbook_number(workbook_cell('row', ['amount','amount_local_mm','revenue_mm']), event_whitespace) }},
                            'volume', {{ workbook_number(workbook_cell('row', ['volume','minimum_volume']), event_whitespace) }},
                            'period_start', {{ workbook_date(workbook_cell('row', ['period_start','term_start']), event_whitespace) }},
                            'period_end', {{ workbook_date(workbook_cell('row', ['period_end','term_end']), event_whitespace) }},
                            'contract_status', {{ workbook_cell('row', ['contract_status','status']) }},
                            'evidence_text', {{ workbook_cell('row', ['evidence_text','source_note']) }},
                            'quality_flag', inventory.quality_flag) end)
                    when sheet_name = 'orders_backlog' then json_object(
                        'kind', 'backlog',
                        'skip', entity_value is not null and backlog.fiscal_year is not null
                            and backlog.orders is null and backlog.balance is null
                            and (backlog.observation->>'value') is null
                            and (backlog.observation->>'null_reason') is distinct from 'not_disclosed',
                        'record', case when entity_value is not null and backlog.fiscal_year is not null then
                            json_object(
                                'fiscal_year', backlog.fiscal_year,
                                'segment', coalesce({{ workbook_optional_value("row->'segment'") }}, to_json('total')),
                                'orders_received', backlog.orders, 'order_backlog', backlog.balance, 'currency', row->'currency',
                                'quality_flag', coalesce({{ workbook_optional_value(workbook_cell('row', ['quality_flag','status'])) }}, to_json('imported_unverified'))
                            ) end,
                        'observation', backlog.observation)
                    end as inventory,
                    coalesce(nullif(row->'company_name', 'null'::json), nullif(row->'security_name', 'null'::json),
                        row->'name') as company_name,
                    case when sheet_name in ('issuer_master', 'company_master') and entity_value is not null then json_object(
                        'company_name', {{ workbook_cell('row', ['company_name','company','security_name','name']) }},
                        'ticker', coalesce({{ workbook_cell('row', ['ticker']) }},
                            case when starts_with(entity.code, 'US:') then to_json(substr(entity.code, 4)) end),
                        'security_code', coalesce({{ workbook_cell('row', ['security_code','security_ticker_or_code']) }},
                            case when starts_with(entity.code, 'JP:') then to_json(substr(entity.code, 4)) end),
                        'cik', row->'cik', 'edinet_code', row->'edinet_code', 'country', row->'country',
                        'currency', {{ workbook_cell('row', ['currency','reporting_currency']) }},
                        'role', {{ workbook_cell('row', ['primary_role','role']) }},
                        'index_membership', case when json_type(entity.memberships) = 'ARRAY' then entity.memberships else '[]'::json end
                    ) end as issuer,
                    case when sheet_name in ('index_membership', 'us_index_master') then json_object(
                        'as_of_date', {{ workbook_date("row->'as_of_date'", event_whitespace) }},
                        'index_name', coalesce(nullif(row->'index_name', 'null'::json), row->'index'),
                        'security_ticker_or_code', coalesce(nullif(row->'security_ticker_or_code', 'null'::json),
                            nullif(row->'ticker', 'null'::json), row->'security_code'),
                        'security_name', row->'security_name',
                        'source_url', coalesce(nullif(row->'source_url', 'null'::json), nullif(row->'url', 'null'::json),
                            nullif(row->'original_source_url', 'null'::json), row->'source'),
                        'verification_status', row->'verification_status'
                    ) end as membership
                from rows left join financials using (sheet, source_row)
                left join project_events using (sheet, source_row)
                cross join lateral (
                    select coalesce(nullif(rows.row->'entity_id', 'null'::json),
                            nullif(rows.row->'issuer_id', 'null'::json), nullif(rows.row->'company_id', 'null'::json))
                            as explicit_id,
                        coalesce(nullif(rows.row->'ticker', 'null'::json), nullif(rows.row->'security_ticker_or_code', 'null'::json),
                            nullif(rows.row->'security_code', 'null'::json), nullif(rows.row->'code', 'null'::json)) as ticker,
                        case
                            when upper(rows.row->>'country') in ('JP', 'JAPAN') then 'JP:'
                            when upper(rows.row->>'country') in ('US', 'USA', 'UNITED STATES') then 'US:'
                        end as prefix
                ) identity
                cross join lateral (
                    select case when json_type(identity.explicit_id) = 'BOOLEAN'
                            then case when identity.explicit_id::boolean then 'True' else 'False' end
                        when identity.explicit_id is not null then identity.explicit_id->>'$'
                        when json_type(identity.ticker) = 'BOOLEAN' then identity.prefix ||
                            case when identity.ticker::boolean then 'True' else 'False' end
                        else identity.prefix || (identity.ticker->>'$') end as code,
                        case when json_type(rows.row->'index_membership') = 'VARCHAR'
                            then try_cast(rows.row->>'index_membership' as json) end as memberships
                ) entity
                cross join lateral (
                    select {{ workbook_optional_value(workbook_cell('rows.row', ['facility_name','site','facility'])) }} as facility_name,
                        {{ workbook_optional_value(workbook_cell('rows.row', ['customer_name','customer','main_customer'])) }} as customer_name,
                        coalesce({{ workbook_optional_value("rows.row->'commitment_type'") }},
                            case when sheet_name = 'main_customers' then to_json('major_customer') end) as commitment_type,
                        coalesce({{ workbook_optional_value("rows.row->'quality_flag'") }}, to_json('imported_unverified')) as quality_flag
                ) inventory
                cross join lateral (
                    select {{ workbook_date(workbook_cell('rows.row', ['announced_date', 'announcement_date']), event_whitespace) }} as announcement_date,
                        {{ workbook_date("rows.row->'period_start'", event_whitespace) }} as period_start,
                        {{ workbook_date(workbook_cell('rows.row', ['period_end', 'target_date']), event_whitespace) }} as period_end
                ) dates
                left join lateral (
                    select {{ workbook_number(workbook_cell('rows.row', ['amount_low_local_mm','capex_plan_low','capex_plan']), event_whitespace) }} as low,
                        {{ workbook_number(workbook_cell('rows.row', ['amount_high_local_mm','capex_plan_high','capex_plan']), event_whitespace) }} as high
                    where event_type in ('capex_plan', 'capacity_expansion', 'new_factory', 'capex_avoidance', 'production_start') and emit_project
                ) amounts on true
                left join lateral (
                    select try_cast(regexp_extract(({{ workbook_cell('rows.row', ['fiscal_year','period']) }})->>'$', '20[0-9]{2}') as integer) as fiscal_year,
                        {{ workbook_number(workbook_cell('rows.row', ['orders_received','orders']), event_whitespace) }} as orders,
                        {{ workbook_number(workbook_cell('rows.row', ['order_backlog','backlog']), event_whitespace) }} as balance,
                        case when {{ workbook_optional_value("rows.row->'metric'") }} is not null then json_object(
                        {% for field in backlog_fields %}
                            '{{ field }}', {% if field in backlog_numeric_fields %}{{ workbook_number(workbook_cell('rows.row', [field]), event_whitespace) }}
                            {% else %}rows.row->'{{ field }}'{% endif %}{{ ',' if not loop.last }}
                        {% endfor %}
                        ) else '{}'::json end as observation
                    where sheet_name = 'orders_backlog'
                ) backlog on true
                left join lateral (
                    select *, regexp_full_match(cast(current_value as varchar), '-?[0-9]+')
                        and regexp_full_match(cast(target as varchar), '-?[0-9]+') as integers
                    from (select {{ workbook_date(workbook_cell('rows.row', ['as_of_date','period_end']), event_whitespace) }} as as_of,
                        {{ workbook_number(workbook_cell('rows.row', ['current_value']), event_whitespace) }} as current_value,
                        {{ workbook_number(workbook_cell('rows.row', ['target_value']), event_whitespace) }} as target,
                        {{ workbook_number(workbook_cell('rows.row', ['utilization_pct']), event_whitespace) }} as utilization,
                        {{ workbook_number(workbook_cell('rows.row', ['yield_pct']), event_whitespace) }} as yield_rate
                        where sheet_name = 'capacity_metrics') normalized
                ) capacity on true
            )
            select (select coalesce(list(classification order by sheet), []) from classified_sheets) as classifications,
                (select coalesce(list(p order by p.sheet, p.source_row), []) from projected_rows p) as rows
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

{% macro export_revenue_lineage(source, output) %}
    {% set query %}
        copy (
            with input as (
                select * from read_json('{{ source | replace("'", "''") }}', columns = {
                    events: 'JSON[]', proofs: 'JSON[]',
                    metrics: 'STRUCT(key JSON, label VARCHAR, record JSON)[]'})
            ), events as (
                select entry->'event_id' as key, entry as event
                from input, unnest(events) with ordinality e(entry, ordinal)
                qualify row_number() over (partition by entry->'event_id' order by ordinal desc) = 1
            ), proofs as (
                select entry->'event_id' as key, entry as proof
                from input, unnest(proofs) with ordinality p(entry, ordinal)
                qualify row_number() over (partition by entry->'event_id' order by ordinal desc) = 1
            ), metrics as (
                select entry.*, ordinal - 1 as idx,
                    row_number() over (partition by entry.key order by ordinal) as occurrence
                from input, unnest(metrics) with ordinality m(entry, ordinal)
            ), joined as (
                select m.*, e.event, p.proof from metrics m
                left join events e on m.key = e.key left join proofs p on m.key = p.key
            ), comparable as (
                select * from joined where key is not null and occurrence = 1 and event is not null
            ), issues as (
                select 'DUPLICATE_OR_MISSING_EVENT_ID:' || label as issue
                from joined where key is null or occurrence > 1
                union all
                select 'METRIC_WITHOUT_ACCEPTED_EVENT:' || label
                from joined where key is not null and occurrence = 1 and event is null
                union all
                select unnest(list_transform(list_filter([
                    case when (event->>'freshness') is distinct from 'PASS' then 'METRIC_EVENT_NOT_FRESH' end,
                    case when (event->>'source_adapter') is distinct from 'sec_edgar' then 'METRIC_EVENT_NOT_SEC' end,
                    case when coalesce(event->>'document_type', '') not in ('10-K', '10-Q')
                        then 'METRIC_EVENT_FORM_NOT_ALLOWED' end,
                    case when (record->>'metric') is distinct from 'revenue' or (record->>'unit') is distinct from 'USD'
                        or (record->>'taxonomy') is distinct from 'us-gaap' then 'UNSAFE_METRIC_CONTRACT' end,
                    case when (proof->>'status') is distinct from 'PASS' then 'MISSING_PASS_EVIDENCE'
                        when coalesce(proof->'company_id', 'null'::json) <> coalesce(event->'company_id', 'null'::json)
                          or coalesce(proof->'document_type', 'null'::json) <> coalesce(event->'document_type', 'null'::json)
                        then 'EVIDENCE_EVENT_MISMATCH' end
                ], lambda issue: issue is not null), lambda issue: issue || ':' || label))
                from comparable
                union all
                select 'METRIC_EVENT_MISMATCH:' || label || ':' || field
                from comparable, unnest(['company_id', 'ticker', 'accession_number', 'document_type', 'period_end']) f(field)
                where coalesce(json_extract(record, '/' || field), 'null'::json) <>
                    coalesce(json_extract(event, '/' || case when field = 'period_end' then 'report_date' else field end), 'null'::json)
            )
            select (select count(*) from metrics) as checked_metrics_total,
                (select coalesce(list(idx order by idx), []) from comparable) as source_url_indices,
                coalesce(list(issue), []) as issues
            from issues
        ) to '{{ output | replace("'", "''") }}' (format json, array true)
    {% endset %}
    {% do run_query(query) %}
{% endmacro %}
