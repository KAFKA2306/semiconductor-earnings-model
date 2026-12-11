{% set tabs = {
    "Company_Master": ["entities", ["entity_id", "company_name", "aliases", "ticker", "ticker_aliases", "security_code", "security_codes", "cik", "edinet_code", "country", "currency", "role", "role_aliases", "index_membership"]],
    "Annual_Financials": ["facts", ["fact_id", "entity_id", "metric", "value", "unit", "period_start", "period_end", "fiscal_year", "period_type", "source_system", "source_doc_id", "source_url", "native_concept", "quality_flag", "null_reason"]],
    "CapEx_Projects": ["capex_projects", ["project_id", "event_id", "event_type", "entity_id", "project_name", "product", "technology", "facility_id", "location", "announcement_date", "period_start", "period_end", "capex_plan_low", "capex_plan_high", "capex_actual", "currency", "capacity_metric", "capacity_before", "capacity_after", "capacity_change", "capacity_unit", "planned_start", "production_start", "demand_evidence", "customer_commitment", "funding_source", "status", "source_system", "source_doc_id", "source_url", "quality_flag"]],
    "Facilities": ["facilities", ["facility_id", "entity_id", "facility_name", "location", "country", "prefecture", "municipality", "book_value_total", "buildings", "machinery", "land", "land_area_m2", "employees", "fiscal_year", "source_doc_id", "source_url", "quality_flag"]],
    "Orders_Backlog": ["orders_backlog", ["record_id", "entity_id", "fiscal_year", "segment", "orders_received", "order_backlog", "currency", "source_doc_id", "source_url", "quality_flag", "source_system", "company", "side", "metric", "end_market", "frequency", "period_start", "period_end", "published_at", "unit", "basis", "definition", "source_locator", "value", "new_orders_gross", "backlog_consumed", "cancellations", "fx_scope_adjustment", "nand_new_equipment_sales_share_pct", "nand_equipment_revenue_share_pct", "null_reason", "order_activity"]],
    "Customer_Commitments": ["customer_commitments", ["commitment_id", "entity_id", "customer_name", "commitment_type", "amount", "volume", "period_start", "period_end", "contract_status", "evidence_text", "source_doc_id", "source_url", "quality_flag"]],
    "Project_Lifecycle": ["events", ["event_id", "entity_id", "event_type", "announcement_date", "period_start", "period_end", "project_name", "status", "evidence_text", "source_doc_id", "source_url", "quality_flag"]],
    "Project_Economics": ["economics", ["project_id", "entity_id", "currency", "required_annual_revenue_low", "required_annual_revenue_high", "model_status"]],
    "Decision_Evidence": ["decision", ["entity_id", "project_id", "demand_evidence_present", "customer_commitment_count", "orders_backlog_rows", "funding_source_present", "execution_start_present", "status"]],
    "Sources": ["sources", ["source_doc_id", "source_url", "source_system", "quality_flag"]],
    "Coverage": ["coverage", ["dataset", "row_count"]]
} %}
{% set text_cells = ['aliases', 'ticker_aliases', 'security_codes', 'role_aliases', 'index_membership'] %}
{% set input = var('google_sheets_input', '') %}
{% set destination = var('google_sheets_export', '') %}
{{ config(post_hook=[
    "copy (select tab, list(cells order by row_order) as rows, "
    ~ "coalesce(first(json_text_positions order by row_order) filter (where row_order > 0), []::int[]) as json_text_positions "
    ~ "from {{ this }} group by tab, tab_order order by tab_order) to '"
    ~ (destination | replace("'", "''")) ~ "' (format json, array true)"
] if destination else []) }}

