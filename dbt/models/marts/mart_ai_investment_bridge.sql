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
        max(value) filter (where metric = 'nisa_growth_issuer_eligible') as issuer_nisa_growth_eligible,
        string_agg(distinct source_url, ' | ' order by source_url) as fund_source_urls
    from market_latest where scope = 'investment_fund_terms' group by entity
), candidates as (
    select * from (values
        ('NDX','nissay_nasdaq100',18.0,20.0,60.0,'AI development and monetization'),
        ('SOX','nissay_sox',22.0,20.0,25.0,'AI compute supply'),
        ('ACWI','emaxis_slim_acwi',10.0,15.0,15.0,'Global economy including physical applications'),
        ('SPX',null,12.0,18.0,0.0,'Broad US economy; comparison only'),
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
        m.dividend_yield_pct, f.fee_bps, f.issuer_nisa_growth_eligible, f.fund_source_urls,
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
),
-- Demand in calendar 2031; all future inputs are hypotheses, not company guidance.
-- Power includes facility overhead and non-accelerator IT load (facility_to_chip_power).
product_assumptions as (
    select * from (values
        ('bear',300.0,0.10,0.60,200.0,12000.0,4.0),
        ('base',550.0,0.20,0.80,400.0,20000.0,6.0),
        ('bull',1100.0,0.30,0.90,600.0,30000.0,8.0)
    ) a(demand_scenario, facility_twh, stock_growth, hbm_attach_rate,
        hbm_gb_per_attached_chip, accelerator_asp_usd, hbm_asp_usd_per_gb)
), demand_stock as (
    select *, 2031 as target_year, 1.0 as chip_kw, 0.70 as utilization,
        1.5 as facility_to_chip_power, 4.0 as chip_lifetime_years,
        facility_twh * 1e9 / (8760 * utilization * chip_kw * facility_to_chip_power) as installed_chips
    from product_assumptions
), demand_flow as (
    select *, installed_chips / (1 + stock_growth) as prior_installed_chips,
        installed_chips - prior_installed_chips + prior_installed_chips / chip_lifetime_years
            as annual_chip_shipments,
        annual_chip_shipments * hbm_attach_rate * hbm_gb_per_attached_chip as annual_hbm_gb,
        annual_chip_shipments / 72.0 as rack_equivalents,
        annual_chip_shipments * 2.0 / 70.0 as logic_wafer_starts,
        annual_chip_shipments * chip_kw / 1e6 as annual_chip_nameplate_gw,
        'https://www.iea.org/reports/key-questions-on-energy-and-ai/executive-summary' as context_source_url,
        'https://docs.nvidia.com/reference-architectures/vera-rubin-nvl72-ai-factory/system-hardware' as architecture_source_url,
        'scenario_not_forecast; steady age retirement proxy; 72 chips/rack, 2 dies/chip, 70 good dies/wafer assumed' as evidence_status
    from demand_stock
), manufacturing_capacity as (
    select *,
        logic_wafer_starts * 20.0 / (220 * 8760 * 0.68) as euv_tool_equivalents,
        annual_chip_shipments * 120.0 / (3600 * 8760 * 0.70) as test_tool_equivalents
    from demand_flow
), product_markets as (
    select demand_scenario, target_year, 'accelerator' as market_id, 'chip' as unit,
        annual_chip_shipments as demand_quantity, accelerator_asp_usd as assumed_asp_usd,
        'annual shipments' as quantity_basis from manufacturing_capacity
    union all select demand_scenario, target_year, 'hbm', 'GB', annual_hbm_gb, hbm_asp_usd_per_gb,
        'annual shipped memory; excludes non-AI memory' from manufacturing_capacity
    union all select demand_scenario, target_year, 'package', 'package', annual_chip_shipments, 1000.0,
        'one advanced package per accelerator assumed' from manufacturing_capacity
    union all select demand_scenario, target_year, 'substrate', 'substrate', annual_chip_shipments, 300.0,
        'one substrate per accelerator assumed' from manufacturing_capacity
    union all select demand_scenario, target_year, 'logic_foundry', 'wafer', logic_wafer_starts, 20000.0,
        'two dies per accelerator / 70 good dies per wafer' from manufacturing_capacity
    union all select demand_scenario, target_year, 'euv', 'tool', euv_tool_equivalents, null,
        'installed throughput equivalents for AI-related logic only; NOT annual tool sales' from manufacturing_capacity
    union all select demand_scenario, target_year, 'test', 'tool', test_tool_equivalents, null,
        'installed throughput equivalents; 120 seconds/device, serial test, 70% uptime assumed; NOT annual tool sales' from manufacturing_capacity
), product_suppliers as (
    select * from (values
        ('accelerator','US:NVDA','NVIDIA','Rubin GPU',0.65,0.45,'https://www.nvidia.com/ja-jp/data-center/vera-rubin-nvl72/'),
        ('accelerator','US:AMD','AMD','Instinct MI450X',0.15,0.25,'https://www.amd.com/en/products/accelerators/instinct/mi400/mi450x.html'),
        ('accelerator','US:AVGO','Broadcom','Custom XPU',0.10,0.30,'https://www.broadcom.com/info/ai/3point5d'),
        ('hbm',null,'SK hynix','HBM4',0.50,0.35,'https://news.skhynix.com/en/q2-2026-business-results/'),
        ('hbm','US:MU','Micron','HBM4',0.25,0.35,'https://jp.micron.com/about/press/news/micron-in-high-volume-production-of-hbm4-designed-for-nvidia-vera-rubin-pcie-gen6-ssd-and-socamm2'),
        ('hbm',null,'Samsung Electronics','HBM4',0.25,0.35,'https://news.samsung.com/global/samsung-ships-industry-first-commercial-hbm4-with-ultimate-performance-for-ai-computing'),
        ('package','US:TSM','TSMC','CoWoS',0.75,0.35,'https://www.tsmc.com/english/dedicatedFoundry/technology/platform_HPC_tech_WLSI'),
        ('substrate',null,'Ibiden','High-performance IC package substrates',0.30,0.20,'https://www.ibiden.com/company/2026/02/notice-regarding-capital-investment-plan-for-high-performance-ic-package-substrates.html'),
        ('logic_foundry','US:TSM','TSMC','Advanced logic wafer fabrication',0.75,0.40,'https://www.tsmc.com/english/dedicatedFoundry/technology/platform_HPC_tech_WLSI'),
        ('euv','US:ASML','ASML','TWINSCAN NXE:3800E',null,null,'https://www.asml.com/en/products/euv-lithography-systems/twinscan-nxe-3800e'),
        ('test','JP:6857','Advantest','V93000 EXA Scale',null,null,'https://www.advantest.com/en/news/2026/20261117.html')
    ) p(market_id, entity_id, company, product, assumed_capture_share, assumed_operating_margin, product_source_url)
), product_market_values as (
    select *, demand_quantity * assumed_asp_usd as implied_market_revenue_usd,
        'illustrative; upstream revenue is embedded in downstream prices; do not sum markets' as evidence_status
    from product_markets
), product_sensitivity as (
    select m.*, p.entity_id, p.company, p.product, p.assumed_capture_share, p.assumed_operating_margin,
        p.product_source_url,
        m.demand_quantity * p.assumed_capture_share as illustrative_company_quantity,
        m.implied_market_revenue_usd * p.assumed_capture_share as illustrative_company_product_revenue_usd,
        illustrative_company_product_revenue_usd * p.assumed_operating_margin as illustrative_company_product_operating_profit_usd,
        null::double as verified_annual_supply_capacity,
        null::double as company_product_free_cash_flow_usd,
        'Product existence sourced; adoption, price, capture and margin are uncalibrated assumptions. Supply cap, issuer-wide EPS and FCF unresolved.' as decision_status
    from product_market_values m join product_suppliers p using(market_id)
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
select 'investment_observation', scope || ':' || entity || ':' || metric || ':' || period_end::varchar || ':' || source_url, to_json(o) from market_observations o
union all
select 'product_demand', demand_scenario || ':2031', to_json(d) from manufacturing_capacity d
union all
select 'product_market', demand_scenario || ':' || market_id, to_json(m) from product_market_values m
union all
select 'product_supplier', demand_scenario || ':' || market_id || ':' || company, to_json(p) from product_sensitivity p
