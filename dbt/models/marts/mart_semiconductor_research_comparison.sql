{% set resilience_path = var('semiconductor_research_resilience', '') %}
{% set profit_path = var('semiconductor_research_profit', '') %}
{% set benchmark_path = var('semiconductor_research_benchmark', '') %}
{% set export_path = var('semiconductor_research_export', '') %}
{% set export_query %}
copy (
    with rows as (select * from {% raw %}{{ this }}{% endraw %}),
    benchmark as (
        select content::json as data from read_text('{{ benchmark_path | replace("'", "''") }}')
    ), benchmark_counts as (
        select data as document,
            case when json_type(data->'platforms') = 'ARRAY' then json_array_length(data->'platforms')
                 else error('benchmark platforms must be an array') end as platforms,
            case when json_type(data->'implementation_target'->'implemented') = 'ARRAY'
                 then json_array_length(data->'implementation_target'->'implemented')
                 else error('benchmark implemented capabilities must be an array') end as implemented,
            case when json_type(data->'implementation_target'->'remaining') = 'ARRAY'
                 then json_array_length(data->'implementation_target'->'remaining')
                 else error('benchmark remaining capabilities must be an array') end as remaining
        from benchmark
    ),
    companies as (
        select entity_id, min(ordinal) as first_ordinal, last(record order by ordinal) as record
        from rows where kind = 'company' group by entity_id
    ), classifications as (
        select entity_id, last(record order by ordinal) as record
        from rows where kind = 'classification' group by entity_id
    )
    select (
        select coalesce(list(
            case when r.record is null then c.record else to_json(map_concat(
                c.record::map(varchar, json), (r.record->'fields')::map(varchar, json))) end
            order by c.first_ordinal), [])
        from companies c left join classifications r using (entity_id)
    ) as companies,
        coalesce(list(record order by entity_id, ordinal) filter (where kind = 'group'), []) as peer_groups,
        any_value(record) filter (where kind = 'source_api_hashes') as source_api_hashes,
        (select document from benchmark_counts) as benchmark,
        struct_pack(
            company_count := (select count(*) from companies),
            reported_fact_count := count(*) filter (where kind = 'db_reported_facts'),
            derived_metric_count := count(*) filter (where kind = 'db_derived_metrics'),
            evaluation_count := count(*) filter (where kind = 'db_evaluations'),
            evidence_edge_count := count(*) filter (where kind = 'db_evidence_edges'),
            benchmark_platform_count := (select platforms from benchmark_counts),
            implemented_capability_count := (select implemented from benchmark_counts),
            remaining_capability_count := (select remaining from benchmark_counts),
            classification_counts := map(list(entity_id order by entity_id) filter (where kind = 'count'),
            list(record order by entity_id) filter (where kind = 'count'))
        ) as summary,
        struct_pack(
            entities := coalesce(list(record order by ordinal) filter (where kind = 'db_entities'), []),
            reported_facts := coalesce(list(record order by ordinal) filter (where kind = 'db_reported_facts'), []),
            derived_metrics := coalesce(list(record order by ordinal) filter (where kind = 'db_derived_metrics'), []),
            evaluations := coalesce(list(record order by ordinal) filter (where kind = 'db_evaluations'), []),
            evidence_edges := coalesce(list(record order by ordinal) filter (where kind = 'db_evidence_edges'), [])
        ) as database
    from rows
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with source as materialized (
    {% if resilience_path and profit_path %}
    select
        case when json_type(resilience->'companies') = 'ARRAY'
             then resilience->'companies' else error('resilience companies must be an array') end as annual,
        case when json_type(profit->'companies') = 'ARRAY'
             then profit->'companies' else error('profit companies must be an array') end as quarterly,
        case when json_exists(resilience, '$.content_hash') and json_exists(profit, '$.content_hash')
            then json_object('resilience', resilience->'content_hash', 'profit', profit->'content_hash')
            else error('research input is missing a content_hash') end as hashes
    from (
        select r.content::json as resilience, p.content::json as profit
        from read_text('{{ resilience_path | replace("'", "''") }}') r
        cross join read_text('{{ profit_path | replace("'", "''") }}') p
    )
    {% else %}
    select null::json as annual, null::json as quarterly, null::json as hashes where false
    {% endif %}
), profit as (
    select p.value->>'id' as id, p.value->'quarters' as quarters
    from source, lateral json_each(quarterly) p
    qualify row_number() over (partition by id order by p.key::integer desc) = 1
), registered_entities as (
    select r.key::integer as ordinal,
        r.value->>'id' as id,
        r.value->>'name' as name,
        r.value->>'ticker' as ticker,
        coalesce(r.value->>'cik', 'None') as cik,
        r.value->>'role' as role
    from source cross join lateral json_each(annual) r
), input as (
    select r.key::integer as ordinal,
        json_object('id', r.value->'id', 'name', r.value->'name', 'ticker', r.value->'ticker',
            'cik', coalesce(r.value->>'cik', 'None'), 'role', r.value->'role', 'peer_group_id', r.value->'role',
            'latest_annual_period', r.value->'years'->0->'period_end', 'history_years', json_array_length(r.value->'years'),
            'quarter_history', json_array_length(coalesce(p.quarters, '[]'::json)),
            'quality', json_object('selected_tags', r.value->'selected_tags'),
            'annual_history', r.value->'years', 'quarterly_history', coalesce(p.quarters, '[]'::json),
            'scenarios', r.value->'scenarios', 'evaluations', '[]'::json, 'peer_context', '{}'::json) as company
    from source cross join lateral json_each(annual) r
    left join profit p on p.id = r.value->>'id'
    where json_array_length(r.value->'years') > 0
), history as (
    select company->>'id' as id, count(*) as years,
        count(*) filter (where (year.value->'free_cash_flow'->>'reported_value')::double >= 0) as positive_years,
        case when count(margin.fcf) >= 2 then stddev_pop(margin.fcf order by year.key::integer) end as fcf_margin_volatility
    from input, lateral json_each(company->'annual_history') year,
        lateral (select (year.value->'free_cash_flow'->>'reported_value')::double
            / nullif((year.value->'revenue'->>'reported_value')::double, 0) as fcf) margin
    group by 1
), source_periods as (
    select i.ordinal, i.company, i.company->>'id' as id, i.company->>'peer_group_id' as peer_group_id,
        i.company->'annual_history'->0 as latest,
        i.company->'annual_history'->(h.years - 1)::integer as oldest,
        i.company->'quarterly_history'->0 as quarter,
        h.years, h.positive_years, h.fcf_margin_volatility, s.severe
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
            'fcf_margin_volatility', fcf_margin_volatility,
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
), peer_contexts as (
    select id, json_group_object(metric, json_object('peer_median', peer_median, 'peer_count', peer_count,
        'peer_percentile', printf('%.4f', peer_percentile)::double)) as peer_context
    from peers group by id
), peer_medians as (
    select peer_group_id, metric, median(value) as value
    from selected_metrics where ordinal <= 5 group by peer_group_id, metric
), group_metrics as (
    select peer_group_id, to_json(map(list(metric order by metric), list(value order by metric))) as medians
    from peer_medians group by peer_group_id
), members as (
    select peer_group_id, list(id order by ordinal) as member_ids from companies group by peer_group_id
), evaluations as (
    select c.id, c.ordinal as company_ordinal, r.ordinal, r.rule_id, r.metric, c.metrics->r.metric as original,
        original::double as value,
        case when rule_id = 'minimum_two_year_runway' and c.self_funding then 'pass'
            when value is null then 'unknown'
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
), company_evaluations as (
    select id, list(json_object('rule_id', rule_id, 'value', original, 'result', result)
        order by ordinal) as evaluations
    from evaluations group by id
), annual_records as (
    select c.id as entity_id, c.ordinal::bigint * 1000000 + y.key::integer * 100 as ord,
        y.value->>'period_end' as period_end, y.value as year
    from companies c, lateral json_each(c.company->'annual_history') y
), reported_facts as (
    select entity_id, ord + f.position as ordinal, f.concept, year->f.concept as fact, period_end
    from annual_records cross join (values
        (0, 'revenue'), (1, 'operating_cash_flow'), (2, 'capital_expenditures'),
        (3, 'cash'), (4, 'short_term_investments'), (5, 'retained_earnings')
    ) f(position, concept)
    where (year->>f.concept) is not null
), annual_metrics as (
    select entity_id, ord + m.position as ordinal, m.metric, year->m.metric as fact, period_end,
        'metric:' || entity_id || ':' || period_end || ':' || m.metric as metric_id
    from annual_records cross join (values
        (0, 'total_debt'), (1, 'free_cash_flow'), (2, 'liquid_reserve')
    ) m(position, metric)
    where (year->>m.metric) is not null
), annual_edges as (
    select am.entity_id, am.ordinal + m.position * 10 as ordinal, am.metric_id as from_id,
        'fact:' || am.entity_id || ':' || am.period_end || ':' || rf.concept as to_id
    from annual_metrics am
    join (values ('free_cash_flow', 'operating_cash_flow', 0), ('free_cash_flow','capital_expenditures', 1),
        ('liquid_reserve', 'cash', 2), ('liquid_reserve', 'short_term_investments', 3)
    ) m(metric, concept, position) on m.metric = am.metric
    join reported_facts rf on rf.entity_id = am.entity_id and rf.period_end = am.period_end
        and rf.concept = m.concept and rf.ordinal // 100 = am.ordinal // 100
), metric_records as (
    select c.id as entity_id, c.ordinal::bigint * 1000000 + 10000 + m.id as ordinal,
        m.key as metric, m.value as value, c.latest->'period_end' as period_end
    from companies c, lateral json_each(c.metrics) m
    where json_type(m.value) in ('NULL', 'BIGINT', 'UBIGINT', 'DOUBLE')
)
select 'group' as kind, peer_group_id as entity_id, 0 as ordinal, json_object('id', peer_group_id,
    'label_ja', case when peer_group_id = 'semiconductor-equipment' then '半導体製造装置' else '半導体' end,
    'member_ids', member_ids, 'medians', medians) as record
from members join group_metrics using (peer_group_id)
union all
select 'classification', id, ordinal,
    json_object(
        'fields', json_object(
            'classification', classification, 'metrics', metrics, 'evaluations', coalesce(evaluations, []),
            'peer_context', coalesce(peer_context, '{}'::json), 'latest_quarter_period', quarter->'period_end',
            'classification_reasons', list_filter([
                case when self_funding then '深い下振れ後もFCF黒字'
                    else '深い下振れ耐久 ' || coalesce(metrics->>'severe_runway_years', 'None') || '年' end,
                'FCF黒字 ' || positive_years || '/' || years || '年',
                case when metrics->>'net_liquidity_usd' is null then '純流動性は負債fact不足'
                    when (metrics->>'net_liquidity_usd')::double >= 0 then '純流動性は非負' else '純流動性は負' end,
                printf('直近営業利益率 %.1f%%', (metrics->>'operating_margin')::double * 100),
                printf('データ充足率 %.0f%%', (metrics->>'data_completeness')::double * 100)
            ], lambda reason: reason is not null),
            'quality', json_object('selected_tags', company->'quality'->'selected_tags', 'required_checks', checks,
                'flags', list_filter([
                    case when years < 5 then 'annual_history_under_five_years' end,
                    case when latest->>'short_term_investments' is null then 'short_term_investments_not_separately_reported' end,
                    case when metrics->>'total_debt_usd' is null then 'debt_unavailable' end,
                    case when company->'quality'->'selected_tags'->>'capital_expenditures' = 'PaymentsToAcquireProductiveAssets' then 'alternative_capex_concept' end,
                    case when not checks.quarterly_profit then 'quarterly_profit_unavailable' end,
                    case when prior is null then 'prior_year_comparable_quarter_unavailable' end
                ], lambda flag: flag is not null))))
from companies
left join company_evaluations using (id)
left join peer_contexts using (id)
union all
select 'count', category, 0, to_json(count(id))
from (values ('resilient'), ('watch'), ('vulnerable'), ('incomplete')) s(category)
left join companies on classification = category
group by category

union all
select 'db_reported_facts', entity_id, ordinal, json_object(
    'id', 'fact:' || entity_id || ':' || period_end || ':' || concept,
    'issuer_id', entity_id, 'concept_id', concept, 'xbrl_tag', fact->'fact_tag', 'value', fact->'reported_value',
    'unit', case when json_exists(fact, '$.unit') then fact->'unit' else '"USD"'::json end,
    'period_start', fact->'period_start', 'period_end', fact->'period_end',
    'period_type', case when (fact->>'period_start') is null then 'instant' else 'duration' end,
    'form', fact->'form', 'accession', fact->'accession', 'source_url', fact->'source_url')
from reported_facts
union all
select 'db_derived_metrics', entity_id, ordinal, json_object(
    'id', metric_id, 'issuer_id', entity_id, 'metric_id', metric, 'value', fact->'reported_value',
    'unit', 'USD', 'period_end', period_end, 'formula', fact->'derivation')
from annual_metrics
union all
select 'db_derived_metrics', entity_id, ordinal, json_object(
    'id', 'metric:' || entity_id || ':' || metric, 'issuer_id', entity_id, 'metric_id', metric, 'value', value,
    'unit', case when ends_with(metric, '_usd') then 'USD' when ends_with(metric, '_bps') then 'basis_points' else 'ratio' end,
    'period_end', period_end)
from metric_records
union all
select 'db_evaluations', id, company_ordinal::bigint * 1000000 + ordinal, json_object(
    'id', 'evaluation:' || id || ':' || rule_id, 'issuer_id', id, 'rule_id', rule_id, 'value', original, 'result', result)
from evaluations
union all
select 'db_evidence_edges', entity_id, ordinal,
    json_object('from_id', from_id, 'relationship', 'derived_from', 'to_id', to_id)
from annual_edges
union all
select 'db_evidence_edges', id, company_ordinal::bigint * 1000000 + 10000 + ordinal,
    json_object('from_id', 'evaluation:' || id || ':' || rule_id,
        'relationship', 'uses_metric', 'to_id', 'metric:' || id || ':' || metric)
from evaluations
union all
select 'company', company->>'id', ordinal, company from input
union all
select 'db_entities', id, ordinal::bigint,
    json_object('id', id, 'type', 'issuer', 'name', name,
        'ticker', ticker, 'cik', cik, 'role', role,
        'peer_group_id', role)
from registered_entities
union all
select 'source_api_hashes', '', 0, hashes from source