with input as (
    {% if input %}
    select datasets.key as dataset, records.key::bigint as ordinal, records.value as record
    from read_text('{{ input | replace("'", "''") }}') source,
        lateral json_each(source.content::json) datasets,
        lateral json_each(case when json_type(datasets.value) = 'ARRAY' then datasets.value
            else error('Sheets input dataset must be an array: ' || datasets.key) end) records
    {% else %}
    select null::varchar as dataset, null::bigint as ordinal, null::json as record where false
    {% endif %}
    union all
    select 'economics', row_number() over (order by project_id) - 1, to_json(project_economics)
    from {{ ref('mart_capex_project_analysis') }}
    union all
    select 'decision', row_number() over (order by project_id) - 1, to_json(decision_evidence)
    from {{ ref('mart_capex_project_analysis') }}
), index_sources as (
    select 0 as priority, i.ordinal, membership.key::bigint as member_order,
        'index:' || concat_ws('|',
            coalesce(membership.value->>'index_name', ''),
            coalesce(membership.value->>'as_of_date', ''),
            coalesce(membership.value->>'security_ticker_or_code', '')
        ) as source_doc_id,
        membership.value->>'source_url' as source_url,
        '"official_index_or_imported_index_source"'::json as source_system,
        membership.value->'verification_status' as quality_flag
    from input i, lateral json_each(
        case when i.dataset = 'entities' then i.record->'index_membership' end
    ) membership
    where nullif(membership.value->>'source_url', '') is not null
), ledger_sources as (
    select list_position(['facts', 'capex_projects', 'facilities', 'orders_backlog',
                          'customer_commitments', 'events'], dataset) as priority,
        ordinal, 0 as member_order,
        nullif(record->>'source_doc_id', '') as source_doc_id,
        nullif(record->>'source_url', '') as source_url,
        record->'source_system' as source_system,
        record->'quality_flag' as quality_flag
    from input where dataset in ('facts', 'capex_projects', 'facilities', 'orders_backlog',
                                'customer_commitments', 'events')
), ranked_sources as (
    select * from (select * from index_sources union all select * from ledger_sources)
    qualify row_number() over (
        partition by source_doc_id, source_url order by priority, ordinal, member_order
    ) = 1
), coverage_order as (
    select * from unnest(['entities', 'facts', 'events', 'capex_projects', 'facilities',
        'orders_backlog', 'customer_commitments']) with ordinality as c(dataset, ordinal)
), rows as (
    select * from input
    union all
    select 'sources', row_number() over (order by priority, ordinal, member_order),
        json_object('source_doc_id', source_doc_id, 'source_url', source_url,
                    'source_system', source_system, 'quality_flag', quality_flag)
    from ranked_sources
    union all
    select 'coverage', c.ordinal,
        json_object('dataset', c.dataset, 'row_count', count(i.dataset))
    from coverage_order c left join input i on i.dataset = c.dataset
    group by c.dataset, c.ordinal
)
{% for tab, (dataset, columns) in tabs.items() %}
select '{{ tab }}' as tab, {{ loop.index }} as tab_order, 0 as row_order,
    '{{ columns | tojson }}'::json as cells, []::int[] as json_text_positions
union all
select '{{ tab }}', {{ loop.index }}, ordinal + 1,
    json_array(
    {% for column in columns %}
        {% if tab == 'Company_Master' and column in text_cells %}
            coalesce(record->'{{ column }}', '[]'::json)
        {% elif tab == 'CapEx_Projects' and column in ['capex_plan_low', 'capex_plan_high'] %}
            json_extract(record, '$.capex_plan.{{ column | replace("capex_plan_", "") }}')
        {% elif tab == 'CapEx_Projects' and column == 'event_id' %}
            case when coalesce(record->>'event_id', '') = ''
                      or (json_type(record->'event_id') = 'ARRAY' and json_array_length(record->'event_id') = 0)
                      or (json_type(record->'event_id') = 'OBJECT' and len(json_keys(record->'event_id')) = 0)
                      or (json_type(record->'event_id') = 'BOOLEAN' and record->>'event_id' = 'false')
                      or (json_type(record->'event_id') in ('BIGINT', 'UBIGINT', 'DOUBLE')
                          and try_cast(record->>'event_id' as double) = 0)
                 then record->'project_id' else record->'event_id' end
        {% else %}
            record->'{{ column }}'
        {% endif %}{{ ',' if not loop.last }}
    {% endfor %}
    ),
    {% if tab == 'Company_Master' %}
        [{% for column in columns if column in text_cells %}
            {{ columns.index(column) }}{{ ',' if not loop.last }}
        {% endfor %}]::int[]
    {% else %}
        []::int[]
    {% endif %}
from rows where dataset = '{{ dataset }}'
{{ 'union all' if not loop.last }}
{% endfor %}
