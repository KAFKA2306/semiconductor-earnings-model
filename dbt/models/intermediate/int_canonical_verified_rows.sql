{% set input_path = var('canonical_quality_input', '') %}
{% set export_path = var('canonical_verified_export', '') %}
{{ config(post_hook=[
    "copy (select dataset, ordinal from {{ this }} order by dataset, ordinal) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with rows as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {dataset: 'VARCHAR', ordinal: 'BIGINT', quality_flag: 'JSON'})
    {% else %}
    select null::varchar as dataset, null::bigint as ordinal, null::json as quality_flag where false
    {% endif %}
)
select dataset, ordinal from rows
where json_type(quality_flag) = 'VARCHAR'
  and json_extract_string(quality_flag, '$') = 'primary_source_extracted'
