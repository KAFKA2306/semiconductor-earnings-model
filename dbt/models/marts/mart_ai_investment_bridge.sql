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
    where scope in ('investment_index_valuation', 'investment_fund_terms')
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
