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
), candidates as (
    select t.value->>'entity_id' as entity_id, t.value->>'metric' as metric,
        t.value->>'tag' as tag, (t.value->>'priority')::integer as priority,
        (t.value->>'annual')::boolean as annual,
        (doc->>'prefer_recency')::boolean as prefer_recency,
        f.key::bigint as ordinal, f.value as record,
        f.value->>'start' as period_start, f.value->>'end' as period_end
    from input, lateral json_each(doc, '$.facts') t,
        lateral json_each(t.value, '$.records') f
    where (f.value->>'form') = '10-K' and nullif(f.value->>'end', '') is not null
), selected_filings as (
    select *, case when annual then date_diff('day', period_start::date, period_end::date) end as days
    from candidates
    where (annual and nullif(period_start, '') is not null and days between 300 and 450)
        or (not annual and nullif(period_start, '') is null)
    qualify row_number() over (
        partition by entity_id, metric, tag, case when annual then period_start end, period_end
        order by coalesce(record->>'filed', '') desc, coalesce(record->>'accn', '') desc, ordinal
    ) = 1
), winning_tags as (
    select entity_id, metric, tag, priority
    from selected_filings
    group by entity_id, metric, tag, priority, prefer_recency
    qualify row_number() over (
        partition by entity_id, metric
        order by case when prefer_recency then max(period_end) end desc,
            case when prefer_recency then count(*) end desc, priority
    ) = 1
), picked as (
    select f.* replace (json_merge_patch(f.record,
        json_object('tag', f.tag, 'unit', 'USD', 'duration_days', f.days)) as record)
    from selected_filings f join winning_tags w using (entity_id, metric, tag, priority)
), annual as (
    select entity_id, period_start, period_end,
        any_value(record) filter (where metric = 'revenue') as revenue,
        any_value(record) filter (where metric = 'operating_cash_flow') as operating_cash_flow,
        any_value(record) filter (where metric = 'capital_expenditures') as capital_expenditures
    from picked where annual group by entity_id, period_start, period_end
), instant as (
    select entity_id, period_end,
        any_value(record) filter (where metric = 'cash') as cash,
        any_value(record) filter (where metric = 'short_term_investments') as short_term_investments,
        any_value(record) filter (where metric = 'retained_earnings') as retained_earnings,
        any_value(record) filter (where metric = 'debt_current') as debt_current,
        any_value(record) filter (where metric = 'debt_noncurrent') as debt_noncurrent,
        any_value(record) filter (where metric = 'debt_total_fallback') as debt_total_reported
    from picked where not annual group by entity_id, period_end
), paired as (
    select a.*, cash, short_term_investments, retained_earnings, debt_current, debt_noncurrent, debt_total_reported,
        (row_number() over (partition by entity_id order by period_end desc, period_start desc) - 1)::integer as year_ordinal
    from annual a join instant using (entity_id, period_end)
    where revenue is not null and operating_cash_flow is not null and capital_expenditures is not null and cash is not null
    qualify year_ordinal < 5
), raw_periods as (
    select e.value as period from input, lateral json_each(doc, '$.periods') e
    union all
    select json_object('entity_id', entity_id, 'year_ordinal', year_ordinal,
        {% for metric in ['cash','short_term_investments','operating_cash_flow','capital_expenditures','debt_current','debt_noncurrent','debt_total_reported'] %}
        '{{ metric }}', {{ metric }}->'val'{{ ',' if not loop.last }}
        {% endfor %}
    ) from paired
), periods as (
    select json_extract_string(period, '$.entity_id') as entity_id,
        (period->>'year_ordinal')::integer as year_ordinal,
        {% for metric in ['cash','short_term_investments','operating_cash_flow','capital_expenditures','debt_current','debt_noncurrent','debt_total_reported'] %}
        case when json_type(period->'{{ metric }}') in ('BIGINT','UBIGINT')
            then (period->'{{ metric }}')::hugeint
            else trunc((period->'{{ metric }}')::double)::hugeint end as {{ metric }}{{ ',' if not loop.last }}
        {% endfor %}
    from raw_periods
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

union all
select 'tag', entity_id, null, null, json_object('metric', metric, 'tag', tag)
from winning_tags
union all
select 'source', entity_id, year_ordinal, null, json_object(
    'period_start', period_start, 'period_end', period_end,
    'revenue', revenue, 'operating_cash_flow', operating_cash_flow, 'capital_expenditures', capital_expenditures,
    'cash', cash, 'short_term_investments', short_term_investments, 'retained_earnings', retained_earnings,
    'debt_current', debt_current, 'debt_noncurrent', debt_noncurrent, 'debt_total_reported', debt_total_reported
) from paired
union all
select 'selected', entity_id, null, null, json_object('metric', metric, 'annual', annual, 'fact', record)
from picked
where (select coalesce(bool_or((doc->>'return_selected')::boolean), false) from input)
