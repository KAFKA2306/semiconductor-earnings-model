{% set input_path = var('quarterly_cash_input', '') %}
{% set export_path = var('quarterly_cash_export', '') %}
{{ config(post_hook=[
    "copy (select case when capital_expenditures_fact_tag_count = 1 then to_json(a) " ~
      "else json_merge_patch(to_json(a), json_object('capital_expenditures_total_usd', null, " ~
      "'residual_cash_flow_usd', null)) end as record from {{ this }} a) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {operating_cash_flow_usd: 'HUGEINT', capital_expenditures_usd: 'HUGEINT',
            capital_expenditures_fact_tag: 'VARCHAR'})
    {% else %}
    select null::hugeint as operating_cash_flow_usd, null::hugeint as capital_expenditures_usd,
        null::varchar as capital_expenditures_fact_tag where false
    {% endif %}
), capex_by_tag as (
    select capital_expenditures_fact_tag as tag, sum(capital_expenditures_usd) as amount
    from input group by 1
), capex as (
    select count(*) as tag_count, json_group_object(tag, amount) as amounts,
        case when count(*) = 1 then sum(amount) end as comparable_total
    from capex_by_tag
), cash as (
    select sum(operating_cash_flow_usd) as total
    from input having count(*) > 0
)
select cash.total as operating_cash_flow_total_usd,
    capex.amounts as capital_expenditures_by_fact_tag_usd,
    capex.tag_count as capital_expenditures_fact_tag_count,
    capex.comparable_total as capital_expenditures_total_usd,
    cash.total - capex.comparable_total as residual_cash_flow_usd,
    case when capex.tag_count > 1 then json_object(
        'verdict', 'observed_with_limits',
        'findings', json_array(json_object(
            'id', 'capital_expenditure_concepts_not_comparable',
            'severity', 'major',
            'status', 'open',
            'detail', 'capital expenditures use multiple reported XBRL concepts; no combined capex or residual is published'
        ))
    ) else json_object('verdict', 'observed', 'findings', json_array()) end as cash_audit
from cash cross join capex
