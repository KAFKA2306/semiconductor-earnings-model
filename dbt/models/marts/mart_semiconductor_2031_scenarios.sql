{% set registry_path = var('repo_root') ~ '/data/registry/entities.json' %}

with registry as (
    select content::json as document
    from read_text('{{ registry_path | replace("'", "''") }}')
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
        null::decimal(18, 8) as ai_volume_growth_cagr,
        null::decimal(18, 8) as non_ai_volume_growth_cagr,
        null::decimal(18, 8) as asp_growth_cagr,
        null::decimal(18, 8) as market_share_change_pp,
        null::decimal(38, 4) as revenue_2031,
        null::decimal(18, 8) as gross_margin_2031,
        null::decimal(18, 8) as operating_margin_2031,
        null::decimal(38, 4) as capex_2031,
        null::decimal(38, 4) as fcf_2031,
        null::decimal(38, 8) as eps_2031,
        null::decimal(38, 8) as current_eps,
        null::decimal(38, 8) as current_share_price,
        null::decimal(18, 8) as market_exit_pe,
        null::decimal(18, 8) as payout_ratio,
        null::decimal(18, 8) as terminal_growth_rate,
        null::decimal(18, 8) as required_return,
        null::varchar as demand_source_url,
        null::date as demand_as_of_date,
        null::varchar as demand_unit,
        null::varchar as demand_currency,
        null::varchar as financial_source_url,
        null::date as financial_as_of_date,
        null::varchar as financial_unit,
        null::varchar as financial_currency,
        null::varchar as eps_source_url,
        null::date as eps_as_of_date,
        null::varchar as eps_unit,
        null::varchar as eps_currency,
        null::varchar as market_source_url,
        null::date as market_as_of_date,
        null::varchar as market_currency,
        null::varchar as assumption_model_id,
        null::varchar as assumption_source_url,
        null::date as assumption_as_of_date
    from scope
    join entities entity on entity.record->>'id' = scope.entity_id
    cross join scenarios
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
    projected_eps_growth_cagr,
    projected_eps_growth_cagr - market_implied_eps_growth_cagr as eps_growth_spread,
    case when eps_2031 > 0 and justified_exit_pe > 0 and current_share_price > 0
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
