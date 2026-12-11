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

{% macro export_google_sheets_tables(source, output, aliases, derived_metrics, event_types) %}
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
            ), financials as (
                select sheet, source_row,
                    list(struct_pack(header := header, metric := metric, raw := raw) order by first_column) as facts
                from financial_inputs group by sheet, source_row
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
                    case when sheet_name = 'capacity_metrics' then
                        not regexp_matches(lower(replace(coalesce(row->>'metric', ''), chr(304), 'i' || chr(775))),
                            'utilization|yield|allocation')
                        and not regexp_matches(lower(coalesce(row->>'unit', '')), '^%|percent')
                    end as physical_capacity,
                    case when project_events.sheet is not null then json_object('event_type', event_type,
                        'is_project', coalesce(event_type in ('capex_plan', 'capacity_expansion', 'new_factory',
                            'capex_avoidance', 'production_start'), false),
                        'emit_event', emit_event, 'emit_project', emit_project) end as project_event,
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
