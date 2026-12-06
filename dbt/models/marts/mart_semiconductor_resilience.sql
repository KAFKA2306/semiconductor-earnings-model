{% set input_path = var('semiconductor_resilience_input', '') %}
{% set sec_paths = var('semiconductor_resilience_companyfacts', []) %}
{% set export_path = var('semiconductor_resilience_export', '') %}
{% set export_query -%}
    {% if sec_paths %}
    select entity_id,
        to_json(map(
            list(record->>'metric' order by scenario_ordinal) filter (where kind = 'tag'),
            list(record->'tag' order by scenario_ordinal) filter (where kind = 'tag')
        )) as selected_tags,
        coalesce(list(record order by year_ordinal) filter (where kind = 'public_year'), []::json[]) as years,
        coalesce(list(record order by scenario_ordinal) filter (where kind = 'scenario'), []::json[]) as scenarios,
        case when count(*) filter (where kind = 'public_year') > 0 then 'reported_annual_resilience_facts'
            else 'insufficient_annual_resilience_facts' end as quantitative_status
    from {{ '{{ this }}' }}
    group by entity_id order by entity_id
    {% else %}
    select kind, entity_id, year_ordinal, record from {{ '{{ this }}' }}
    order by kind, entity_id, year_ordinal, scenario_ordinal
    {% endif %}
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
    select key as entity_id, value as metadata
    from input, lateral json_each(doc, '$.company_sources')
), policy(ordinal, metric, annual, tags) as (
    values
        (0, 'revenue', true, []::varchar[]),
        (1, 'operating_cash_flow', true, ['NetCashProvidedByUsedInOperatingActivities']),
        (2, 'capital_expenditures', true, ['PaymentsToAcquirePropertyPlantAndEquipment', 'PaymentsForAdditionsToPropertyPlantAndEquipment']),
        (3, 'cash', false, ['CashAndCashEquivalentsAtCarryingValue', 'CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents']),
        (4, 'short_term_investments', false, ['ShortTermInvestments', 'MarketableSecuritiesCurrent', 'ShortTermInvestmentsAndMarketableSecuritiesCurrent']),
        (5, 'retained_earnings', false, ['RetainedEarningsAccumulatedDeficit']),
        (6, 'debt_current', false, ['LongTermDebtCurrent', 'CurrentPortionOfLongTermDebt', 'ShortTermBorrowings']),
        (7, 'debt_noncurrent', false, ['LongTermDebtNoncurrent', 'LongTermDebtAndFinanceLeaseObligationsNoncurrent']),
        (8, 'debt_total_fallback', false, ['LongTermDebtAndFinanceLeaseObligations', 'LongTermDebt'])
), source_facts as (
    {% if sec_paths %}
    select filename as path,
        case when json_type(content::json, '$.facts."us-gaap"') = 'OBJECT'
            then json_extract(content::json, '$.facts."us-gaap"')
            else error('Missing SEC US GAAP facts: ' || filename) end as facts
    from read_text([
        {% for path in sec_paths %}'{{ path | replace("'", "''") }}'{{ ',' if not loop.last }}{% endfor %}
    ])
    {% else %}
    select null::varchar as path, null::json as facts where false
    {% endif %}
    union all
    select 'selection', doc->'selection'->'facts'
    from input where coalesce(json_type(doc->'selection'), 'NULL') <> 'NULL'
), requests as (
    select entity_id, metric, annual, metadata->>'path' as path,
        case when metric = 'revenue' then [metadata->>'revenue_tag'] else tags end as tags
    from source_metadata cross join policy
    union all
    select 'selection', 'selection', (doc->'selection'->>'annual')::boolean, 'selection',
        (doc->'selection'->'tags')::varchar[]
    from input where coalesce(json_type(doc->'selection'), 'NULL') <> 'NULL'
), equivalents as (
    select ['RevenueFromContractWithCustomerExcludingAssessedTax', 'Revenues', 'SalesRevenueNet'] as revenue,
        ['PaymentsToAcquirePropertyPlantAndEquipment', 'PaymentsForAdditionsToPropertyPlantAndEquipment',
         'PaymentsToAcquireProductiveAssets'] as capex
), tag_requests as (
    select entity_id, metric, annual, path, (doc->>'prefer_recency')::boolean as prefer_recency,
        case
            when annual and prefer_recency and len(tags) = 1 and list_contains(revenue, tags[1]) then tags || revenue
            when annual and prefer_recency and len(tags) > 0 and list_has_all(capex, tags) then tags || capex
            else tags
        end as expanded
    from requests cross join equivalents cross join input
), tag_priorities as (
    select entity_id, metric, annual, path, prefer_recency, t.tag, t.priority
    from tag_requests, lateral unnest(expanded) with ordinality t(tag, priority)
    qualify row_number() over (partition by entity_id, metric, t.tag order by t.priority) = 1
), candidates as (
    select entity_id, metric, tag, priority, annual, prefer_recency,
        f.key::bigint as ordinal, f.value as record,
        f.value->>'start' as period_start, f.value->>'end' as period_end
    from tag_priorities join source_facts using (path),
        lateral json_each(json_extract(facts, tag), '$.units.USD') f
    where (f.value->>'form') = '10-K' and nullif(f.value->>'end', '') is not null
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
    group by entity_id, metric, tag, priority, prefer_recency
    qualify row_number() over (
        partition by entity_id, metric
        order by case when prefer_recency then max(period_end) end desc,
            case when prefer_recency then count(*) end desc, priority
    ) = 1
), picked as (
    select f.* replace (json_merge_patch(f.record,
        json_object('tag', f.tag, 'unit', 'USD', 'duration_days', f.days)) as record)
    from selected_filings f join winning_tags w using (entity_id, metric, tag, priority)
), annual as (
    select entity_id, period_start, period_end,
        any_value(record) filter (where metric = 'revenue') as revenue,
        any_value(record) filter (where metric = 'operating_cash_flow') as operating_cash_flow,
        any_value(record) filter (where metric = 'capital_expenditures') as capital_expenditures
    from picked where annual group by entity_id, period_start, period_end
), instant as (
    select entity_id, period_end,
        any_value(record) filter (where metric = 'cash') as cash,
        any_value(record) filter (where metric = 'short_term_investments') as short_term_investments,
        any_value(record) filter (where metric = 'retained_earnings') as retained_earnings,
        any_value(record) filter (where metric = 'debt_current') as debt_current,
        any_value(record) filter (where metric = 'debt_noncurrent') as debt_noncurrent,
        any_value(record) filter (where metric = 'debt_total_fallback') as debt_total_reported
    from picked where not annual group by entity_id, period_end
), paired as (
    select a.*, cash, short_term_investments, retained_earnings, debt_current, debt_noncurrent, debt_total_reported,
        (row_number() over (partition by entity_id order by period_end desc, period_start desc) - 1)::integer as year_ordinal
    from annual a join instant using (entity_id, period_end)
    where revenue is not null and operating_cash_flow is not null and capital_expenditures is not null and cash is not null
    qualify year_ordinal < 5
), raw_periods as (
    select e.value as period from input, lateral json_each(doc, '$.periods') e
    union all
    select json_object('entity_id', entity_id, 'year_ordinal', year_ordinal,
        {% for metric in ['cash','short_term_investments','operating_cash_flow','capital_expenditures','debt_current','debt_noncurrent','debt_total_reported'] %}
        '{{ metric }}', {{ metric }}->'val'{{ ',' if not loop.last }}
        {% endfor %}
    ) from paired
), periods as (
    select json_extract_string(period, '$.entity_id') as entity_id,
        (period->>'year_ordinal')::integer as year_ordinal,
        {% for metric in ['cash','short_term_investments','operating_cash_flow','capital_expenditures','debt_current','debt_noncurrent','debt_total_reported'] %}
        case when json_type(period->'{{ metric }}') in ('BIGINT','UBIGINT')
            then (period->'{{ metric }}')::hugeint
            else trunc((period->'{{ metric }}')::double)::hugeint end as {{ metric }}{{ ',' if not loop.last }}
        {% endfor %}
    from raw_periods
), balances as (
    select *,
        cash + coalesce(short_term_investments, 0) as liquid_reserve,
        case when debt_current is not null or debt_noncurrent is not null
            then coalesce(debt_current, 0) + coalesce(debt_noncurrent, 0)
            else debt_total_reported end as total_debt,
        case when debt_current is not null or debt_noncurrent is not null then 'current_plus_noncurrent'
            when debt_total_reported is not null then 'single_reported_total' end as debt_method,
        operating_cash_flow - abs(capital_expenditures) as free_cash_flow
    from periods
), scenarios as (
    select e.key::integer as scenario_ordinal, e.value->>'id' as scenario_id,
        (e.value->>'operating_cash_flow_decline')::double as ocf_decline,
        (e.value->>'capital_expenditure_reduction')::double as capex_reduction
    from input, lateral json_each(doc, '$.scenarios') e
), stress as (
    select entity_id, year_ordinal, scenario_ordinal, scenario_id, liquid_reserve,
        round_even(operating_cash_flow::double * (1 - ocf_decline), 0)::hugeint as stressed_operating_cash_flow_usd,
        round_even(abs(capital_expenditures)::double * (1 - capex_reduction), 0)::hugeint as stressed_capital_expenditures_usd,
        stressed_operating_cash_flow_usd - stressed_capital_expenditures_usd as stressed_free_cash_flow_usd,
        greatest(-stressed_free_cash_flow_usd, 0) as annual_cash_burn_usd,
        liquid_reserve::double / nullif(annual_cash_burn_usd, 0) as liquid_reserve_runway_years
    from balances cross join scenarios
    where year_ordinal = 0
)
select 'scenario' as kind, entity_id, year_ordinal, scenario_ordinal,
    json_object('scenario_id', scenario_id, 'stressed_operating_cash_flow_usd', stressed_operating_cash_flow_usd,
        'stressed_capital_expenditures_usd', stressed_capital_expenditures_usd, 'stressed_free_cash_flow_usd',
        stressed_free_cash_flow_usd, 'annual_cash_burn_usd', annual_cash_burn_usd,
        'liquid_reserve_runway_years', liquid_reserve_runway_years, 'runway_band', case
            when annual_cash_burn_usd = 0 then 'self_funding'
            when liquid_reserve_runway_years >= 5 then 'five_years_plus'
            when liquid_reserve_runway_years >= 2 then 'two_to_five_years'
            else 'under_two_years' end) as record
