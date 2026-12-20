{% set registry_path = var('repo_root') ~ '/data/registry/entities.json' %}
{% set assumptions_path = var('repo_root') ~ '/data/registry/scenario_assumptions_2031.json' %}

with registry as (
    select content::json as document
    from read_text('{{ registry_path | replace("'", "''") }}')
), assumptions as (
    select
        rec.value->>'entity_id' as entity_id,
        rec.value->>'scenario' as scenario,
        rec.value as record
    from read_text('{{ assumptions_path | replace("'", "''") }}') source,
        lateral json_each(source.content::json, '$.records') rec
), scope as (
    select member.value->>'entity_id' as entity_id,
        member.value->>'value_chain_stage' as value_chain_stage,
        member.value->>'classification_basis' as classification_basis,
        member.key::integer as scope_ordinal,
        universe.value->>'id' as universe_id
    from registry,
        lateral json_each(document, '$.research_universes') universe,
        lateral json_each(universe.value, '$.members') member
    where universe.value->>'id' = 'semiconductor-research-50'
), entities as (
    select issuer.value as record
    from registry, lateral json_each(document, '$.entities') issuer
), scenarios as (
    select * from (values ('bear'), ('base'), ('bull')) as scenario(scenario)
), inputs as (
    select
        scope.universe_id,
        scope.scope_ordinal,
        scope.entity_id,
        scope.value_chain_stage,
        scope.classification_basis,
        coalesce(entity.record->>'company_name', entity.record->>'name') as company_name,
        scenarios.scenario,
        coverage.latest_annual_revenue as baseline_annual_revenue,
        coverage.period_end as baseline_revenue_period_end,
        coverage.as_of_date as baseline_revenue_as_of_date,
        coverage.unit as baseline_revenue_unit,
        coverage.currency as baseline_revenue_currency,
        coverage.source_url as baseline_revenue_source_url,
        coverage.annual_operating_income as baseline_annual_operating_income,
        coverage.annual_operating_income_period_end as baseline_operating_income_period_end,
        coverage.annual_operating_income_as_of_date as baseline_operating_income_as_of_date,
        coverage.annual_operating_income_unit as baseline_operating_income_unit,
        coverage.annual_operating_income_currency as baseline_operating_income_currency,
        coverage.annual_operating_income_source_url as baseline_operating_income_source_url,
        coverage.annual_capex as baseline_annual_capex,
        coverage.annual_capex_period_end as baseline_capex_period_end,
        coverage.annual_capex_as_of_date as baseline_capex_as_of_date,
        coverage.annual_capex_unit as baseline_capex_unit,
        coverage.annual_capex_currency as baseline_capex_currency,
        coverage.annual_capex_source_url as baseline_capex_source_url,
        coverage.annual_fcf as baseline_annual_fcf,
        coverage.annual_fcf_period_end as baseline_fcf_period_end,
        coverage.annual_fcf_as_of_date as baseline_fcf_as_of_date,
        coverage.annual_fcf_unit as baseline_fcf_unit,
        coverage.annual_fcf_currency as baseline_fcf_currency,
        coverage.annual_fcf_source_url as baseline_fcf_source_url,
        (a.record->>'ai_volume_growth_cagr')::decimal(18, 8) as ai_volume_growth_cagr,
        (a.record->>'non_ai_volume_growth_cagr')::decimal(18, 8) as non_ai_volume_growth_cagr,
        (a.record->>'asp_growth_cagr')::decimal(18, 8) as asp_growth_cagr,
        (a.record->>'market_share_change_pp')::decimal(18, 8) as market_share_change_pp,
        round(
            coverage.latest_annual_revenue::double * pow(1 + (a.record->>'blended_revenue_cagr')::double, 5),
            4
        )::decimal(38, 4) as revenue_2031,
        (a.record->>'gross_margin_2031')::decimal(18, 8) as gross_margin_2031,
        (a.record->>'operating_margin_2031')::decimal(18, 8) as operating_margin_2031,
        round(
            coverage.latest_annual_revenue::double * pow(1 + (a.record->>'blended_revenue_cagr')::double, 5)
                * (a.record->>'capex_ratio_2031')::double,
            4
        )::decimal(38, 4) as capex_2031,
        round(
            coverage.latest_annual_revenue::double * pow(1 + (a.record->>'blended_revenue_cagr')::double, 5)
                * (a.record->>'fcf_margin_2031')::double,
            4
        )::decimal(38, 4) as fcf_2031,
        case when coverage.currency = a.record->>'eps_currency'
          and a.record->>'eps_currency' = a.record->>'eps_unit' then round(
            (coverage.latest_annual_revenue::double * pow(1 + (a.record->>'blended_revenue_cagr')::double, 5)
                * (a.record->>'operating_margin_2031')::double
                * (a.record->>'net_income_retention_factor')::double)
                / nullif((a.record->>'current_shares')::double, 0),
            8
        )::decimal(38, 8) end as eps_2031,
        (a.record->>'current_eps')::decimal(38, 8) as current_eps,
        (a.record->>'current_share_price')::decimal(38, 8) as current_share_price,
        (a.record->>'market_exit_pe')::decimal(18, 8) as market_exit_pe,
        (a.record->>'payout_ratio')::decimal(18, 8) as payout_ratio,
        (a.record->>'terminal_growth_rate')::decimal(18, 8) as terminal_growth_rate,
        (a.record->>'required_return')::decimal(18, 8) as required_return,
        (a.record->>'demand_source_url')::varchar as demand_source_url,
        try_cast(a.record->>'demand_as_of_date' as date) as demand_as_of_date,
        (a.record->>'demand_unit')::varchar as demand_unit,
        (a.record->>'demand_currency')::varchar as demand_currency,
        (a.record->>'financial_source_url')::varchar as financial_source_url,
        try_cast(a.record->>'financial_as_of_date' as date) as financial_as_of_date,
        (a.record->>'financial_unit')::varchar as financial_unit,
        (a.record->>'financial_currency')::varchar as financial_currency,
        (a.record->>'eps_source_url')::varchar as eps_source_url,
        try_cast(a.record->>'eps_as_of_date' as date) as eps_as_of_date,
        (a.record->>'eps_unit')::varchar as eps_unit,
        (a.record->>'eps_currency')::varchar as eps_currency,
        (a.record->>'market_source_url')::varchar as market_source_url,
        try_cast(a.record->>'market_as_of_date' as date) as market_as_of_date,
        (a.record->>'market_currency')::varchar as market_currency,
        (a.record->>'assumption_model_id')::varchar as assumption_model_id,
        (a.record->>'assumption_source_url')::varchar as assumption_source_url,
        try_cast(a.record->>'assumption_as_of_date' as date) as assumption_as_of_date
    from scope
    join entities entity on entity.record->>'id' = scope.entity_id
    cross join scenarios
    left join {{ ref('mart_semiconductor_company_research_coverage') }} coverage
      on coverage.entity_id = scope.entity_id
    left join assumptions a
      on a.entity_id = scope.entity_id
     and a.scenario = scenarios.scenario
     and coverage.annual_revenue_status = 'covered'
), multiples as (
    select *,
        case when payout_ratio between 0 and 1
              and terminal_growth_rate is not null
              and required_return > terminal_growth_rate
              and assumption_model_id is not null
              and assumption_source_url is not null
              and assumption_as_of_date is not null
            then payout_ratio * (1 + terminal_growth_rate)
                / nullif(required_return - terminal_growth_rate, 0)
        end as justified_exit_pe
    from inputs
), growth as (
    select *,
        case when current_share_price > 0 and current_eps > 0 and market_exit_pe > 0
              and market_currency = eps_currency and eps_unit = eps_currency
              and market_source_url is not null and market_as_of_date is not null
              and eps_source_url is not null and eps_as_of_date is not null
            then pow(current_share_price / nullif(current_eps * market_exit_pe, 0), 1.0 / 5) - 1
        end as market_implied_eps_growth_cagr,
        case when eps_2031 > 0 and current_eps > 0
              and eps_source_url is not null and eps_as_of_date is not null
              and assumption_model_id is not null and assumption_source_url is not null
              and assumption_as_of_date is not null
            then pow(eps_2031 / nullif(current_eps, 0), 1.0 / 5) - 1
        end as projected_eps_growth_cagr
    from multiples
)
select
    universe_id,
    scope_ordinal,
    entity_id,
    value_chain_stage,
    classification_basis,
    company_name,
    scenario,
    baseline_annual_revenue,
    baseline_revenue_period_end,
    baseline_revenue_as_of_date,
    baseline_revenue_unit,
    baseline_revenue_currency,
    baseline_revenue_source_url,
    baseline_annual_operating_income,
    baseline_operating_income_period_end,
    baseline_operating_income_as_of_date,
    baseline_operating_income_unit,
    baseline_operating_income_currency,
    baseline_operating_income_source_url,
    baseline_annual_capex,
    baseline_capex_period_end,
    baseline_capex_as_of_date,
    baseline_capex_unit,
    baseline_capex_currency,
    baseline_capex_source_url,
    baseline_annual_fcf,
    baseline_fcf_period_end,
    baseline_fcf_as_of_date,
    baseline_fcf_unit,
    baseline_fcf_currency,
    baseline_fcf_source_url,
    ai_volume_growth_cagr,
    non_ai_volume_growth_cagr,
    asp_growth_cagr,
    market_share_change_pp,
    revenue_2031,
    gross_margin_2031,
    operating_margin_2031,
    capex_2031,
    fcf_2031,
    eps_2031,
    current_eps,
    current_share_price,
    market_exit_pe,
    payout_ratio,
    terminal_growth_rate,
    required_return,
    justified_exit_pe,
    market_implied_eps_growth_cagr,
    case when market_implied_eps_growth_cagr is not null then null
        when current_eps is null then 'current_eps_unavailable'
        when current_eps <= 0 then 'current_eps_nonpositive'
        when current_share_price is null then 'current_share_price_unavailable'
        when current_share_price <= 0 then 'current_share_price_nonpositive'
        when market_exit_pe is null then 'market_exit_pe_unavailable'
        when market_exit_pe <= 0 then 'market_exit_pe_nonpositive'
        when market_currency is distinct from eps_currency or eps_unit is distinct from eps_currency
            then 'market_and_eps_currency_mismatch'
        else 'market_or_eps_provenance_unavailable' end as market_implied_eps_growth_reason,
    projected_eps_growth_cagr,
    projected_eps_growth_cagr - market_implied_eps_growth_cagr as eps_growth_spread,
    case when eps_2031 > 0 and justified_exit_pe > 0 and current_share_price > 0
          and market_currency = eps_currency and eps_unit = eps_currency
          and market_source_url is not null and market_as_of_date is not null
          and eps_source_url is not null and eps_as_of_date is not null
        then pow(eps_2031 * justified_exit_pe / current_share_price, 1.0 / 5) - 1
    end as expected_return_cagr,
    null::decimal(18, 8) as research_aggregation_weight,
    null::decimal(18, 8) as official_sox_weight,
    demand_source_url,
    demand_as_of_date,
    demand_unit,
    demand_currency,
    financial_source_url,
    financial_as_of_date,
    financial_unit,
    financial_currency,
    eps_source_url,
    eps_as_of_date,
    eps_unit,
    eps_currency,
    market_source_url,
    market_as_of_date,
    market_currency,
    assumption_model_id,
    assumption_source_url,
    assumption_as_of_date,
    list_filter([
        case when assumption_model_id is null then 'scenario_assumptions_unavailable' end,
        case when baseline_annual_revenue is null then 'baseline_revenue_unavailable' end,
        case when current_eps is null then 'current_eps_unavailable' end,
        case when current_share_price is null then 'current_share_price_unavailable' end,
        case when ai_volume_growth_cagr is null then 'ai_volume_growth_cagr_unavailable' end,
        case when market_exit_pe is null then 'market_exit_pe_unavailable' end,
        case when market_currency is not null and eps_currency is not null
            and (market_currency <> eps_currency or eps_unit <> eps_currency)
            then 'market_and_eps_currency_mismatch' end
    ], lambda reason: reason is not null) as scenario_input_reasons,
    case when ai_volume_growth_cagr is not null and non_ai_volume_growth_cagr is not null
          and asp_growth_cagr is not null and market_share_change_pp is not null
          and revenue_2031 is not null and gross_margin_2031 is not null
          and operating_margin_2031 is not null and capex_2031 is not null and fcf_2031 is not null
          and eps_2031 is not null and current_eps is not null and current_share_price is not null
          and market_exit_pe is not null and payout_ratio is not null
          and terminal_growth_rate is not null and required_return is not null
          and demand_source_url is not null and demand_as_of_date is not null
          and demand_unit is not null and demand_currency is not null
          and financial_source_url is not null and financial_as_of_date is not null
          and financial_unit is not null and financial_currency is not null
          and eps_source_url is not null and eps_as_of_date is not null
          and eps_unit is not null and eps_currency is not null
          and market_source_url is not null and market_as_of_date is not null
          and market_currency is not null
          and market_currency = eps_currency and eps_unit = eps_currency
          and baseline_revenue_currency = eps_currency and financial_currency = eps_currency
          and assumption_model_id is not null and assumption_source_url is not null
          and assumption_as_of_date is not null
        then 'inputs_complete'
        when ai_volume_growth_cagr is not null or non_ai_volume_growth_cagr is not null
          or asp_growth_cagr is not null or market_share_change_pp is not null or revenue_2031 is not null
          or gross_margin_2031 is not null or operating_margin_2031 is not null or capex_2031 is not null
          or fcf_2031 is not null or eps_2031 is not null or current_eps is not null
          or current_share_price is not null or market_exit_pe is not null or payout_ratio is not null
          or terminal_growth_rate is not null or required_return is not null
          or demand_source_url is not null or financial_source_url is not null or eps_source_url is not null
          or market_source_url is not null or assumption_model_id is not null
        then 'partial_inputs' else 'inputs_pending' end as scenario_status,
    case when justified_exit_pe is not null and market_implied_eps_growth_cagr is not null
          and projected_eps_growth_cagr is not null and projected_eps_growth_cagr - market_implied_eps_growth_cagr is not null
          and eps_2031 > 0 and justified_exit_pe > 0 and current_share_price > 0
        then 'computed'
        when justified_exit_pe is not null or market_implied_eps_growth_cagr is not null
          or projected_eps_growth_cagr is not null
        then 'partially_computable' else 'not_computable_missing_inputs' end as valuation_status,
    'Company-level results; no SOX weights or research-universe weights are inferred.'::varchar as aggregation_note
from growth
