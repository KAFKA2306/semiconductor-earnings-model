{% set input_path = var('semiconductor_resilience_input', '') %}
{% set sec_paths = var('semiconductor_resilience_companyfacts', []) %}
{% set export_path = var('semiconductor_resilience_export', '') %}
{% set export_query -%}
    with companies as (
    select entity_id,
        'sec_companyfacts' as availability,
        to_json(map(
            list(record->>'metric' order by scenario_ordinal) filter (where kind = 'tag'),
            list(record->'tag' order by scenario_ordinal) filter (where kind = 'tag')
        )) as selected_tags,
        coalesce(list(record order by year_ordinal) filter (where kind = 'public_year'), []::json[]) as years,
        coalesce(list(record order by scenario_ordinal) filter (where kind = 'scenario'), []::json[]) as scenarios,
        case when count(*) filter (where kind = 'public_year') > 0 then 'reported_annual_resilience_facts'
            else 'insufficient_annual_resilience_facts' end as quantitative_status
    from {{ '{{ this }}' }}
    where entity_id is not null
    group by entity_id
    ), public_fields as (
        select entity.entity_id, entity.year_ordinal, field.key, field.value
        from {{ '{{ this }}' }} entity, lateral json_each(entity.record) field
        where entity.kind = 'registry_entity'
            and field.key not in ('availability', 'quantitative_status', 'selected_tags', 'years', 'scenarios')
        union all
        select entity.entity_id, entity.year_ordinal, field.key, field.value
        from {{ '{{ this }}' }} entity join companies using (entity_id),
             lateral json_each(to_json(companies)) field
        where entity.kind = 'registry_entity' and field.key <> 'entity_id'
    ), public_companies as (
        select year_ordinal, json_group_object(key, value) as company
        from public_fields group by entity_id, year_ordinal
    )
    select coalesce((select list(company order by year_ordinal) from public_companies), []::json[]) as companies,
        (select list(record order by scenario_ordinal) from {{ '{{ this }}' }}
         where kind = 'scenario_definition') as scenarios
{%- endset %}
{{ config(post_hook=[
    "copy (" ~ export_query ~ ") to '" ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    {% if input_path %}
    select content::json as doc from read_text('{{ input_path | replace("'", "''") }}')
    {% else %}
    select null::json as doc where false
    {% endif %}
), source_metadata as (
    select (item.value->'entity')->>'id' as entity_id, item.value as metadata,
        min(item.key::bigint) over (partition by entity_id) as ordinal
    from input, lateral json_each(doc) item
    qualify row_number() over (partition by entity_id order by item.key::bigint desc) = 1
), policy(ordinal, metric, annual, us_gaap_tags, ifrs_tags) as (
    values
        (0, 'revenue', true, []::varchar[], []::varchar[]),
        (1, 'operating_cash_flow', true, ['NetCashProvidedByUsedInOperatingActivities'], ['CashFlowsFromUsedInOperatingActivities']),
        (2, 'capital_expenditures', true, ['PaymentsToAcquirePropertyPlantAndEquipment', 'PaymentsForAdditionsToPropertyPlantAndEquipment'], ['PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities']),
        (3, 'cash', false, ['CashAndCashEquivalentsAtCarryingValue'], ['CashAndCashEquivalents']),
        (4, 'short_term_investments', false, ['ShortTermInvestments', 'MarketableSecuritiesCurrent', 'ShortTermInvestmentsAndMarketableSecuritiesCurrent'], []::varchar[]),
        (5, 'retained_earnings', false, ['RetainedEarningsAccumulatedDeficit'], ['RetainedEarnings']),
        (6, 'debt_current', false, ['DebtCurrent', 'LongTermDebtCurrent', 'CurrentPortionOfLongTermDebt'], ['CurrentPortionOfLongtermBorrowings']),
        (7, 'debt_noncurrent', false, ['LongTermDebtNoncurrent', 'LongTermDebtAndFinanceLeaseObligationsNoncurrent'], ['LongtermBorrowings']),
        (8, 'debt_total_fallback', false, ['DebtAndFinanceLeaseObligations', 'DebtAndCapitalLeaseObligations', 'DebtLongtermAndShorttermCombinedAmount'], []::varchar[]),
        (9, 'depreciation_amortization', true, ['DepreciationDepletionAndAmortization'], []::varchar[]),
        (10, 'depreciation', true, ['Depreciation'], []::varchar[]),
        (11, 'asset_impairment_charges', true, ['AssetImpairmentCharges'], []::varchar[]),
        (12, 'remaining_performance_obligations', false, ['RevenueRemainingPerformanceObligation'], []::varchar[])
), source_facts as (
    {{ sec_companyfacts_documents(sec_paths) }}
), requests as (
    select entity_id, metric, annual, metadata->>'path' as path,
        coalesce((metadata->'entity')->>'taxonomy', 'us-gaap') as taxonomy,
        case when metric = 'revenue' then [(metadata->'entity')->>'revenue_tag']
            when taxonomy = 'ifrs-full' then ifrs_tags else us_gaap_tags end as tags
    from source_metadata cross join policy
), equivalents as (
    select ['RevenueFromContractWithCustomerExcludingAssessedTax', 'Revenues', 'SalesRevenueNet'] as revenue,
        ['PaymentsToAcquirePropertyPlantAndEquipment', 'PaymentsForAdditionsToPropertyPlantAndEquipment',
         'PaymentsToAcquireProductiveAssets'] as capex
), tag_requests as (
    select entity_id, metric, annual, path, taxonomy,
        case
            when annual and len(tags) = 1 and list_contains(revenue, tags[1]) then tags || revenue
            when annual and len(tags) > 0 and list_has_all(capex, tags) then tags || capex
            else tags
        end as expanded
    from requests cross join equivalents
), tag_priorities as (
    select entity_id, metric, annual, path, taxonomy, t.tag, t.priority
    from tag_requests, lateral unnest(expanded) with ordinality t(tag, priority)
    qualify row_number() over (partition by entity_id, metric, t.tag order by t.priority) = 1
), candidates as (
    select entity_id, metric, tag, priority, annual,
        f.key::bigint as ordinal, f.value as record,
        f.value->>'start' as period_start, f.value->>'end' as period_end
    from tag_priorities join source_facts using (path),
        lateral json_each(json_extract({{ sec_companyfacts_taxonomy('doc', 'taxonomy', 'path') }}, tag), '$.units.USD') f
    where (f.value->>'form') in ('10-K', '20-F', '40-F') and nullif(f.value->>'end', '') is not null
), selected_filings as (
    select *, case when annual then date_diff('day', period_start::date, period_end::date) end as days
    from candidates
    where (annual and nullif(period_start, '') is not null and days between 300 and 450)
        or (not annual and nullif(period_start, '') is null)
    qualify row_number() over (
        partition by entity_id, metric, tag, case when annual then period_start end, period_end
        order by coalesce(record->>'filed', '') desc, coalesce(record->>'accn', '') desc, ordinal
    ) = 1
), winning_tags as (
    select entity_id, metric, tag, priority
    from selected_filings
    group by entity_id, metric, tag, priority
    qualify row_number() over (
        partition by entity_id, metric
        order by max(period_end) desc, count(*) desc, priority
    ) = 1
), picked as (
    select f.* replace (json_merge_patch(f.record,
        json_object('tag', f.tag, 'unit', 'USD', 'duration_days', f.days)) as record)
    from selected_filings f join winning_tags w using (entity_id, metric, tag, priority)
), annual as (
    select entity_id, period_start, period_end,
        any_value(record) filter (where metric = 'revenue') as revenue,
        any_value(record) filter (where metric = 'operating_cash_flow') as operating_cash_flow,
        any_value(record) filter (where metric = 'capital_expenditures') as capital_expenditures,
        any_value(record) filter (where metric = 'depreciation_amortization') as depreciation_amortization,
        any_value(record) filter (where metric = 'depreciation') as depreciation,
        any_value(record) filter (where metric = 'asset_impairment_charges') as asset_impairment_charges
    from picked where annual group by entity_id, period_start, period_end
), instant as (
    select entity_id, period_end,
        any_value(record) filter (where metric = 'cash') as cash,
        any_value(record) filter (where metric = 'short_term_investments') as short_term_investments,
        any_value(record) filter (where metric = 'retained_earnings') as retained_earnings,
        any_value(record) filter (where metric = 'debt_current') as debt_current,
        any_value(record) filter (where metric = 'debt_noncurrent') as debt_noncurrent,
        any_value(record) filter (where metric = 'debt_total_fallback') as debt_total_reported,
        any_value(record) filter (where metric = 'remaining_performance_obligations') as remaining_performance_obligations
    from picked where not annual group by entity_id, period_end
), paired as (
    select a.*, cash, short_term_investments, retained_earnings, debt_current, debt_noncurrent, debt_total_reported,
        remaining_performance_obligations,
        (row_number() over (partition by entity_id order by period_end desc, period_start desc) - 1)::integer as year_ordinal
    from annual a join instant using (entity_id, period_end)
    where revenue is not null and operating_cash_flow is not null and capital_expenditures is not null and cash is not null
    qualify year_ordinal < 5
), raw_periods as (
    select json_object('entity_id', entity_id, 'year_ordinal', year_ordinal,
        'cash_accession', cash->'accn', 'investment_accession', short_term_investments->'accn',
        'ocf_accession', operating_cash_flow->'accn', 'capex_accession', capital_expenditures->'accn',
        'current_debt_accession', debt_current->'accn', 'noncurrent_debt_accession', debt_noncurrent->'accn',
        {% for metric in ['cash','short_term_investments','operating_cash_flow','capital_expenditures','debt_current','debt_noncurrent','debt_total_reported'] %}
        '{{ metric }}', {{ metric }}->'val'{{ ',' if not loop.last }}
        {% endfor %}
    ) as period from paired
), periods as (
    select json_extract_string(period, '$.entity_id') as entity_id,
        (period->>'year_ordinal')::integer as year_ordinal,
        period->>'cash_accession' as cash_accession, period->>'investment_accession' as investment_accession,
        period->>'ocf_accession' as ocf_accession, period->>'capex_accession' as capex_accession,
        period->>'current_debt_accession' as current_debt_accession,
        period->>'noncurrent_debt_accession' as noncurrent_debt_accession,
        {% for metric in ['cash','short_term_investments','operating_cash_flow','capital_expenditures','debt_current','debt_noncurrent','debt_total_reported'] %}
        case when json_type(period->'{{ metric }}') in ('BIGINT','UBIGINT')
            then (period->'{{ metric }}')::hugeint
            else trunc((period->'{{ metric }}')::double)::hugeint end as {{ metric }}{{ ',' if not loop.last }}
        {% endfor %}
    from raw_periods
), balances as (
    select *,
        case when short_term_investments is not null and cash_accession = investment_accession
            then cash + short_term_investments else cash end as liquid_reserve,
        case when short_term_investments is not null and cash_accession = investment_accession
            then 'cash + same-filing short-term investments' else 'cash only; short-term investments unavailable or from another filing' end as liquidity_method,
        case when debt_current is not null and debt_noncurrent is not null
                and current_debt_accession = noncurrent_debt_accession
            then debt_current + debt_noncurrent
            else debt_total_reported end as total_debt,
        case when debt_current is not null and debt_noncurrent is not null
                and current_debt_accession = noncurrent_debt_accession then 'current_plus_noncurrent'
            when debt_total_reported is not null then 'single_reported_total' end as debt_method,
        case when ocf_accession = capex_accession
            then operating_cash_flow - abs(capital_expenditures) end as free_cash_flow
    from periods
), scenarios(scenario_ordinal, scenario_id, name, ocf_decline, capex_reduction, description) as (
    values
        (0, 'cycle', '景気後退', 0.3::double, 0.15::double, '営業CFを30%減、CapExを15%削減。通常の半導体循環を想定した機械的感応度。'),
        (1, 'severe', '深い下振れ', 0.6::double, 0.35::double, '営業CFを60%減、CapExを35%削減。需要急減と投資抑制が同時進行するケース。'),
        (2, 'crisis', '危機', 0.9::double, 0.5::double, '営業CFを90%減、CapExを50%削減。資金創出がほぼ停止する極端な感応度。')
), stress as (
    select entity_id, year_ordinal, scenario_ordinal, scenario_id, liquid_reserve,
        round_even(operating_cash_flow::double * (1 - ocf_decline), 0)::hugeint as stressed_operating_cash_flow_usd,
        round_even(abs(capital_expenditures)::double * (1 - capex_reduction), 0)::hugeint as stressed_capital_expenditures_usd,
        stressed_operating_cash_flow_usd - stressed_capital_expenditures_usd as stressed_free_cash_flow_usd,
        greatest(-stressed_free_cash_flow_usd, 0) as annual_cash_burn_usd,
        liquid_reserve::double / nullif(annual_cash_burn_usd, 0) as liquid_reserve_runway_years
    from balances cross join scenarios
    where year_ordinal = 0 and free_cash_flow is not null
)
select 'scenario' as kind, entity_id, year_ordinal, scenario_ordinal,
    json_object('scenario_id', scenario_id, 'stressed_operating_cash_flow_usd', stressed_operating_cash_flow_usd,
        'stressed_capital_expenditures_usd', stressed_capital_expenditures_usd, 'stressed_free_cash_flow_usd',
        stressed_free_cash_flow_usd, 'annual_cash_burn_usd', annual_cash_burn_usd,
        'liquid_reserve_runway_years', printf('%.2f', liquid_reserve_runway_years)::double, 'runway_band', case
            when annual_cash_burn_usd = 0 then 'self_funding'
            when liquid_reserve_runway_years >= 5 then 'five_years_plus'
            when liquid_reserve_runway_years >= 2 then 'two_to_five_years'
            else 'under_two_years' end) as record
from stress

union all
select 'scenario_definition', null, null, scenario_ordinal, json_object(
    'id', scenario_id, 'name', name, 'operating_cash_flow_decline', ocf_decline,
    'capital_expenditure_reduction', capex_reduction, 'description', description)
from scenarios
union all
select 'registry_entity', entity_id, ordinal, null, metadata->'entity'
from source_metadata
union all
select 'tag', s.entity_id, null, p.ordinal, json_object('metric', p.metric, 'tag', w.tag)
from source_metadata s cross join policy p left join winning_tags w
    on w.entity_id = s.entity_id and w.metric = p.metric
union all
select 'public_year', p.entity_id, p.year_ordinal, null, json_object(
    'period_start', p.period_start, 'period_end', p.period_end, 'fiscal_year', p.revenue->'fy',
    {% for metric in ['revenue','operating_cash_flow','capital_expenditures','cash','short_term_investments',
                      'retained_earnings','debt_current','debt_noncurrent','debt_total_reported',
                      'depreciation_amortization','depreciation','asset_impairment_charges',
                      'remaining_performance_obligations'] %}
    '{{ metric }}', case when p.{{ metric }} is not null then json_object(
        'entity_id', p.entity_id, 'kind', '{{ 'debt_total' if metric == 'debt_total_reported' else metric }}',
        'fact_tag', p.{{ metric }}->'tag', 'unit', p.{{ metric }}->'unit',
        'taxonomy', coalesce((s.metadata->'entity')->>'taxonomy', 'us-gaap'),
        'reported_value', p.{{ metric }}->'val',
        'period_start', p.{{ metric }}->'start', 'period_end', p.{{ metric }}->'end',
        'duration_days', p.{{ metric }}->'duration_days',
        'form', p.{{ metric }}->'form', 'fiscal_year', p.{{ metric }}->'fy',
        'fiscal_period', p.{{ metric }}->'fp', 'filed', p.{{ metric }}->'filed',
        'accession', p.{{ metric }}->'accn',
        'source_url', 'https://www.sec.gov/Archives/edgar/data/' ||
            ((s.metadata->'entity')->>'cik')::bigint || '/' ||
            replace(coalesce(p.{{ metric }}->>'accn', error('Missing SEC accession')), '-', '') ||
            '/' || (p.{{ metric }}->>'accn') || '-index.html',
        'source_api_url', s.metadata->'url', 'source_payload_sha256', s.metadata->'source_sha256',
        'source_kind', 'SEC EDGAR Companyfacts / annual filing',
        'retrieved_at', s.metadata->'retrieved_at'
    ) end,
    {% endfor %}
    {% for metric, label in [('liquid_reserve', 'b.liquidity_method'),
                             ('total_debt', 'b.debt_method'),
                             ('free_cash_flow', "'operating cash flow - absolute capital expenditures'")] %}
    '{{ metric }}', case when b.{{ metric }} is not null then json_object(
        'entity_id', p.entity_id, 'kind', '{{ metric }}', 'reported_value', b.{{ metric }},
        'period_end', p.period_end, 'source_kind', 'derived_from_reported_facts', 'derivation', {{ label }}
    ) end,
    {% endfor %}
    'net_liquidity_usd', b.liquid_reserve - b.total_debt
)
from paired p join balances b using (entity_id, year_ordinal)
join source_metadata s using (entity_id)
