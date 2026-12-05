{% set src = var('verified_revenue_duration_input', '') %}
{% set dest = var('verified_revenue_duration_export', '') %}
{{ config(post_hook=[
    "copy (select metric_ordinal, row_ordinal, duration_days from {{ this }} " ~
    "order by company_id, concept, end_raw, start_raw, accession, first_metric, first_row) to '"
    ~ (dest | replace("'", "''")) ~ "' (format json, array true)"
] if dest else []) }}

with candidates as (
    {% if src %}
    select * from read_ndjson('{{ src | replace("'", "''") }}',
        columns = {metric_ordinal: 'BIGINT', row_ordinal: 'BIGINT', company_id: 'VARCHAR',
            concept: 'VARCHAR', start_raw: 'VARCHAR', end_raw: 'VARCHAR', start_date: 'DATE',
            end_date: 'DATE', value_key: 'VARCHAR', accession: 'VARCHAR', form: 'VARCHAR'})
    {% else %}
    select null::bigint as metric_ordinal, null::bigint as row_ordinal, null::varchar as company_id,
        null::varchar as concept, null::varchar as start_raw, null::varchar as end_raw,
        null::date as start_date, null::date as end_date, null::varchar as value_key,
        null::varchar as accession, null::varchar as form where false
    {% endif %}
), durations as (
    select *, date_diff('day', start_date, end_date) as duration_days,
        first_value(metric_ordinal) over original as first_metric,
        first_value(row_ordinal) over original as first_row
    from candidates
    where end_date > start_date and form in ('10-Q', '10-K') and nullif(accession, '') is not null
    window original as (
        partition by company_id, concept, start_raw, end_raw, value_key, accession, form
        order by metric_ordinal, row_ordinal
    )
    qualify row_number() over (
        partition by company_id, concept, start_raw, end_raw, value_key, accession, form
        order by metric_ordinal desc, row_ordinal desc
    ) = 1
)
select metric_ordinal, row_ordinal, duration_days, coalesce(company_id, 'None') as company_id,
    coalesce(concept, 'None') as concept, start_raw, end_raw, accession, first_metric, first_row
from durations
