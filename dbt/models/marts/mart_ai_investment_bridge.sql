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
)
select 'digital' as kind, scenario, to_json(d) as record from digital d
union all
select 'physical', scenario, to_json(p) from physical p
union all
select 'combined', digital_scenario || ':' || physical_scenario, to_json(c) from combined c
