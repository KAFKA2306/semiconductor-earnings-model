-- Five-year normalized fixed-basket price-return sensitivity, not an estimated forecast.
-- AECI is an observed capability index; all economic elasticities and financial inputs below are illustrative.
-- The time-horizon conversion is historical, not a demonstrated scaling law beyond the observed range.
with digital_assumptions as (
    select * from (values
        ('illustrative_demand_outpaces_efficiency', 20.0, 0.5, 1.0, 2.0),
        ('illustrative_demand_matches_efficiency', 20.0, 0.5, 1.0, 4.0),
        ('illustrative_efficiency_outpaces_demand', 20.0, 0.5, 1.0, 8.0)
    ) s(scenario, aeci_gain_points, work_elasticity_to_time_horizon,
        compute_per_work_multiple, compute_per_dollar_multiple)
), inputs as (
    select *, 5 as years,
        1.0 as hardware_spend_share_ratio, 1.0 as chip_supplier_capture_ratio,
        1.0 as chip_net_margin_ratio,
        0.6 as sox_baseline_ai_profit_share, 1.5 as sox_non_ai_profit_multiple,
        1.0 as sox_share_count_multiple, 1.0 as sox_terminal_to_initial_pe,
        0.3 as ndx_baseline_ai_profit_share, 2.0 as ndx_ai_profit_multiple,
        1.5 as ndx_non_ai_profit_multiple, 1.0 as ndx_share_count_multiple,
        1.0 as ndx_terminal_to_initial_pe
    from digital_assumptions
), capability as (
    select *, pow(2, aeci_gain_points / 5.0) as historical_time_horizon_equivalent,
        pow(2, aeci_gain_points / 5.0 * work_elasticity_to_time_horizon) as work_volume_multiple
    from inputs
), spend as (
    select *, work_volume_multiple * compute_per_work_multiple / compute_per_dollar_multiple
        as compute_spend_multiple
    from capability
), chips as (
    select *, compute_spend_multiple * hardware_spend_share_ratio * chip_supplier_capture_ratio
        as chip_ai_revenue_multiple
    from spend
), earnings as (
    select *, chip_ai_revenue_multiple * chip_net_margin_ratio as chip_ai_profit_multiple,
        (sox_baseline_ai_profit_share * chip_ai_revenue_multiple * chip_net_margin_ratio
            + (1 - sox_baseline_ai_profit_share) * sox_non_ai_profit_multiple)
            / sox_share_count_multiple as sox_eps_multiple,
        (ndx_baseline_ai_profit_share * ndx_ai_profit_multiple
            + (1 - ndx_baseline_ai_profit_share) * ndx_non_ai_profit_multiple)
            / ndx_share_count_multiple as ndx_eps_multiple
    from chips
), valuation as (
    select *, sox_eps_multiple * sox_terminal_to_initial_pe as sox_price_multiple,
        ndx_eps_multiple * ndx_terminal_to_initial_pe as ndx_price_multiple,
        greatest(0, (ndx_eps_multiple * ndx_terminal_to_initial_pe / sox_terminal_to_initial_pe
            * sox_share_count_multiple - (1 - sox_baseline_ai_profit_share) * sox_non_ai_profit_multiple)
            / (sox_baseline_ai_profit_share * hardware_spend_share_ratio
                * chip_supplier_capture_ratio * chip_net_margin_ratio)) as break_even_compute_spend_multiple
    from earnings
), returns as (
    select *, 100 * (pow(sox_price_multiple, 1.0 / years) - 1) as sox_price_cagr_pct,
        100 * (pow(ndx_price_multiple, 1.0 / years) - 1) as ndx_price_cagr_pct,
        break_even_compute_spend_multiple * compute_per_dollar_multiple / compute_per_work_multiple
            as break_even_work_volume_multiple
    from valuation
), digital as (
select *,
    sox_price_cagr_pct - ndx_price_cagr_pct as sox_minus_ndx_price_cagr_pp,
    case when break_even_work_volume_multiple > 0 and work_elasticity_to_time_horizon > 0
        then 5.0 * log2(break_even_work_volume_multiple) / work_elasticity_to_time_horizon
    end as illustrative_break_even_aeci_gain_points,
    case when sox_price_multiple > ndx_price_multiple then 'SOX'
         when sox_price_multiple < ndx_price_multiple then 'NASDAQ-100'
         else 'equal' end as scenario_price_return_leader,
    'illustrative_not_calibrated' as evidence_status,
    'insufficient_evidence_for_actual_index_ranking' as investment_decision_status,
    'https://www.anthropic.com/research/acceleration-in-ai-capabilities' as capability_method_source_url
from returns
),
physical_assumptions as (
    select * from (values
        ('illustrative_digital_only', 10.0, 1.0, 1.0, 1.0),
        ('illustrative_labs_expand', 10.0, 3.0, 1.0, 1.0),
        ('illustrative_full_pipeline_expands', 10.0, 3.0, 3.0, 1.0),
        ('illustrative_full_pipeline_and_yield', 10.0, 3.0, 3.0, 1.5)
    ) s(scenario, design_speed_multiple, physical_validation_capacity_multiple,
        deployment_capacity_multiple, conversion_yield_ratio)
), physical_inputs as (
    select *, 0.5 as baseline_conversion_rate,
        1.0 as baseline_relative_design_capacity, 1.0 as baseline_relative_validation_capacity,
        1.0 as baseline_relative_deployment_capacity, 1.0 as positive_unit_contribution_ratio
    from physical_assumptions
), physical_capacity as (
    select *,
        baseline_relative_design_capacity * design_speed_multiple as design_capacity,
        baseline_relative_validation_capacity * physical_validation_capacity_multiple as validation_capacity,
        baseline_relative_deployment_capacity * deployment_capacity_multiple as deployment_capacity
    from physical_inputs
), physical_output as (
    select *,
        least(design_capacity, validation_capacity, deployment_capacity) /
            least(baseline_relative_design_capacity, baseline_relative_validation_capacity,
                baseline_relative_deployment_capacity) as pipeline_throughput_multiple,
        least(design_capacity, validation_capacity, deployment_capacity) as limiting_capacity,
        case when baseline_conversion_rate * conversion_yield_ratio between 0 and 1
            then baseline_conversion_rate * conversion_yield_ratio end as scenario_conversion_rate
    from physical_capacity
), physical as (
select *,
    pipeline_throughput_multiple * scenario_conversion_rate / nullif(baseline_conversion_rate, 0)
        as illustrative_deployed_outcome_multiple,
    illustrative_deployed_outcome_multiple * positive_unit_contribution_ratio
        as illustrative_contribution_profit_multiple,
    design_capacity = limiting_capacity as design_bottleneck,
    validation_capacity = limiting_capacity as validation_bottleneck,
    deployment_capacity = limiting_capacity as deployment_bottleneck,
    'illustrative_equal_initial_capacity_not_calibrated' as evidence_status,
    'No observed AECI-to-physical-outcome elasticity or sector earnings attribution' as investment_decision_status
from physical_output
),
combined as (
    select d.scenario as digital_scenario, p.scenario as physical_scenario,
        d.years, d.aeci_gain_points, d.compute_spend_multiple,
        p.illustrative_deployed_outcome_multiple, p.illustrative_contribution_profit_multiple,
        d.sox_eps_multiple, d.ndx_eps_multiple,
        d.sox_terminal_to_initial_pe, d.ndx_terminal_to_initial_pe,
        d.sox_price_multiple, d.ndx_price_multiple,
        d.scenario_price_return_leader as leader_before_incremental_physical_profit,
        greatest(0, (d.sox_price_multiple - d.ndx_price_multiple) /
            d.ndx_terminal_to_initial_pe) as ndx_extra_eps_multiple_to_tie_if_sox_extra_zero,
        greatest(0, (d.ndx_price_multiple - d.sox_price_multiple) /
            d.sox_terminal_to_initial_pe) as sox_extra_eps_multiple_to_tie_if_ndx_extra_zero,
        case when p.illustrative_contribution_profit_multiple > 1 then
            (d.sox_price_multiple - d.ndx_price_multiple) /
                (p.illustrative_contribution_profit_multiple - 1)
        end as ndx_minus_sox_required_price_capture_per_physical_profit_increment,
        'Additional EPS is measured relative to each index initial EPS and must exclude earnings already included in the digital scenario.' as incremental_profit_basis,
        'illustrative_not_calibrated' as evidence_status,
        'insufficient_evidence_for_actual_index_ranking' as investment_decision_status
    from digital d cross join physical p
), bottleneck_sensitivity as (
    select
        'bottleneck_' || years_of_excess_cash_flow || 'y_' || discount_rate_pct || 'pct' as scenario,
        years_of_excess_cash_flow,
        discount_rate_pct,
        100.0 as price_premium_reference,
        100.0 * (discount_rate_pct / 100.0)
            / (1 - pow(1 + discount_rate_pct / 100.0, -years_of_excess_cash_flow))
            as required_annual_excess_equity_fcf_per_100_premium,
        'illustrative_break_even_not_company_valuation' as evidence_status,
        'level_year_end_incremental_equity_fcf; zero_after_stated_year; no_terminal_premium'
            as cash_flow_basis,
        'https://gwern.net/doc/ai/scaling/economics/2026-11-24-leopoldaschenbrenner-situationalawareness-lpletter-5-q32026.pdf'
            as hypothesis_source_url
    from (values (1), (3), (5)) duration(years_of_excess_cash_flow)
    cross join (values (8), (12), (16)) discount(discount_rate_pct)
), market_observations as (
    select * from {{ ref('stg_ai_demand_archive__observations') }}
    where scope in ('investment_index_valuation', 'investment_fund_terms', 'investment_earnings_quality')
), earnings_quality_periods as (
    select entity, period_start, period_end, source_url,
        {% for metric, unit, field in [
            ('operating_income', 'USD_million', 'operating_income'),
            ('other_income_net', 'USD_million', 'other_income_net'),
            ('pretax_income', 'USD_million', 'pretax_income'),
            ('equity_securities_net_gain', 'USD_million', 'equity_securities_net_gain'),
            ('marketable_equity_valuation_gain', 'USD_million', 'marketable_equity_valuation_gain'),
            ('equity_warrant_valuation_gain', 'USD_million', 'equity_warrant_valuation_gain'),
            ('debt_securities_reclassification_gain', 'USD_million', 'debt_securities_reclassification_gain'),
            ('private_equity_valuation_gain', 'USD_million', 'private_equity_valuation_gain'),
            ('diluted_eps', 'USD_per_share', 'gaap_eps')
        ] %}
        case when count(distinct value) filter (where metric = '{{ metric }}' and unit = '{{ unit }}') = 1
            then max(value) filter (where metric = '{{ metric }}' and unit = '{{ unit }}') end as {{ field }},
        {% endfor %}
        case when count(distinct basis) filter (where metric = 'other_income_net') = 1
            then max(basis) filter (where metric = 'other_income_net') end as attribution_basis
    from market_observations
    where scope = 'investment_earnings_quality' and period_kind = 'quarter'
        and metric <> 'investment_effect_diluted_eps'
    group by all
), issuer_eps_effects as (
    select entity, period_start, period_end,
        case when count(distinct value) = 1 and count(distinct basis) = 1
            then min(value) end as investment_effect_diluted_eps,
        case when count(distinct basis) = 1 then min(basis) end as eps_adjustment_basis,
        string_agg(distinct source_url, ' | ' order by source_url) as eps_adjustment_source_url
    from market_observations
    where scope = 'investment_earnings_quality' and period_kind = 'quarter'
        and metric = 'investment_effect_diluted_eps' and unit = 'USD_per_share'
        and basis in ('issuer_disclosed_equity_securities_effect',
            'issuer_disclosed_equity_securities_and_performance_fees_effect')
    group by entity, period_start, period_end
), earnings_quality_adjustments as (
    select q.*, e.investment_effect_diluted_eps, e.eps_adjustment_basis, e.eps_adjustment_source_url,
        case when q.entity = 'GOOGL' then equity_securities_net_gain
            when q.entity = 'AMZN' then marketable_equity_valuation_gain + equity_warrant_valuation_gain
                + debt_securities_reclassification_gain + private_equity_valuation_gain
        end as identified_investment_gain,
        case when q.entity = 'GOOGL' then 'net_equity_securities_gain'
            when q.entity = 'AMZN' then 'equity_warrant_debt_and_private_equity_gain'
        end as pretax_adjustment_basis
    from earnings_quality_periods q left join issuer_eps_effects e using (entity, period_start, period_end)
), earnings_quality_values as (
    select *, pretax_income - identified_investment_gain as investment_adjusted_pretax_income,
        gaap_eps - investment_effect_diluted_eps as investment_adjusted_eps,
        identified_investment_gain / nullif(pretax_income, 0) as investment_gain_share_of_pretax
    from earnings_quality_adjustments
), earnings_quality as (
    select c.*, p.operating_income as prior_operating_income, p.gaap_eps as prior_gaap_eps,
        p.investment_adjusted_pretax_income as prior_investment_adjusted_pretax_income,
        p.investment_adjusted_eps as prior_investment_adjusted_eps,
        p.eps_adjustment_basis as prior_eps_adjustment_basis,
        p.eps_adjustment_source_url as prior_eps_adjustment_source_url,
        case when p.operating_income > 0 then 100 * (c.operating_income / p.operating_income - 1) end as operating_income_yoy_pct,
        case when p.gaap_eps > 0 then 100 * (c.gaap_eps / p.gaap_eps - 1) end as gaap_eps_yoy_pct,
        case when p.investment_adjusted_pretax_income > 0 and c.pretax_adjustment_basis = p.pretax_adjustment_basis
            then 100 * (c.investment_adjusted_pretax_income / p.investment_adjusted_pretax_income - 1)
        end as investment_adjusted_pretax_yoy_pct,
        case when p.investment_adjusted_eps > 0 and c.eps_adjustment_basis = p.eps_adjustment_basis
            then 100 * (c.investment_adjusted_eps / p.investment_adjusted_eps - 1)
        end as normalized_eps_yoy_pct,
        case when c.investment_adjusted_eps is null or p.investment_adjusted_eps is null
            then 'issuer_disclosed_after_tax_effect_missing'
            when c.eps_adjustment_basis is distinct from p.eps_adjustment_basis
            then 'issuer_disclosed_adjustment_scope_differs'
            when p.investment_adjusted_eps <= 0 then 'nonpositive_prior_adjusted_eps'
            else 'same_scope_issuer_disclosed_investment_effect_only' end as normalization_basis
    from earnings_quality_values c join earnings_quality_values p
      on p.entity = c.entity and p.source_url = c.source_url
      and p.period_start = (c.period_start - interval 1 year)::date
      and p.period_end = (c.period_end - interval 1 year)::date
), market_latest as (
    select * from market_observations
    qualify dense_rank() over (partition by scope, entity, metric, unit order by period_end desc) = 1
), market as (
    select entity as index_id,
        case when count(distinct value) filter (where metric = 'forward_pe') = 1
            then max(value) filter (where metric = 'forward_pe') end as forward_pe,
        max(period_end) filter (where metric = 'forward_pe') as valuation_date,
        string_agg(distinct source_url, ' | ' order by source_url) filter (where metric = 'forward_pe') as valuation_source_url,
        max(value) filter (where metric = 'forward_pe_10y_average') as forward_pe_10y_average,
        max(value) filter (where metric = 'forward_pe_5y_average') as forward_pe_5y_average,
        max(value) filter (where metric = 'eps_yoy') as quarterly_eps_yoy_pct,
        max(period_end) filter (where metric = 'eps_yoy') as eps_period_end,
        max(value) filter (where metric = 'dividend_yield') as dividend_yield_pct
    from market_latest where scope = 'investment_index_valuation' group by entity
), funds as (
    select entity as fund_id, max(value) filter (where metric = 'management_fee_bps') as fee_bps,
        max(value) filter (where metric = 'estimated_effective_management_fee_bps') as estimated_effective_fee_bps,
        max(value) filter (where metric = 'distribution_decision_frequency') as distribution_decisions_per_year,
        max(value) filter (where metric = 'nisa_growth_issuer_eligible') as issuer_nisa_growth_eligible,
        string_agg(distinct source_url, ' | ' order by source_url) as fund_source_urls
    from market_latest where scope = 'investment_fund_terms' group by entity
), candidates as (
    select * from (values
        ('NDX','nissay_nasdaq100',18.0,20.0,60.0,'AI development and monetization'),
        ('SOX','nissay_sox',22.0,20.0,25.0,'AI compute supply'),
        ('ACWI','emaxis_slim_acwi',10.0,15.0,15.0,'Global economy including physical applications'),
        ('SPX','emaxis_slim_sp500',12.0,18.0,0.0,'Broad US economy; comparison only'),
        ('TOPIX','emaxis_slim_topix',null,null,null,'Broad Japanese equity; no calibrated forecast'),
        ('NIKKEI_HIGH_DIVIDEND_50','tracers_nikkei_high_dividend_50',null,null,null,'Japanese high-dividend equity; no calibrated forecast'),
        ('FTSE_US_HIGH_DIVIDEND_YIELD','rakuten_vym',null,null,null,'US high-dividend equity; no calibrated forecast'),
        ('RUT',null,null,null,null,'US small companies'),
        ('ACWI_EX_US',null,null,null,null,'Global ex-US diversification'),
        ('EM_IMI',null,null,null,null,'Emerging markets'),
        ('NYGBIG',null,null,null,null,'AI and big data; not the STOXX AI fund benchmark'),
        ('QGRD',null,null,null,null,'Grid infrastructure'),
        ('NQCYBR',null,null,null,null,'Cybersecurity'),
        ('CPQ',null,null,null,null,'Cloud computing'),
        ('NSETM',null,null,null,null,'Critical materials'),
        ('Q50',null,null,null,null,'Nasdaq next generation; valuation not obtained'),
        ('STOXX_GLOBAL_AI',null,null,null,null,'AI fund candidate; benchmark valuation not obtained'),
        ('ROBOTICS',null,null,null,null,'Theme requiring exact benchmark and fund verification'),
        ('GENETIC_ENGINEERING',null,null,null,null,'Theme requiring exact benchmark and fund verification')
    ) x(index_id,fund_id,illustrative_eps_cagr_pct,illustrative_terminal_pe,illustrative_weight_pct,exposure)
), comparison as (
    select c.*, m.forward_pe, m.valuation_date, m.valuation_source_url,
        m.forward_pe_10y_average, m.forward_pe_5y_average, m.quarterly_eps_yoy_pct, m.eps_period_end,
        m.dividend_yield_pct, f.fee_bps, f.estimated_effective_fee_bps, f.distribution_decisions_per_year,
        f.issuer_nisa_growth_eligible, f.fund_source_urls,
        5 as years,
        pow(1 + c.illustrative_eps_cagr_pct / 100.0, 5) * c.illustrative_terminal_pe / nullif(m.forward_pe, 0)
            as illustrative_gross_price_multiple,
        'illustrative_assumptions_not_forecast' as scenario_status,
        'missing_calibrated_earnings_forecasts_and_cross_index_method_alignment' as decision_status
    from candidates c left join market m using(index_id) left join funds f using(fund_id)
), fund_comparison as (
    select *,
        100 * (pow(illustrative_gross_price_multiple, 0.2) - 1) as illustrative_gross_price_cagr_pct,
        illustrative_gross_price_multiple * pow(1 - fee_bps / 10000.0, 5) as illustrative_fee_adjusted_price_multiple,
        100 * (pow(illustrative_fee_adjusted_price_multiple, 0.2) - 1) as illustrative_fee_adjusted_price_cagr_pct
    from comparison
), portfolio as (
    select sum(illustrative_weight_pct) as weight_total_pct,
        sum(illustrative_weight_pct * fee_bps / 100.0) as weighted_annual_fee_bps,
        sum(illustrative_weight_pct / 100.0 * illustrative_fee_adjusted_price_multiple) as illustrative_terminal_multiple,
        sum(illustrative_weight_pct * fee_bps / 100.0) / 10000.0 as annual_fee_per_initial_yen,
        100 * (pow(illustrative_terminal_multiple, 0.2) - 1) as illustrative_annualized_price_return_pct,
        'illustrative_weights_not_optimized; no personal balance stored; excludes dividends, FX, other costs and rebalancing' as basis
    from fund_comparison where illustrative_weight_pct > 0
    having sum(illustrative_weight_pct) = 100 and count(*) = count(illustrative_fee_adjusted_price_multiple)
), research_registry as (
    select content::json as document
    from read_text('{{ var("repo_root") | replace("'", "''") }}/data/registry/entities.json')
), research_candidates as (
    select member.value->>'entity_id' as entity_id,
        member.value->>'market' as market,
        member.value->>'security_ticker_or_code' as ticker,
        member.value->>'value_chain_stage' as layer,
        member.value->>'research_question' as research_question,
        member.value->>'primary_source_url' as primary_source_url,
        member.value->>'collection_source_id' as collection_source_id,
        try_cast(universe.value->>'as_of_date' as date) as universe_as_of,
        member.value->'assessment' as assessment
    from research_registry,
        lateral json_each(document, '$.research_universes') universe,
        lateral json_each(universe.value, '$.members') member
    where universe.value->>'id' = 'ai-bottleneck-research'
), collection_sources as (
    select s.value->>'id' as collection_source_id,
        try_cast(s.value->>'enabled' as boolean) as collection_enabled
    from read_text('{{ var("repo_root") | replace("'", "''") }}/data/earnings_ledger/source_registry.json') f,
        lateral json_each(f.content::json, '$.sources') s
), manual_facts as (
    select r.value->>'entity_id' as entity_id,
        r.value->>'concept_id' as metric, r.value->>'unit' as currency,
        try_cast(r.value->>'period_start' as date) as period_start,
        try_cast(r.value->>'period_end' as date) as period_end,
        try_cast(r.value->>'filed_at' as date) as filed_date,
        r.value->>'source_url' as source_url,
        r.value->>'source_url' as document_id,
        r.value->>'basis' as accounting_basis,
        try_cast(r.value->>'value' as double) as amount
    from read_text('{{ var("repo_root") | replace("'", "''") }}/data/financial_db/manual_observations.json') f,
        lateral json_each(f.content::json, '$.observations') r
    where r.value->>'value_type' = 'actual'
        and r.value->>'scope' = 'consolidated'
        and r.value->>'source_tier' in ('primary_regulatory', 'primary_company')
        and r.value->>'period_type' in ('annual','duration','quarter')
        and r.value->>'concept_id' in ('revenue','operating_income','operating_cash_flow','capital_expenditures')
), sec_facts as (
    select c.entity_id, f.metric, f.unit as currency, f.period_start, f.period_end,
        f.filed_date, f.source_url, f.accession_number as document_id, f.taxonomy as accounting_basis, f.value::double as amount
    from {{ ref('mart_verified_revenue_actuals') }} f
    join research_candidates c on f.entity_id = c.entity_id
    union all
    select c.entity_id, f.metric, f.unit, f.period_start, f.period_end, f.filed_date,
        f.source_url, f.accession_number, f.taxonomy, f.value::double
    from {{ ref('int_verified_sec_financial_actuals') }} f
    join research_candidates c on f.entity_id = c.entity_id
    where f.metric in ('operating_income','operating_cash_flow','capital_expenditures')
), ledger_facts as (
    select c.entity_id,
        case f.concept when 'operating_cf' then 'operating_cash_flow'
            when 'property_equipment_purchases' then 'capital_expenditures' else f.concept end as metric,
        f.currency, f.start::date as period_start, f.end::date as period_end,
        f.source_date::date as filed_date, f.source_url, f.source_id as document_id, f.accounting_standard as accounting_basis,
        (f.value * f.unit_scale)::double as amount
    from {{ ref('stg_earnings_ledger__statement_facts') }} f
    join research_candidates c on f.entity_id = c.entity_id or f.company_id = c.collection_source_id
    where f.scope in ('連結','consolidated') and f.comparison_basis is null
        and f.disclosure_status is distinct from 'not_disclosed'
        and f.end = f.current_end and length(f.source_sha256) = 64
        and ((f.statement = 'PL' and f.concept in ('revenue','operating_income'))
            or (f.statement = 'CF' and f.concept in ('operating_cf','property_equipment_purchases')))
), financial_facts as (
    select * from manual_facts
    union all select * from sec_facts
    union all select * from ledger_facts
), comparable_facts as (
    select entity_id, currency, period_start, period_end, filed_date, source_url, document_id, accounting_basis, metric,
        case when count(distinct amount) = 1 then min(amount) end as amount
    from financial_facts
    where isfinite(amount) and currency in ('USD','JPY','KRW','EUR','TWD')
        and period_start <= period_end and period_end <= filed_date
        and source_url like 'https://%' and nullif(document_id, '') is not null and nullif(accounting_basis, '') is not null
    group by all
), financial_periods as (
    select entity_id, currency, period_start, period_end, filed_date, source_url, document_id, accounting_basis,
        max(amount) filter (where metric = 'revenue') as revenue,
        max(amount) filter (where metric = 'operating_income') as operating_income,
        max(amount) filter (where metric = 'operating_cash_flow') as operating_cash_flow,
        abs(max(amount) filter (where metric = 'capital_expenditures')) as cash_capex
    from comparable_facts
    group by all
), latest_financials as (
    select *, operating_cash_flow - cash_capex as cash_purchase_fcf,
        operating_income / nullif(revenue, 0) as operating_margin
    from financial_periods f
    where revenue > 0 and exists (select 1 from research_candidates c where c.entity_id = f.entity_id
        and (try_cast(c.assessment->>'decision_date' as date) is null
            or f.filed_date <= try_cast(c.assessment->>'decision_date' as date)))
    qualify row_number() over (partition by entity_id order by period_end desc,
        date_diff('day', period_start, period_end) asc, filed_date desc,
        (operating_income is not null)::integer + (operating_cash_flow is not null)::integer
            + (cash_capex is not null)::integer desc, source_url, document_id, accounting_basis, currency) = 1
), research_evidence as (
    select c.*, coalesce(s.collection_enabled, false) as collection_enabled,
        f.currency, f.period_start, f.period_end, f.filed_date, f.source_url as financial_source_url, f.document_id as financial_document_id,
        f.accounting_basis, f.revenue, f.operating_income, f.operating_cash_flow, f.cash_capex,
        f.cash_purchase_fcf, f.operating_margin,
        try_cast(c.assessment->>'decision_date' as date) as decision_date,
        try_cast(c.assessment->>'annual_excess_fcfe_per_share' as double) as excess_fcfe,
        try_cast(c.assessment->>'excess_years' as integer) as excess_years,
        try_cast(c.assessment->>'discount_rate' as double) as discount_rate,
        try_cast(c.assessment->>'baseline_equity_value_per_share' as double) as baseline_value,
        try_cast(c.assessment->>'market_price_per_share' as double) as market_price,
        try_cast(c.assessment->>'funding_gap_after_committed_financing' as double) as funding_gap,
        c.assessment->>'currency' as valuation_currency,
        c.assessment->>'supply_evidence_url' as supply_evidence_url,
        c.assessment->>'valuation_source_url' as valuation_source_url,
        c.assessment->>'funding_evidence_url' as funding_evidence_url,
        c.assessment->>'refutation_condition' as refutation_condition,
        c.assessment->>'market_price_source_url' as market_price_source_url,
        c.assessment->>'assessment_model_id' as assessment_model_id,
        c.assessment->>'supply_evidence_sha256' as supply_evidence_sha256,
        c.assessment->>'valuation_source_sha256' as valuation_source_sha256,
        c.assessment->>'funding_evidence_sha256' as funding_evidence_sha256,
        try_cast(c.assessment->>'available_at' as date) as assessment_available_at
    from research_candidates c left join collection_sources s using (collection_source_id)
    left join latest_financials f using (entity_id)
), research_values as (
    select *,
        case when isfinite(excess_fcfe) and excess_fcfe >= 0 and excess_years > 0
            and isfinite(discount_rate) and discount_rate > 0
            and isfinite(baseline_value) and baseline_value >= 0
            and isfinite(market_price) and market_price > 0
            and valuation_currency = currency
            and filed_date <= decision_date and assessment_available_at <= decision_date
            and decision_date >= universe_as_of
            and supply_evidence_url like 'https://%' and valuation_source_url like 'https://%'
            and funding_evidence_url like 'https://%' and market_price_source_url like 'https://%'
            and nullif(trim(assessment_model_id), '') is not null
            and regexp_full_match(supply_evidence_sha256, '[a-f0-9]{64}')
            and regexp_full_match(valuation_source_sha256, '[a-f0-9]{64}')
            and regexp_full_match(funding_evidence_sha256, '[a-f0-9]{64}')
            and nullif(trim(refutation_condition), '') is not null
            then baseline_value + excess_fcfe * (1 - pow(1 + discount_rate, -excess_years)) / discount_rate
        end as conditional_equity_value_per_share
    from research_evidence
), company_research as (
    select * exclude (assessment),
        conditional_equity_value_per_share / nullif(market_price, 0) - 1 as conditional_value_gap,
        case when revenue is null then 'financial_evidence_missing'
            when operating_income is null or cash_purchase_fcf is null then 'financial_evidence_partial'
            when not coalesce(isfinite(conditional_equity_value_per_share), false) or not coalesce(isfinite(funding_gap), false)
                then 'valuation_evidence_pending'
            when funding_gap > 0 then 'funding_gap'
            when conditional_equity_value_per_share <= market_price then 'no_positive_value_gap'
            else 'eligible_for_etf_research' end as research_status,
        coalesce(revenue > 0 and operating_income is not null and cash_purchase_fcf is not null
            and isfinite(conditional_equity_value_per_share) and conditional_equity_value_per_share > market_price
            and isfinite(funding_gap) and funding_gap <= 0, false) as etf_target_eligible
    from research_values
), company_research_summary as (
    select layer, count(*) as candidate_count,
        count(revenue) as financial_observed_count,
        count(*) filter (where operating_income is not null and cash_purchase_fcf is not null) as financial_complete_count,
        count(conditional_equity_value_per_share) as conditional_valuation_count,
        count(*) filter (where etf_target_eligible) as etf_target_count
    from company_research group by layer

)

select 'digital' as kind, scenario, to_json(d) as record from digital d
union all
select 'physical', scenario, to_json(p) from physical p
union all
select 'combined', digital_scenario || ':' || physical_scenario, to_json(c) from combined c
union all
select 'index_comparison', index_id, to_json(x) from fund_comparison x
union all
select 'portfolio_sensitivity', 'illustrative_60_25_15', to_json(p) from portfolio p
union all
select 'bottleneck_sensitivity', scenario, to_json(b) from bottleneck_sensitivity b
union all
select 'investment_observation', scope || ':' || entity || ':' || metric || ':' || period_end::varchar || ':' || source_url, to_json(o) from market_observations o
union all
select 'company_research', entity_id, to_json(c) from company_research c
union all
select 'company_research_summary', layer, to_json(s) from company_research_summary s
union all
select 'etf_research_target', entity_id, json_object('entity_id', entity_id, 'market', market,
    'ticker', ticker, 'layer', layer, 'decision_date', decision_date, 'valuation_source_url', valuation_source_url)
from company_research where etf_target_eligible
union all
select 'earnings_quality', entity || ':' || period_end::varchar || ':' || source_url, to_json(q) from earnings_quality q
