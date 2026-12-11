{% set export_path = var('workbench_projection_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }} order by kind, cast(record->>'order' as bigint), id) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

{% set money_display -%}
    case when u.scale is not null and try_cast(<amount> as decimal(38, 12)) is not null then
        json_object(
            'display_value', trunc(cast(<amount> as decimal(38, 12)))::hugeint // u.scale,
            'display_unit', u.label)
    else '{}'::json end
{%- endset %}

{% set canonical_dir = (var('repo_root') | replace("'", "''")) ~ '/data/canonical/' %}

-- Use the canonical rows in their publication order, before any API is written.
with canonical_rows as (
    select parse_filename(filename, true) as dataset, line::json as record,
        row_number() over (partition by filename order by line_number) - 1 as source_order
    from read_text([
        '{{ canonical_dir }}capex_projects.jsonl', '{{ canonical_dir }}events.jsonl',
        '{{ canonical_dir }}facilities.jsonl', '{{ canonical_dir }}customer_commitments.jsonl'
    ]), lateral unnest(string_split(content, chr(10))) with ordinality as raw(line, line_number)
    where trim(line) <> ''
), projects as (
    select record, source_order from canonical_rows where dataset = 'capex_projects'
), coverage as (
    select record->>'entity_id' as id,
        count(*) as project_count,
        count(*) filter (where record->>'capacity_before' is not null
            or record->>'capacity_after' is not null) as capacity_projects,
        count(*) filter (where record->>'quality_flag' = 'primary_source_extracted') as primary_evidence
    from projects group by id
), events as (
    select record, source_order from canonical_rows where dataset = 'events'
), facilities as (
    select record, source_order from canonical_rows where dataset = 'facilities'
), event_text as (
    select record->>'event_id' as id, source_order,
        row_number() over (order by
            coalesce(nullif(record->>'period_end', ''), record->>'announcement_date', '') desc,
            coalesce(record->'provenance'->0->>'imported_at', '') desc,
            source_order
        ) as activity_order,
        lower(concat_ws(' ', record->>'event_type', record->>'status',
            record->>'project_name', record->>'evidence_text')) as description
    from events
), classified as (
    select id, activity_order, source_order, case
        when regexp_matches(description, 'guidance|forecast|outlook') then 'new_guidance'
        when regexp_matches(description, 'commitment|agreement|lta|customer') then 'customer_commitment'
        when regexp_matches(description, 'capacity|wafer|production capacity') then 'capacity_change'
        when regexp_matches(description, 'facility|fab|plant|site') then 'facility_change'
        when regexp_matches(description, 'stale|refresh|supersed') then 'source_refresh'
        when regexp_matches(description, 'conflict|reject') then 'quality_change'
        when regexp_matches(description, 'project|construction|build|ramp|production') then 'project_update'
        else 'disclosure_update' end as change_type
    from event_text
), issuer_source as (
    select coalesce(nullif(e.value->>'entity_id', ''), e.value->>'id') as entity_id,
        e.value as issuer, e.key::bigint as source_order
    from read_text('{{ var("repo_root") | replace("'", "''") }}/data/registry/entities.json'),
        lateral json_each(content::json, '$.entities') e
), issuers as (
    select entity_id, issuer from issuer_source
    qualify row_number() over (partition by entity_id order by source_order desc) = 1
), issuer_references as (
    select 'project_identity' as kind, record->>'project_id' as id,
        record->>'entity_id' as entity_id, null::varchar as facility_country, record as source_row
    from projects
    union all
    select 'evidence_identity', record->>'event_id', record->>'entity_id', null::varchar, record from events
    union all
    select 'facility_identity', record->>'facility_id', record->>'entity_id', nullif(record->>'country', ''), record
    from facilities
), financial_snapshot as (
    -- The registry keeps the file list nonempty when the optional v3 export is absent.
    select content::json as document
    from read_text([
        '{{ var("repo_root") | replace("'", "''") }}/data/registry/entities.json',
        '{{ var("repo_root") | replace("'", "''") }}/site/public/api/v3/financial-database/index.json'
    ])
    where ends_with(filename, '/v3/financial-database/index.json')
), financial_issuers as (
    select e.value->>'id' as entity_id, e.value as issuer
    from financial_snapshot, lateral json_each(document, '$.entities') e
    qualify row_number() over (partition by entity_id order by e.key::bigint desc) = 1
), money_units as (
    select * from (values ('USD', 1000000, '百万米ドル'), ('JPY', 100000000, '億円')) u(unit, scale, label)
), financial_history as (
    select h.value->>'entity_id' as entity_id, h.value->>'concept_id' as concept_id,
        coalesce((
            select to_json(list(json_merge_patch(p.value,
                {{ money_display | replace("<amount>", "p.value->>'value'") }}) order by p.key::bigint))
            from json_each(h.value, '$.history') p
            left join money_units u on u.unit = p.value->>'unit'
        ), h.value->'history') as history
    from financial_snapshot, lateral json_each(document, '$.views.workbench_history') h
    qualify row_number() over (partition by entity_id, concept_id order by h.key::bigint desc) = 1
), identity_rows as (
    select r.kind, r.id, json_object(
        'company', coalesce(nullif(issuer->>'company_name', ''), nullif(issuer->>'name', ''), r.entity_id),
        'ticker', coalesce(nullif(issuer->>'security_code', ''), nullif(issuer->>'ticker', ''), r.entity_id),
        'role', coalesce(issuer->>'role', ''),
        'country', coalesce(r.facility_country, nullif(issuer->>'country', ''), ''),
        'quality_label', case r.source_row->>'quality_flag'
            when 'primary_source_extracted' then 'Primary' when 'imported_unverified' then 'Imported'
            else coalesce(nullif(r.source_row->>'quality_flag', ''), 'Unknown') end,
        'target_date', case r.kind
            when 'project_identity' then coalesce(nullif(r.source_row->>'period_end', ''),
                nullif(r.source_row->>'planned_start', ''), r.source_row->>'production_start')
            when 'evidence_identity' then coalesce(nullif(r.source_row->>'period_end', ''), r.source_row->>'announcement_date')
            when 'facility_identity' then coalesce(nullif(r.source_row->>'fiscal_year', '0'), '')
        end,
        -- Keep the full amount object (value, unit, and qualifiers) from the selected source field.
        'capex', coalesce(
            nullif(r.source_row->'capex_plan', 'null'::json),
            nullif(r.source_row->'capex_actual', 'null'::json))
    ) as record
    from issuer_references r left join issuers i using (entity_id)
    union all
    select 'financial_identity' as kind, o.value->>'id' as id, json_merge_patch(json_object(
        'company', coalesce(nullif(i.issuer->>'name', ''), nullif(i.issuer->>'company_name', ''), o.value->>'entity_id'),
        'ticker', coalesce(nullif(i.issuer->>'ticker', ''), nullif(i.issuer->>'stock_code', ''), o.value->>'entity_id'),
        'role', coalesce(i.issuer->>'role', ''),
        'country', coalesce(i.issuer->>'country', ''),
        'history', coalesce(nullif(h.history, 'null'::json), '[]'::json),
        'value', amounts.raw_value,
        'target_date', coalesce(nullif(o.value->>'period_end', ''), o.value->>'as_of'),
        'quality', case when o.value->>'source_tier' in ('primary_regulatory', 'primary_company')
            then 'primary_source_extracted' else o.value->>'source_tier' end,
        'quality_label', coalesce(nullif(o.value->>'source_tier', ''), 'Unknown')
    ), {{ money_display | replace("<amount>", "amounts.raw_value") }})
    from (
        select o.value
        from financial_snapshot, lateral json_each(document, '$.views.latest_actuals') o
    ) o
    left join financial_issuers i on i.entity_id = o.value->>'entity_id'
    left join financial_history h on h.entity_id = o.value->>'entity_id' and h.concept_id = o.value->>'concept_id'
    left join money_units u on u.unit = o.value->>'unit'
    cross join lateral (
        select coalesce(nullif(o.value->'value', 'null'::json),
            nullif(o.value->'value_low', 'null'::json), nullif(o.value->'value_high', 'null'::json)) as raw_value
    ) amounts
), financial_workbench as (
    select o.value->>'id' as id,
        json_object('order', o.key::bigint, 'row', fields.row, 'raw', o.value) as record
    from financial_snapshot, lateral json_each(document, '$.views.latest_actuals') o
    join identity_rows i on i.kind = 'financial_identity' and i.id = o.value->>'id'
    cross join lateral (
        select to_json(map_from_entries(list(struct_pack(key := field_name, value := field_value) order by position))) as row
        from (values
            (1, 'id', o.value->'id'),
            (2, 'type', '"financial"'::json),
            (3, 'entity_id', o.value->'entity_id'),
            (4, 'company', i.record->'company'),
            (5, 'ticker', i.record->'ticker'),
            (6, 'role', i.record->'role'),
            (7, 'country', i.record->'country'),
            (8, 'history', i.record->'history'),
            (9, 'name', i.record->'company'),
            (10, 'concept_id', o.value->'concept_id'),
            (11, 'value', i.record->'value'),
            (12, 'unit', o.value->'unit'),
            (13, 'value_type', o.value->'value_type'),
            (14, 'status', o.value->'value_type'),
            (15, 'target_date', i.record->'target_date'),
            (16, 'period_end', o.value->'period_end'),
            (17, 'source_system', o.value->'source_tier'),
            (18, 'source_url', o.value->'source_url'),
            (19, 'source_doc_id', o.value->'id'),
            (20, 'quality', i.record->'quality'),
            (21, 'quality_label', i.record->'quality_label'),
            (22, 'evidence', to_json(coalesce(o.value->>'reported_text', ''))),
            (23, 'display_value', i.record->'display_value'),
            (24, 'display_unit', i.record->'display_unit')
        ) as values_(position, field_name, field_value)
        where field_value is not null
    ) fields
), linked_records as (
    select 'projects' as kind, record->>'entity_id' as entity_id, record->>'project_id' as id, source_order, record as source_row, 'project_identity' as identity_kind
    from projects
    union all
    select 'evidence', record->>'entity_id', record->>'event_id', source_order, record, 'evidence_identity' from events
    union all
    select 'facilities', record->>'entity_id', record->>'facility_id', source_order, record, 'facility_identity'
    from facilities
    union all
    select 'financials', o.value->>'entity_id', o.value->>'id', o.key::bigint, o.value, 'financial_identity'
    from financial_snapshot, lateral json_each(document, '$.views.latest_actuals') o
    union all
    select 'commitments', record->>'entity_id', record->>'commitment_id', source_order, record, null
    from canonical_rows where dataset = 'customer_commitments'

), disclosure_workbench as (
    select kind.row_type || '_row' as kind, l.id,
        json_object('order', l.source_order, 'row', fields.row, 'raw', l.source_row) as record
    from linked_records l
    join (values ('projects', 'project'), ('evidence', 'evidence'))
        kind(record_kind, row_type) on l.kind = kind.record_kind
    join identity_rows i on i.kind = l.identity_kind and i.id = l.id
    left join money_units u on i.record->'capex'->>'scale' = 'million'
        and u.unit = coalesce(nullif(i.record->'capex'->>'currency', ''), l.source_row->>'currency')
    cross join lateral (
        select i.record->'capex'->>'low' as raw_low, i.record->'capex'->>'high' as raw_high
    ) capex
    cross join lateral (
        select try_cast(raw_low as decimal(38, 12)) as low_amount,
            try_cast(raw_high as decimal(38, 12)) as high_amount
    ) amounts
    cross join lateral (
        select to_json(map_from_entries(list(struct_pack(key := field_name, value := field_value) order by position))) as row
        from (values
            (1, 'id', to_json(l.id)),
            (2, 'type', to_json(kind.row_type)),
            (3, 'entity_id', l.source_row->'entity_id'),
            (4, 'company', i.record->'company'),
            (5, 'ticker', i.record->'ticker'),
            (6, 'role', i.record->'role'),
            (7, 'country', i.record->'country'),
            (8, 'project_name', l.source_row->'project_name'),
            (9, 'product', case when kind.row_type = 'project' then l.source_row->'product' end),
            (10, 'technology', case when kind.row_type = 'project' then l.source_row->'technology' end),
            (11, 'location', case when kind.row_type = 'project' then l.source_row->'location' end),
            (12, 'status', l.source_row->'status'),
            (13, 'event_type', l.source_row->'event_type'),
            (14, 'capex', case when kind.row_type = 'project' then i.record->'capex' end),
            (15, 'currency', case when kind.row_type = 'project' then l.source_row->'currency' end),
            (16, 'capacity_before', case when kind.row_type = 'project' then l.source_row->'capacity_before' end),
            (17, 'capacity_after', case when kind.row_type = 'project' then l.source_row->'capacity_after' end),
            (18, 'capacity_metric', case when kind.row_type = 'project' then l.source_row->'capacity_metric' end),
            (19, 'capacity_unit', case when kind.row_type = 'project' then l.source_row->'capacity_unit' end),
            (20, 'target_date', i.record->'target_date'),
            (21, 'period_end', case when kind.row_type = 'project' then l.source_row->'period_end' end),
            (22, 'production_start', case when kind.row_type = 'project' then l.source_row->'production_start' end),
            (23, 'demand_evidence', case when kind.row_type = 'project' then l.source_row->'demand_evidence' end),
            (24, 'customer_commitment', case when kind.row_type = 'project' then l.source_row->'customer_commitment' end),
            (25, 'evidence', case when kind.row_type = 'evidence' then l.source_row->'evidence_text' end),
            (26, 'quality', l.source_row->'quality_flag'),
            (27, 'quality_label', i.record->'quality_label'),
            (28, 'source_system', l.source_row->'source_system'),
            (29, 'source_url', l.source_row->'source_url'),
            (30, 'source_doc_id', l.source_row->'source_doc_id'),
            (31, 'import_source', l.source_row->'provenance'->0->'import_source'),
            (32, 'import_record_id', l.source_row->'provenance'->0->'import_record_id'),
            (33, 'imported_at', l.source_row->'provenance'->0->'imported_at'),
            (34, 'capex_display', case when kind.row_type = 'project' and u.scale is not null
                and (low_amount is not null or high_amount is not null)
                and (raw_low is null or low_amount is not null)
                and (raw_high is null or high_amount is not null) then json_object(
                    'low', trunc(low_amount)::hugeint // (u.scale // 1000000),
                    'high', trunc(high_amount)::hugeint // (u.scale // 1000000),
                    'unit', u.label
                ) end)
        ) as values_(position, field_name, field_value)
        where field_value is not null
    ) fields
), facility_workbench as (
    select l.id, json_object('order', l.source_order, 'row', fields.row, 'raw', l.source_row) as record
    from linked_records l
    join identity_rows i on i.kind = l.identity_kind and i.id = l.id
    cross join lateral (
        select to_json(map_from_entries(list(struct_pack(key := field_name, value := field_value) order by position))) as row
        from (values
            (1, 'id', l.source_row->'facility_id'),
            (2, 'type', '"facility"'::json),
            (3, 'entity_id', l.source_row->'entity_id'),
            (4, 'company', i.record->'company'),
            (5, 'ticker', i.record->'ticker'),
            (6, 'role', i.record->'role'),
            (7, 'country', i.record->'country'),
            (8, 'project_name', l.source_row->'facility_name'),
            (9, 'location', l.source_row->'location'),
            (10, 'status', '"Facility"'::json),
            (11, 'target_date', i.record->'target_date'),
            (12, 'land_area_m2', l.source_row->'land_area_m2'),
            (13, 'quality', l.source_row->'quality_flag'),
            (14, 'quality_label', i.record->'quality_label'),
            (15, 'source_system', l.source_row->'source_system'),
            (16, 'source_url', l.source_row->'source_url'),
            (17, 'source_doc_id', l.source_row->'source_doc_id'),
            (18, 'import_source', l.source_row->'provenance'->0->'import_source'),
            (19, 'imported_at', l.source_row->'provenance'->0->'imported_at')
        ) as values_(position, field_name, field_value)
        where field_value is not null
    ) fields
    where l.kind = 'facilities'
), linked_fields as (
    select * from (values
        ('projects', ['project_name', 'status', 'target_date'], ['project_name', 'status', null]),
        ('evidence', ['project_name', 'event_type', 'status', 'target_date'], ['project_name', 'event_type', 'status', null]),
        ('facilities', ['facility_name', 'location', 'target_date'], ['facility_name', 'location', null]),
        ('financials', ['concept_id', 'value', 'unit', 'target_date'], ['concept_id', null, 'unit', null]),
        ('commitments', ['customer_name', 'commitment_type', 'status', 'period_end'], ['customer_name', 'commitment_type', 'contract_status', 'period_end'])
    ) t(kind, output_keys, input_keys)
), linked_compact as (
    select l.entity_id, l.kind, l.source_order,
        attributes.record
    from linked_records l
    join linked_fields f using (kind)
    left join identity_rows i on i.kind = l.identity_kind and i.id = l.id
    cross join lateral (
        select coalesce(to_json(map_from_entries(list(
            struct_pack(key := key, value := value) order by sequence))), '{}'::json) as record
        from (
            select 0 as sequence, 'id' as key, to_json(l.id) as value
            union all
            select slot as sequence, f.output_keys[slot] as key,
                case when f.input_keys[slot] is null then i.record -> f.output_keys[slot]
                     else l.source_row -> f.input_keys[slot] end as value
            from range(1, len(f.output_keys) + 1) as slots(slot)
        ) fields
        -- A missing key was omitted by JSON.stringify; a source JSON null is kept.
        where value is not null
    ) attributes
    qualify row_number() over (partition by l.entity_id, l.kind order by l.source_order)
        <= case when l.kind = 'financials' then 24 else 12 end
), linked_sets as (
    select entity_id, kind, to_json(list(record order by source_order)) as records
    from linked_compact group by entity_id, kind
), linked_companies as (
    select i.entity_id, json_object(
        'projects', coalesce(any_value(l.records) filter (where l.kind = 'projects'), '[]'::json),
        'evidence', coalesce(any_value(l.records) filter (where l.kind = 'evidence'), '[]'::json),
        'facilities', coalesce(any_value(l.records) filter (where l.kind = 'facilities'), '[]'::json),
        'financials', coalesce(any_value(l.records) filter (where l.kind = 'financials'), '[]'::json),
        'commitments', coalesce(any_value(l.records) filter (where l.kind = 'commitments'), '[]'::json)
    ) as record
    from issuers i left join linked_sets l using (entity_id)
    group by i.entity_id
), company_records as (
    select i.entity_id as id, json_object(
        'entity_id', i.entity_id,
        'company', coalesce(nullif(issuer->>'company_name', ''), nullif(issuer->>'name', ''), i.entity_id),
        'name', coalesce(nullif(issuer->>'company_name', ''), nullif(issuer->>'name', ''), i.entity_id),
        'ticker', coalesce(nullif(issuer->>'security_code', ''), nullif(issuer->>'ticker', ''), i.entity_id),
        'role', coalesce(issuer->>'role', ''), 'country', coalesce(issuer->>'country', ''),
        'status', case when c.project_count > 0 then 'Tracked' else 'No canonical projects' end,
        'project_count', coalesce(c.project_count, 0),
        'capacity_projects', coalesce(c.capacity_projects, 0),
        'primary_evidence', coalesce(c.primary_evidence, 0),
        'quality', case when c.primary_evidence > 0 then 'primary_source_extracted'
            when nullif(issuer->'provenance'->0->>'import_source', '') is not null then 'imported_unverified'
            else '' end,
        'quality_label', case when c.primary_evidence > 0 then 'Primary'
            when nullif(issuer->'provenance'->0->>'import_source', '') is not null then 'Imported'
            else 'Unknown' end,
        'source_system', coalesce(issuer->'provenance'->0->>'import_source', ''),
        'source_url', coalesce(nullif(issuer->'provenance'->0->>'original_source_url', ''),
            nullif(issuer->'index_membership'->0->>'source_url', '')),
        'source_doc_id', nullif(issuer->'provenance'->0->>'doc_id', '')
    ) as record
    from issuers i left join coverage c on c.id = i.entity_id
), company_workbench as (
    select c.id, json_object('order', src.source_order, 'row', to_json(map_concat(
        map(['id', 'type'], [to_json(c.id), '"company"'::json]),
        c.record::map(varchar, json),
        provenance.fields
    )), 'raw', src.issuer) as record
    from issuer_source src join company_records c on c.id = src.entity_id
    cross join lateral (
        select coalesce(map_from_entries(list(struct_pack(key := name, value := value) order by position)),
                        map()) as fields
        from (values
            (1, 'import_source', src.issuer->'provenance'->0->'import_source'),
            (2, 'import_record_id', src.issuer->'provenance'->0->'import_record_id'),
            (3, 'imported_at', src.issuer->'provenance'->0->'imported_at')
        ) v(position, name, value)
        where value is not null
    ) provenance
), quality_workbench as (
    select id, json_object(
        'order', row_number() over (order by
            icu_sort_key(coalesce(record->'row'->>'quality', ''), 'en_us'),
            case kind when 'project_row' then 0 when 'evidence_row' then 1 else 2 end,
            (record->>'order')::bigint),
        'source_kind', kind,
        'source_order', (record->>'order')::bigint,
        'row_ref', kind || ':' || id
    ) as record
    from (
        select kind, id, record from disclosure_workbench
        union all
        select 'facility_row', id, record from facility_workbench
    )
), earnings_index as (
    select c.value->>'id' as id, json_object(
        'source_order', c.key::bigint,
        'latest_quarter_order', case when json_array_length(c.value->'quarters') > 0 then 0 end,
        'order', row_number() over (order by
            coalesce(c.value->'quarters'->0->>'period_end', '') desc,
            icu_sort_key(c.value->>'name', 'en_us'), c.key::bigint)
    ) as record
    from read_text('{{ var("repo_root") | replace("'", "''") }}/site/public/api/v1/semiconductor-profit/index.json'),
        lateral json_each(content::json, '$.companies') c
), china_ai as (
    select content::json as document
    from read_text('{{ var("repo_root") | replace("'", "''") }}/site/public/api/v3/china-ai/index.json')
), china_ai_observations as (
    select o.key::bigint as source_order, o.value->>'category' as category,
        json_merge_patch(o.value, json_object(
            'source_date', coalesce(s.value->>'date', 'missing'),
            'source_title', coalesce(s.value->>'title', o.value->>'source'),
            'source_url', s.value->'url'
        )) as record
    from china_ai, lateral json_each(document->'observations') o
    left join lateral (
        select src.value
        from json_each(document->'sources') src
        where src.key = o.value->>'source'
        order by src.id desc
        limit 1
    ) s on true
), china_ai_categories as (
    select category as id, json_object('order', min(source_order),
        'rows', list(record order by source_order)) as record
    from china_ai_observations group by category
), china_ai_summary as (
    select json_object(
        'observations', (select count(*) from china_ai_observations),
        'categories', (select count(*) from china_ai_categories),
        'sources', (select count(distinct key) from json_each(document->'sources')),
        'as_of', document->'as_of',
        'schema_version', document->'schema_version'
    ) as record
    from china_ai
)
select 'company' as kind, id, record from company_records
union all
select 'company_row', id, record from company_workbench
union all
select 'activity', id, json_object('change_type', change_type, 'order', activity_order, 'source_order', source_order,
    'row_ref', 'evidence_row:' || id)
from classified
union all
select 'capacity_project', d.id, json_object('order', (d.record->>'order')::bigint, 'row_ref', 'project_row:' || d.id)
from disclosure_workbench d
where d.kind = 'project_row'
  and exists (
    select 1 from projects p
    where (p.record->>'project_id') is not distinct from d.id
      and (p.record->>'capacity_before' is not null
        or p.record->>'capacity_after' is not null
        or coalesce(p.record->>'capacity_metric', '') <> '')
  )
union all
select kind, id, record from disclosure_workbench
union all
select 'facility_row', id, record from facility_workbench
union all
select 'quality_row', id, record from quality_workbench
union all
select 'financial_row', id, record from financial_workbench
union all
select 'linked_entities', 'all', coalesce(json_group_object(coalesce(entity_id, 'null'), record), '{}'::json)
from (select entity_id, record from linked_companies order by entity_id nulls last)
union all
select kind, id, record from {{ ref('mart_equipment_orders') }}
union all
select 'china_ai_category', id, record from china_ai_categories
union all
select 'china_ai_summary', 'china-ai', record from china_ai_summary

union all
select 'earnings_index', id, record from earnings_index
{% if export_path %}
union all
select 'workbench_summary', 'all',
    json_group_object(dataset, coalesce(json_array_length(document, '$.' || dataset), 0))
from (
    select case
        when parse_filename(filename) = 'entities.json' then 'entities'
        else case parse_path(filename, 'both_slash')[-2]
            when 'customer-commitments' then 'commitments'
            when 'orders-backlog' then 'backlog'
            else parse_path(filename, 'both_slash')[-2]
        end end as dataset, content::json as document
    from read_text([
        '{{ var("repo_root") | replace("'", "''") }}/data/registry/entities.json',
        {% for dataset in ['projects', 'events', 'facilities', 'customer-commitments', 'orders-backlog', 'facts'] %}
        '{{ var("repo_root") | replace("'", "''") }}/site/public/api/v2/{{ dataset }}/index.json'{% if not loop.last %},{% endif %}
        {% endfor %}
    ])
)
{% endif %}
