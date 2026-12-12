-- Independent normalized sensitivity, not observed sector growth or calibrated investment forecasts.
-- Latency for one project and steady-state pipeline throughput are different quantities.
with assumptions as (
    select * from (values
        ('illustrative_digital_only', 10.0, 1.0, 1.0, 1.0),
        ('illustrative_labs_expand', 10.0, 3.0, 1.0, 1.0),
        ('illustrative_full_pipeline_expands', 10.0, 3.0, 3.0, 1.0),
        ('illustrative_full_pipeline_and_yield', 10.0, 3.0, 3.0, 1.5)
    ) s(scenario, design_speed_multiple, physical_validation_capacity_multiple,
        deployment_capacity_multiple, conversion_yield_ratio)
), inputs as (
    select *, 0.3 as baseline_design_time_share, 0.5 as baseline_validation_time_share,
        0.2 as baseline_deployment_time_share,
        1.0 as baseline_relative_design_capacity, 1.0 as baseline_relative_validation_capacity,
        1.0 as baseline_relative_deployment_capacity, 1.0 as unit_net_profit_ratio
    from assumptions
), capacity as (
    select *,
        baseline_relative_design_capacity * design_speed_multiple as design_capacity,
        baseline_relative_validation_capacity * physical_validation_capacity_multiple as validation_capacity,
        baseline_relative_deployment_capacity * deployment_capacity_multiple as deployment_capacity
    from inputs
), output as (
    select *,
        least(design_capacity, validation_capacity, deployment_capacity) /
            least(baseline_relative_design_capacity, baseline_relative_validation_capacity,
                baseline_relative_deployment_capacity) as pipeline_throughput_multiple,
        least(design_capacity, validation_capacity, deployment_capacity) as limiting_capacity
    from capacity
)
select *,
    pipeline_throughput_multiple * conversion_yield_ratio as verified_deployed_outcome_multiple,
    pipeline_throughput_multiple * conversion_yield_ratio * unit_net_profit_ratio as illustrative_profit_multiple,
    case when design_capacity = limiting_capacity then true else false end as design_bottleneck,
    validation_capacity = limiting_capacity as validation_bottleneck,
    deployment_capacity = limiting_capacity as deployment_bottleneck,
    'illustrative_equal_initial_capacity_not_calibrated' as evidence_status,
    'No observed AECI-to-physical-outcome elasticity or sector earnings attribution' as investment_decision_status
from output