from stress

union all
select 'tag', s.entity_id, null, p.ordinal, json_object('metric', p.metric, 'tag', w.tag)
from source_metadata s cross join policy p left join winning_tags w
    on w.entity_id = s.entity_id and w.metric = p.metric
union all
select 'tag', entity_id, null, null, json_object('metric', metric, 'tag', tag)
from winning_tags where metric = 'selection'
union all
select 'public_year', p.entity_id, p.year_ordinal, null, json_object(
    'period_start', p.period_start, 'period_end', p.period_end, 'fiscal_year', p.revenue->'fy',
    {% for metric in ['revenue','operating_cash_flow','capital_expenditures','cash','short_term_investments',
                      'retained_earnings','debt_current','debt_noncurrent','debt_total_reported'] %}
    '{{ metric }}', case when p.{{ metric }} is not null then json_object(
        'entity_id', p.entity_id, 'kind', '{{ 'debt_total' if metric == 'debt_total_reported' else metric }}',
        'fact_tag', p.{{ metric }}->'tag', 'unit', p.{{ metric }}->'unit',
        'reported_value', p.{{ metric }}->'val',
        'period_start', p.{{ metric }}->'start', 'period_end', p.{{ metric }}->'end',
        'duration_days', p.{{ metric }}->'duration_days',
        'form', p.{{ metric }}->'form', 'fiscal_year', p.{{ metric }}->'fy',
        'fiscal_period', p.{{ metric }}->'fp', 'filed', p.{{ metric }}->'filed',
        'accession', p.{{ metric }}->'accn',
        'source_url', 'https://www.sec.gov/Archives/edgar/data/' ||
            (s.metadata->>'cik')::bigint || '/' ||
            replace(coalesce(p.{{ metric }}->>'accn', error('Missing SEC accession')), '-', '') ||
            '/' || (p.{{ metric }}->>'accn') || '-index.html',
        'source_api_url', s.metadata->'url', 'source_kind', 'SEC EDGAR Companyfacts / 10-K',
        'retrieved_at', s.metadata->'retrieved_at'
    ) end,
    {% endfor %}
    {% for metric, label in [('liquid_reserve', "'cash + short-term investments when separately reported'"),
                             ('total_debt', 'b.debt_method'),
                             ('free_cash_flow', "'operating cash flow - absolute capital expenditures'")] %}
    '{{ metric }}', case {% if metric == 'total_debt' %}when b.total_debt is not null {% else %}when true {% endif %}then json_object(
        'entity_id', p.entity_id, 'kind', '{{ metric }}', 'reported_value', b.{{ metric }},
        'period_end', p.period_end, 'source_kind', 'derived_from_reported_facts', 'derivation', {{ label }}
    ) end,
    {% endfor %}
    'net_liquidity_usd', b.liquid_reserve - b.total_debt
)
from paired p join balances b using (entity_id, year_ordinal)
join source_metadata s using (entity_id)
union all
select 'selected', entity_id, null, null, json_object('metric', metric, 'annual', annual, 'fact', record)
from picked
where (select coalesce(bool_or((doc->>'return_selected')::boolean), false) from input)
