{% set input_path = var('semiconductor_research_input', '') %}
{% set export_path = var('semiconductor_research_export', '') %}
{{ config(post_hook=[
    "copy (select kind, entity_id, metric, record from {{ this }} order by kind, entity_id, ordinal) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select e.key::integer as ordinal, e.value as company
    from read_text('{{ input_path | replace("'", "''") }}'),
        lateral json_each(content::json) e
    {% else %}
    select null::integer as ordinal, null::json as company where false
    {% endif %}
), history as (
    select company->>'id' as id, count(*) as years,
        count(*) filter (where (year.value->'free_cash_flow'->>'reported_value')::double >= 0) as positive_years
    from input, lateral json_each(company->'annual_history') year
    group by 1
), source_periods as (
    select i.ordinal, i.company, i.company->>'id' as id, i.company->>'peer_group_id' as peer_group_id,
        i.company->'annual_history'->0 as latest,
        i.company->'annual_history'->(h.years - 1)::integer as oldest,
        i.company->'quarterly_history'->0 as quarter,
        h.years, h.positive_years, s.severe
    from input i
    join history h on h.id = (i.company->>'id')
    cross join lateral (
        select value as severe from json_each(i.company->'scenarios')
        where (value->>'scenario_id') = 'severe'
        order by key::integer limit 1
    ) s
), compared_periods as (
    select *, p.prior
    from source_periods i
    left join lateral (
        select value as prior from json_each(i.company->'quarterly_history')
        where (value->>'fiscal_year')::integer = (i.quarter->>'fiscal_year')::integer - 1
            and (value->>'fiscal_period') = (i.quarter->>'fiscal_period')
        order by key::integer limit 1
    ) p on true
), values_by_period as (
    select *,
        (latest->'revenue'->>'reported_value')::double as annual_revenue,
        (oldest->'revenue'->>'reported_value')::double as oldest_revenue,
        (oldest->'liquid_reserve'->>'reported_value')::double as oldest_liquidity,
        (latest->'free_cash_flow'->'reported_value') as latest_fcf,
        (latest->'liquid_reserve'->'reported_value') as liquid_reserve,
        (latest->'total_debt'->'reported_value') as total_debt,
        (latest->'net_liquidity_usd') as net_liquidity,
        (latest->'retained_earnings'->'reported_value') as retained_earnings,
        abs((latest->'capital_expenditures'->>'reported_value')::double) as capex,
        (quarter->'revenue'->>'reported_value')::double as latest_q_revenue,
        (quarter->'operating_income'->>'reported_value')::double as latest_q_operating_income,
        (prior->'revenue'->>'reported_value')::double as prior_q_revenue,
        (prior->'operating_income'->>'reported_value')::double as prior_q_operating_income,
        latest_q_operating_income / nullif(latest_q_revenue, 0) as operating_margin,
        prior_q_operating_income / nullif(prior_q_revenue, 0) as prior_operating_margin,
        struct_pack(
            annual_revenue := (latest->>'revenue') is not null,
            annual_ocf := (latest->>'operating_cash_flow') is not null,
            annual_capex := (latest->>'capital_expenditures') is not null,
            cash := (latest->>'cash') is not null,
            retained_earnings := (latest->>'retained_earnings') is not null,
            total_debt := (latest->>'total_debt') is not null,
            quarterly_profit := quarter is not null,
            minimum_four_annual_periods := years >= 4
        ) as checks
    from compared_periods
), computed_metrics as (
    select ordinal, id, peer_group_id, company, latest, quarter, prior, years, positive_years, severe, checks,
        json_object(
            'free_cash_flow_usd', latest_fcf,
            'free_cash_flow_margin', latest_fcf::double / nullif(annual_revenue, 0),
            'operating_margin', operating_margin,
            'revenue_yoy', latest_q_revenue / nullif(prior_q_revenue, 0) - 1,
            'operating_income_yoy', latest_q_operating_income / nullif(prior_q_operating_income, 0) - 1,
            'operating_margin_delta_bps', round_even((operating_margin - prior_operating_margin) * 10000, 0)::bigint,
            'liquid_reserve_usd', liquid_reserve, 'retained_earnings_usd', retained_earnings,
            'total_debt_usd', total_debt, 'net_liquidity_usd', net_liquidity,
            'liquidity_to_revenue', liquid_reserve::double / nullif(annual_revenue, 0),
            'capex_intensity', capex / nullif(annual_revenue, 0),
            'positive_fcf_ratio', positive_years::double / years,
            'revenue_cagr', case when annual_revenue > 0 and oldest_revenue > 0 and years > 1
                then pow(annual_revenue / oldest_revenue, 1.0 / (years - 1)) - 1 end,
            'liquidity_cagr', case when liquid_reserve::double > 0 and oldest_liquidity > 0 and years > 1
                then pow(liquid_reserve::double / oldest_liquidity, 1.0 / (years - 1)) - 1 end,
            'fcf_margin_volatility', company->'fcf_margin_volatility',
            'severe_stressed_fcf_usd', severe->'stressed_free_cash_flow_usd',
            'severe_runway_years', severe->'liquid_reserve_runway_years',
            'severe_runway_band', severe->'runway_band',
            'data_completeness', (
                checks.annual_revenue::int + checks.annual_ocf::int + checks.annual_capex::int
                + checks.cash::int + checks.retained_earnings::int + checks.total_debt::int
                + checks.quarterly_profit::int + checks.minimum_four_annual_periods::int
            ) / 8.0
        ) as metrics
    from values_by_period
), companies as (
    select *, metrics->>'severe_runway_band' as band,
        (severe->'annual_cash_burn_usd')::double = 0 as self_funding,
        case when band = 'under_two_years' then 'vulnerable'
            when band in ('two_to_five_years', 'five_years_plus')
                or (metrics->'free_cash_flow_usd')::double < 0 then 'watch'
            when (metrics->'data_completeness')::double < 0.8 then 'incomplete'
            else 'resilient' end as classification
    from computed_metrics
), selected_metrics as (
    select c.id, c.peer_group_id, m.ordinal, m.metric, (c.metrics->m.metric)::double as value
    from companies c, (values
        (0, 'free_cash_flow_margin'), (1, 'operating_margin'), (2, 'revenue_yoy'),
        (3, 'liquidity_to_revenue'), (4, 'capex_intensity'), (5, 'positive_fcf_ratio'),
        (6, 'revenue_cagr'), (7, 'liquidity_cagr'), (8, 'fcf_margin_volatility'), (9, 'data_completeness')
    ) m(ordinal, metric)
), peers as (
    select m.id, m.metric, m.ordinal,
        median(p.value) as peer_median, count(p.value) as peer_count,
        case when m.value is not null then ((count(*) filter (where p.value < m.value))
            + 0.5 * (count(*) filter (where p.value = m.value))) / nullif(count(p.value), 0) end as peer_percentile
    from selected_metrics m
    join selected_metrics p on p.peer_group_id = m.peer_group_id and p.metric = m.metric
    group by m.id, m.metric, m.ordinal, m.value
), peer_medians as (
    select peer_group_id, metric, median(value) as value
    from selected_metrics where ordinal <= 5 group by peer_group_id, metric
), group_metrics as (
    select peer_group_id, to_json(map(list(metric order by metric), list(value order by metric))) as medians
    from peer_medians group by peer_group_id
), members as (
    select peer_group_id, list(id order by ordinal) as member_ids from companies group by peer_group_id
), evaluations as (
    select c.id, r.ordinal, r.rule_id, c.metrics->r.metric as original,
        original::double as value,
        case when value is null then 'unknown'
            when rule_id = 'minimum_two_year_runway' and c.self_funding then 'pass'
            when rule_id = 'operating_profitability' and value > 0 then 'pass'
            when rule_id <> 'operating_profitability' and value >= cutoff then 'pass'
            else 'fail' end as result
    from companies c, (values
        (0, 'severe_self_funding', 'severe_stressed_fcf_usd', 0),
        (1, 'minimum_two_year_runway', 'severe_runway_years', 2),
        (2, 'fcf_consistency', 'positive_fcf_ratio', 0.6),
        (3, 'net_liquidity_nonnegative', 'net_liquidity_usd', 0),
        (4, 'operating_profitability', 'operating_margin', 0),
        (5, 'minimum_data_quality', 'data_completeness', 0.8)
    ) r(ordinal, rule_id, metric, cutoff)
)
select 'peer' as kind, id as entity_id, metric, ordinal,
    json_object('peer_median', peer_median, 'peer_count', peer_count, 'peer_percentile', peer_percentile) as record
from peers
union all
select 'group', peer_group_id, null, 0, json_object('id', peer_group_id,
    'label_ja', case when peer_group_id = 'semiconductor-equipment' then '半導体製造装置' else '半導体' end,
    'member_ids', member_ids, 'medians', medians)
from members join group_metrics using (peer_group_id)
union all
select 'evaluation', id, rule_id, ordinal, json_object('rule_id', rule_id, 'value', original, 'result', result)
from evaluations
union all
select 'classification', id, null, ordinal,
    json_object('classification', classification, 'metrics', metrics, 'required_checks', checks,
        'positive_years', positive_years, 'has_prior', prior is not null,
        'latest_quarter_period', quarter->'period_end', 'self_funding', self_funding)
from companies
union all
select 'count', category, null, 0, to_json(count(id))
from (values ('resilient'), ('watch'), ('vulnerable'), ('incomplete')) s(category)
left join companies on classification = category
group by category
