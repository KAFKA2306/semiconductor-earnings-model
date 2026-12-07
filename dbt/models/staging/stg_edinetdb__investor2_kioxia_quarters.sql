{% set input = var('investor2_kioxia_quarters_input', '') %}
{% set output = var('investor2_kioxia_quarterly_export', '') %}
{% set canonical_sources = ['edinet_annual', 'edinet_quarterly', 'quarterly_disclosure'] %}
{% set export_query %}
copy (
    select json_object(
        'allowlisted_source_types', [{% for source in canonical_sources %}'{{ source }}'{{ ',' if not loop.last }}{% endfor %}]::varchar[],
        'counts', json_object('fetched_quarter_rows', count(*),
            'canonical_eligible_quarter_rows', count(*) filter (where canonical_eligible),
            'quarantined_quarter_rows', count(*) filter (where not canonical_eligible)),
        'rows', coalesce(list(json_object('company_ordinal', company_ordinal,
            'record', record, 'canonical_eligible', canonical_eligible,
            'quarantine_reason', quarantine_reason) order by company_ordinal, ordinal), [])
    ) as record from {% raw %}{{ this }}{% endraw %}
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
), classified as (
    select *, case
        when record->>'source_type' = 'kabupro' then 'third_party_backfill'
        when record->>'source_type' = 'ir_pdf' then 'ir_pdf_extraction_requires_primary_url_verification'
        when coalesce(record->>'source_type', '') not in (
            {% for source in canonical_sources %}'{{ source }}'{{ ',' if not loop.last }}{% endfor %}
        ) then 'source_type_not_first_party_allowlisted'
        when coalesce(record->>'doc_id', '') = '' and coalesce(record->>'edinet_filing_url', '') = ''
            then 'official_source_identifier_missing'
    end as quarantine_reason
    from input
)
select *, quarantine_reason is null as canonical_eligible from classified
