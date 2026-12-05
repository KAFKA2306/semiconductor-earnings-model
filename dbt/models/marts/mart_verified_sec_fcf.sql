{% set input_path = var('verified_fcf_input', '') %}
{% set export_path = var('verified_fcf_export', '') %}
{{ config(post_hook=[
    "copy (select duration_days, value from {{ this }} order by ordinal) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with inputs as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', start_date: 'DATE', end_date: 'DATE',
            operating_cash_flow: 'VARCHAR', capital_expenditures: 'VARCHAR'})
    {% else %}
    select null::bigint as ordinal, null::date as start_date, null::date as end_date,
        null::varchar as operating_cash_flow, null::varchar as capital_expenditures
    where false
    {% endif %}
)
select ordinal, date_diff('day', start_date, end_date) + 1 as duration_days,
    case when regexp_full_match(operating_cash_flow, '-?[0-9]+')
          and regexp_full_match(capital_expenditures, '-?[0-9]+')
        then to_json(cast(operating_cash_flow as hugeint) - cast(capital_expenditures as hugeint))
        else to_json(cast(operating_cash_flow as double) - cast(capital_expenditures as double))
    end as value
from inputs
