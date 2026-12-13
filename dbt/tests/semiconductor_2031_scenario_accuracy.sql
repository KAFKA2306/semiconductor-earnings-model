with scenarios as (
    select * from {{ ref('mart_semiconductor_2031_scenarios') }}
), formula_fixture as (
    select
        0.5::double as payout_ratio,
        0.03::double as terminal_growth_rate,
        0.08::double as required_return,
        100.0::double as current_share_price,
        5.0::double as current_eps,
        10.0::double as eps_2031,
        15.0::double as market_exit_pe
), formula_results as (
    select
        payout_ratio * (1 + terminal_growth_rate) / (required_return - terminal_growth_rate) as justified_pe,
        pow(current_share_price / (current_eps * market_exit_pe), 1.0 / 5) - 1 as implied_growth,
        pow(eps_2031 / current_eps, 1.0 / 5) - 1 as projected_growth,
        pow(eps_2031 * (payout_ratio * (1 + terminal_growth_rate)
            / (required_return - terminal_growth_rate)) / current_share_price, 1.0 / 5) - 1 as expected_return
    from formula_fixture
), violations as (
    select 'company_2031_scenario_scope_must_have_150_rows' as issue
    where (select count(*) from scenarios) <> 150
    union all
    select 'each_company_must_have_one_bear_base_bull_scenario'
    where exists (
        select entity_id from scenarios group by entity_id
        having count(*) <> 3 or count(distinct scenario) <> 3
    )
    union all
    select 'scenario_status_values_must_be_explicit'
    where exists (select 1 from scenarios where scenario_status not in
        ('inputs_pending', 'partial_inputs', 'inputs_complete'))
       or exists (select 1 from scenarios where valuation_status not in
        ('not_computable_missing_inputs', 'partially_computable', 'computed'))
    union all
    select 'pending_scenarios_must_not_publish_values_or_provenance_placeholders'
    where exists (
        select 1 from scenarios
        where scenario_status = 'inputs_pending'
          and (ai_volume_growth_cagr is not null or non_ai_volume_growth_cagr is not null
            or asp_growth_cagr is not null or market_share_change_pp is not null
            or revenue_2031 is not null or gross_margin_2031 is not null
            or operating_margin_2031 is not null or capex_2031 is not null or fcf_2031 is not null
            or eps_2031 is not null or current_eps is not null or current_share_price is not null
            or market_exit_pe is not null or payout_ratio is not null
            or terminal_growth_rate is not null or required_return is not null
            or demand_source_url is not null or financial_source_url is not null
            or eps_source_url is not null or market_source_url is not null
            or assumption_source_url is not null or assumption_model_id is not null
            or justified_exit_pe is not null or market_implied_eps_growth_cagr is not null
            or projected_eps_growth_cagr is not null or eps_growth_spread is not null
            or expected_return_cagr is not null)
    )
    union all
    select 'any_demand_inputs_require_source_and_as_of_metadata'
    where exists (select 1 from scenarios
        where (ai_volume_growth_cagr is not null or non_ai_volume_growth_cagr is not null
            or asp_growth_cagr is not null or market_share_change_pp is not null)
          and (demand_source_url is null or demand_as_of_date is null
            or demand_unit is null or demand_currency is null))
    union all
    select 'any_financial_inputs_require_source_and_as_of_metadata'
    where exists (select 1 from scenarios
        where (revenue_2031 is not null or gross_margin_2031 is not null
            or operating_margin_2031 is not null or capex_2031 is not null or fcf_2031 is not null)
          and (financial_source_url is null or financial_as_of_date is null
            or financial_unit is null or financial_currency is null))
    union all
    select 'EPS_inputs_require_source_and_as_of_metadata'
    where exists (select 1 from scenarios where (eps_2031 is not null or current_eps is not null)
        and (eps_source_url is null or eps_as_of_date is null or eps_unit is null or eps_currency is null))
    union all
    select 'market_inputs_require_source_and_as_of_metadata'
    where exists (select 1 from scenarios where (current_share_price is not null or market_exit_pe is not null)
        and (market_source_url is null or market_as_of_date is null or market_currency is null))
    union all
    select 'valuation_assumptions_require_a_versioned_model_and_source'
    where exists (select 1 from scenarios where (payout_ratio is not null or terminal_growth_rate is not null
            or required_return is not null)
        and (assumption_model_id is null or assumption_source_url is null or assumption_as_of_date is null))
    union all
    select 'inputs_complete_requires_all_typed_inputs_and_evidence_groups'
    where exists (select 1 from scenarios where scenario_status = 'inputs_complete'
        and (ai_volume_growth_cagr is null or non_ai_volume_growth_cagr is null
            or asp_growth_cagr is null or market_share_change_pp is null or revenue_2031 is null
            or gross_margin_2031 is null or operating_margin_2031 is null or capex_2031 is null
            or fcf_2031 is null or eps_2031 is null or current_eps is null
            or current_share_price is null or market_exit_pe is null or payout_ratio is null
            or terminal_growth_rate is null or required_return is null
            or demand_source_url is null or demand_as_of_date is null or demand_unit is null or demand_currency is null
            or financial_source_url is null or financial_as_of_date is null or financial_unit is null or financial_currency is null
            or eps_source_url is null or eps_as_of_date is null or eps_unit is null or eps_currency is null
            or market_source_url is null or market_as_of_date is null or market_currency is null
            or assumption_model_id is null or assumption_source_url is null or assumption_as_of_date is null))
    union all
    select 'computed_valuation_requires_all_return_comparison_outputs'
    where exists (select 1 from scenarios where valuation_status = 'computed'
        and (justified_exit_pe is null or market_implied_eps_growth_cagr is null
            or projected_eps_growth_cagr is null or eps_growth_spread is null or expected_return_cagr is null))
    union all
    select 'justified_exit_pe_must_match_gordon_growth_parameters'
    where exists (select 1 from scenarios where justified_exit_pe is not null
        and abs(justified_exit_pe - payout_ratio * (1 + terminal_growth_rate)
            / nullif(required_return - terminal_growth_rate, 0)) > 0.00000001)
    union all
    select 'projected_growth_spread_must_equal_projected_less_implied_growth'
    where exists (select 1 from scenarios where eps_growth_spread is not null
        and abs(eps_growth_spread - (projected_eps_growth_cagr - market_implied_eps_growth_cagr)) > 0.00000001)
    union all
    select 'valuation_formula_fixture_must_match_expected_2031_math'
    where (select abs(justified_pe - 10.3) > 0.00000001
        or abs(implied_growth - 0.059223841048812176) > 0.00000001
        or abs(projected_growth - 0.1486983549970351) > 0.00000001
        or abs((projected_growth - implied_growth) - 0.08947451394822292) > 0.00000001
        or abs(expected_return - 0.005929269389993053) > 0.00000001 from formula_results)
    union all
    select 'index_and_research_weights_must_not_be_inferred'
    where exists (select 1 from scenarios where official_sox_weight is not null
        or research_aggregation_weight is not null)
)
select issue from violations
