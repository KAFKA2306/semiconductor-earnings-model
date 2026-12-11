{% set input_path = var('company_ir_seed_input', '') %}
{% set export_path = var('company_ir_seed_export', '') %}
{% set source_path = var('company_ir_seed_source_path', '') %}
{{ config(post_hook=[
    "copy (select kind, record from {{ this }} order by kind, ordinal) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with seed as (
    {% if input_path %}
    select content::json as document
    from read_text('{{ input_path | replace("'", "''") }}')
    {% else %}
    select null::json as document where false
    {% endif %}
), sources as (
    select s.value->>'source_ref' as source_ref, s.value as record
    from seed, lateral json_each(document, '$.sources') s
    qualify row_number() over (partition by source_ref order by s.key::bigint desc) = 1
), records as (
    select k.kind, r.key::bigint + 1 as ordinal, r.value as record,
        r.value->>'source_ref' as source_ref, document->>'extracted_at' as imported_at
    from seed
    cross join (values ('event', 'events'), ('project', 'projects'),
        ('facility', 'facilities'), ('commitment', 'commitments')) k(kind, json_key)
    cross join lateral json_each(document, '$.' || k.json_key) r
), linked as (
    select r.*, s.record->'source_sha256' as source_hash,
        s.record->>'extracted_at' as source_extracted_at,
        coalesce(s.record->>'source_url', error('Missing company IR source URL for ' ||
            coalesce(r.source_ref, '(missing source_ref)'))) as source_url
    from records r left join sources s using (source_ref)
), identified as (
    select *, 'urlsha256:' || sha256(source_url) as doc_id
    from linked
)
select kind, ordinal, json_merge_patch(record, json_object(
    'source_ref', null,
    'source_system', 'company_ir',
    'source_doc_id', doc_id,
    'source_url', source_url,
    'quality_flag', 'primary_source_extracted',
    'provenance', json_array(json_object(
        'import_source', 'company_ir_seed',
        'spreadsheet_id', null,
        'sheet_name', '{{ source_path | replace("'", "''") }}',
        'source_row', ordinal,
        'imported_at', coalesce(source_extracted_at, imported_at),
        'original_source_url', source_url,
        'doc_id', doc_id,
        'raw_snapshot_sha256', source_hash,
        'source_ref', source_ref
    ))
)) as record
from identified
