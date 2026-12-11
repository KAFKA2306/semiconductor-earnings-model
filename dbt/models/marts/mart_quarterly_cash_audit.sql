{% set input_path = var('quarterly_cash_input', '') %}
{% set export_path = var('quarterly_cash_export', '') %}
{{ config(post_hook=[
    "copy (select case when capital_expenditures_fact_tag_count = 1 then to_json(a) " ~
      "else json_merge_patch(to_json(a), json_object('capital_expenditures_total_usd', null, " ~
      "'residual_cash_flow_usd', null, 'capital_expenditures_to_operating_cash_flow', null)) end as record from {{ this }} a) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with recursive input as (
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
), parts as (
    select n, d, (n < 0) <> (d < 0) as negative,
        case when n < 0 then (-(n + 1))::uhugeint + 1 else n::uhugeint end as numerator,
        case when d < 0 then (-(d + 1))::uhugeint + 1 else d::uhugeint end as denominator
    from (
        select capex.comparable_total::hugeint as n,
            case when cash.total = 0 then error('Operating cash flow total must not be zero')
                 else cash.total::hugeint end as d
        from cash cross join capex
        where capex.comparable_total is not null
    ) ratios
),
initial as (
    select *, cast(numerator // denominator as varchar) as integer_text,
        numerator % denominator as remaining
    from parts where denominator <> 0
),
digits as (
    select integer_text, negative, denominator, remaining, ''::varchar as fraction
    from initial
    union all
    select integer_text, negative, denominator,
        (remaining - picked.digit::uhugeint * (denominator // 10)) * 10 - picked.digit::uhugeint * (denominator % 10),
        fraction || picked.digit::varchar
    from digits
    -- Compare with ceil(k*d/10) and subtract before multiplying. This
    -- keeps digit and remainder exact even near the 128-bit limit.
    cross join lateral (
        select count(*) as digit from range(1,10) d(k)
        where remaining >= k::uhugeint * (denominator // 10) + ((k::uhugeint * (denominator % 10) + 9) // 10)
    ) picked
    where remaining > 0 and length(ltrim(integer_text || fraction, '0')) < 28
),
last_step as (
    select * from digits
    where remaining = 0 or length(ltrim(integer_text || fraction, '0')) >= 28
),
-- Preserve the public Decimal(28 significant digits, half-even) string.
rounded_inputs as (
    select negative,
        case when length(integer_text) > 28 then left(integer_text,28)
            else coalesce(nullif(ltrim(integer_text || fraction, '0'), ''), '0') end as coefficient,
        case when length(integer_text) > 28 then length(integer_text) - 28 else -length(fraction) end as exponent,
        case when length(integer_text) > 28 then
                substr(integer_text,29,1) > '5' or (substr(integer_text,29,1) = '5' and
                (remaining > 0 or regexp_matches(substr(integer_text,30), '[1-9]') or substr(integer_text,28,1)::integer % 2 = 1))
             else remaining > denominator - remaining or (remaining = denominator - remaining and
                  right(ltrim(integer_text || fraction, '0'),1) in ('1','3','5','7','9')) end as round_up
    from last_step
),
rounded as (
    select *, cast(coefficient::hugeint + coalesce(round_up::integer,0) as varchar) as adjusted
    from rounded_inputs
),
normalized as (
    select negative, case when length(adjusted) > 28 then left(adjusted,28) else adjusted end as digits,
        exponent + case when length(adjusted) > 28 then 1 else 0 end as power
    from rounded
), ratio_text as (
    select (case when negative then '-' else '' end) ||
    (case when digits = '0' then '0'
        when power = 0 then digits
        when power > 0 or power + length(digits) - 1 < -6 then
            left(digits,1) || case when length(digits) = 1 then '' else '.' || substr(digits,2) end ||
            'E' || case when power + length(digits) - 1 >= 0 then '+' else '' end ||
            (power+length(digits)-1)::varchar
        when power + length(digits) <= 0 then '0.' || repeat('0', -power-length(digits)) || digits
        else left(digits, power+length(digits)) || '.' || substr(digits,power+length(digits)+1)
     end) as ratio
    from normalized
)
select cash.total as operating_cash_flow_total_usd,
    capex.amounts as capital_expenditures_by_fact_tag_usd,
    capex.tag_count as capital_expenditures_fact_tag_count,
    capex.comparable_total as capital_expenditures_total_usd,
    cash.total - capex.comparable_total as residual_cash_flow_usd,
    ratio_text.ratio as capital_expenditures_to_operating_cash_flow,
    case when capex.tag_count > 1 then json_object(
        'verdict', 'observed_with_limits',
        'findings', json_array(json_object(
            'id', 'capital_expenditure_concepts_not_comparable',
            'severity', 'major',
            'status', 'open',
            'detail', 'capital expenditures use multiple reported XBRL concepts; no combined capex or residual is published'
        ))
    ) else json_object('verdict', 'observed', 'findings', json_array()) end as cash_audit
from cash cross join capex left join ratio_text on true
