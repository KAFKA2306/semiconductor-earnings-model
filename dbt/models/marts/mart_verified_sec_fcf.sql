{% set input_path = var('verified_fcf_input', '') %}
{% set export_path = var('verified_fcf_export', '') %}
{{ config(post_hook=[
    "copy (select ordinal, issue_code, duration_days, value from {{ this }} order by ordinal) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with inputs as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', start_date: 'DATE', end_date: 'DATE',
            operating_start: 'VARCHAR', operating_end: 'VARCHAR', capex_start: 'VARCHAR', capex_end: 'VARCHAR',
            operating_cash_flow: 'VARCHAR', capital_expenditures: 'VARCHAR'})
    {% else %}
    select null::bigint as ordinal, null::date as start_date, null::date as end_date,
        null::varchar as operating_start, null::varchar as operating_end,
        null::varchar as capex_start, null::varchar as capex_end,
        null::varchar as operating_cash_flow, null::varchar as capital_expenditures
    where false
    {% endif %}
), matched as (
    select *,
        case
            when operating_start is distinct from capex_start or operating_end is distinct from capex_end
                then 'FCF_INPUT_PERIOD_MISMATCH'
            when start_date is null or end_date is null or start_date > end_date
                then 'INVALID_FCF_PERIOD'
        end as issue_code
    from inputs
)
select ordinal, issue_code,
    case when issue_code is null then date_diff('day', start_date, end_date) + 1 end as duration_days,
    case
        when issue_code is not null then null
        when regexp_full_match(operating_cash_flow, '-?[0-9]+')
          and regexp_full_match(capital_expenditures, '-?[0-9]+')
            then to_json(cast(operating_cash_flow as hugeint) - cast(capital_expenditures as hugeint))
        else to_json(cast(operating_cash_flow as double) - cast(capital_expenditures as double))
    end as value
from matched
