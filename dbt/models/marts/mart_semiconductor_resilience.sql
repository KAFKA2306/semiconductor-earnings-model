{% set input_path = var('semiconductor_resilience_input', '') %}
{% set export_path = var('semiconductor_resilience_export', '') %}
{{ config(post_hook=[
    "copy (select kind, entity_id, year_ordinal, record from {{ this }} order by kind, entity_id, year_ordinal, scenario_ordinal) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select content::json as doc from read_text('{{ input_path | replace("'", "''") }}')
    {% else %}
    select null::json as doc where false
    {% endif %}
), periods as (
    select json_extract_string(e.value, '$.entity_id') as entity_id,
        (e.value->>'year_ordinal')::integer as year_ordinal,
        {% for metric in ['cash','short_term_investments','operating_cash_flow','capital_expenditures','debt_current','debt_noncurrent','debt_total_reported'] %}
        case when json_type(e.value->'{{ metric }}') in ('BIGINT','UBIGINT')
            then (e.value->'{{ metric }}')::hugeint
            else trunc((e.value->'{{ metric }}')::double)::hugeint end as {{ metric }}{{ ',' if not loop.last }}
        {% endfor %}
    from input, lateral json_each(doc, '$.periods') e
), balances as (
    select *,
        cash + coalesce(short_term_investments, 0) as liquid_reserve,
        case when debt_current is not null or debt_noncurrent is not null
            then coalesce(debt_current, 0) + coalesce(debt_noncurrent, 0)
            else debt_total_reported end as total_debt,
        case when debt_current is not null or debt_noncurrent is not null then 'current_plus_noncurrent'
            when debt_total_reported is not null then 'single_reported_total' end as debt_method,
        operating_cash_flow - abs(capital_expenditures) as free_cash_flow
    from periods
), scenarios as (
    select e.key::integer as scenario_ordinal, e.value->>'id' as scenario_id,
        (e.value->>'operating_cash_flow_decline')::double as ocf_decline,
        (e.value->>'capital_expenditure_reduction')::double as capex_reduction
    from input, lateral json_each(doc, '$.scenarios') e
), stress as (
    select entity_id, year_ordinal, scenario_ordinal, scenario_id, liquid_reserve,
        round_even(operating_cash_flow::double * (1 - ocf_decline), 0)::hugeint as stressed_operating_cash_flow_usd,
        round_even(abs(capital_expenditures)::double * (1 - capex_reduction), 0)::hugeint as stressed_capital_expenditures_usd,
        stressed_operating_cash_flow_usd - stressed_capital_expenditures_usd as stressed_free_cash_flow_usd,
        greatest(-stressed_free_cash_flow_usd, 0) as annual_cash_burn_usd,
        liquid_reserve::double / nullif(annual_cash_burn_usd, 0) as liquid_reserve_runway_years
    from balances cross join scenarios
    where year_ordinal = 0
)
select 'year' as kind, entity_id, year_ordinal, null::integer as scenario_ordinal,
    json_object('liquid_reserve', liquid_reserve, 'total_debt', total_debt, 'debt_method', debt_method,
        'net_liquidity_usd', liquid_reserve - total_debt, 'free_cash_flow', free_cash_flow) as record
from balances
union all
select 'scenario', entity_id, year_ordinal, scenario_ordinal,
    json_object('scenario_id', scenario_id, 'stressed_operating_cash_flow_usd', stressed_operating_cash_flow_usd,
        'stressed_capital_expenditures_usd', stressed_capital_expenditures_usd, 'stressed_free_cash_flow_usd',
        stressed_free_cash_flow_usd, 'annual_cash_burn_usd', annual_cash_burn_usd,
        'liquid_reserve_runway_years', liquid_reserve_runway_years, 'runway_band', case
            when annual_cash_burn_usd = 0 then 'self_funding'
            when liquid_reserve_runway_years >= 5 then 'five_years_plus'
            when liquid_reserve_runway_years >= 2 then 'two_to_five_years'
            else 'under_two_years' end)
from stress
