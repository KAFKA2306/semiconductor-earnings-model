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
), companies as (
    select ordinal, company->>'id' as id, company->>'peer_group_id' as peer_group_id,
        company->'metrics' as metrics, metrics->>'severe_runway_band' as band,
        exists (select 1 from json_each(company->'scenarios') s
            where (s.value->>'scenario_id') = 'severe' and (s.value->'annual_cash_burn_usd')::double = 0) as self_funding,
        case when band = 'under_two_years' then 'vulnerable'
            when band in ('two_to_five_years', 'five_years_plus')
                or (metrics->'free_cash_flow_usd')::double < 0 then 'watch'
            when (metrics->'data_completeness')::double < 0.8 then 'incomplete'
            else 'resilient' end as classification
    from input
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
select 'classification', id, null, ordinal, to_json(classification) from companies
union all
select 'count', category, null, 0, to_json(count(id))
from (values ('resilient'), ('watch'), ('vulnerable'), ('incomplete')) s(category)
left join companies on classification = category
group by category
