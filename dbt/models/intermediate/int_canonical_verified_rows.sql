{% set input_path = var('canonical_quality_input', '') %}
{% set export_path = var('canonical_verified_export', '') %}
{{ config(post_hook=[
    "copy (select dataset, list(record order by ordinal) as records from {{ this }} group by dataset order by dataset) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with rows as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {dataset: 'VARCHAR', ordinal: 'BIGINT', quality_flag: 'JSON', record: 'JSON'})
    {% else %}
    select null::varchar as dataset, null::bigint as ordinal, null::json as quality_flag, null::json as record where false
    {% endif %}
)
select dataset, ordinal, record from rows
where json_type(quality_flag) = 'VARCHAR'
  and json_extract_string(quality_flag, '$') = 'primary_source_extracted'
