{% set manual_path = var('ai_infrastructure_manual_input', '') %}
{% set regulatory_path = var('ai_infrastructure_regulatory_input', '') %}
{% set export_path = var('ai_infrastructure_view_export', '') %}
{% set export_query %}
copy (
    with outputs as (
        select json_object(
            'schema_version', 'ai-infrastructure-view.v2',
            'comparison_rule', 'Only observations with the same concept_id, unit and compatible period definition may be compared. SEC PaymentsToAcquirePropertyPlantAndEquipment is cash PP&E and is not interchangeable with company-reported total CapEx.',
            'observations', coalesce(list(record order by ordinal) filter (where kind = 'observation'), []),
            'cloud_cash_flow', json_object(
                'rows', coalesce(list(record order by ordinal) filter (where kind = 'cloud_cash_flow_row'), []),
                'totals', coalesce(list(record order by ordinal) filter (where kind = 'cloud_cash_flow_total'), [])
            ),
            'investment_evidence', json_object(
                'bottom_up_earnings', coalesce(list(record order by ordinal) filter (where kind = 'bottom_up_earnings'), []),
                'contracts', coalesce(list(record order by ordinal) filter (where kind = 'contracts'), []),
                'operator_costs', coalesce(list(record order by ordinal) filter (where kind = 'operator_costs'), [])
            )
        ) as publication, first(record) filter (where kind = 'coverage') as coverage
        from {% raw %}{{ this }}{% endraw %}
    )
    select publication, case
        when (coverage->>'company_count')::integer < 10
            or not list_has_all((coverage->'domains')::varchar[], ['compute', 'memory', 'network', 'power'])
        then error(format('coverage incomplete: companies={}, domains=[{}]',
            coverage->>'company_count',
            coalesce(array_to_string(list_transform((coverage->'domains')::varchar[], lambda d: '''' || d || ''''), ', '), '')))
        else coverage end as coverage
    from outputs
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[
    export_query
] if export_path else []) }}

with documents as (
    {% if manual_path and regulatory_path %}
    select 0 as source_ordinal, content::json as document
    from read_text('{{ manual_path | replace("'", "''") }}')
    union all
    select 1, content::json
    from read_text('{{ regulatory_path | replace("'", "''") }}')
    {% else %}
    select null::integer as source_ordinal, null::json as document where false
    {% endif %}
), input as (
    select source_ordinal, entry.id as source_row, entry.value as record
    from documents, lateral json_each(
        case when json_type(document, '$.observations') = 'ARRAY' then document->'observations'
             else error('AI infrastructure input requires an observations array') end
    ) entry
), cash_input as (
    select unnest(entry.value::struct(
        company varchar, accounting_standard varchar, scope varchar, unit varchar,
        period_start date, period_end date, as_of date, operating_cash_flow bigint,
        cash_ppe_purchase bigint, finance_lease_principal bigint, noncash_finance_lease_assets bigint,
        noncash_operating_lease_assets bigint, cash_flow_source_url varchar, lease_recognition_source_url varchar
    ))
    from documents, lateral json_each(
        case when not json_exists(document, '$.cloud_cash_flow') then '[]'::json
             when json_type(document, '$.cloud_cash_flow') = 'ARRAY' then document->'cloud_cash_flow'
             else error('cloud_cash_flow must be an array') end
    ) entry
    where source_ordinal = 0
), cash_validated as (
    select *,
        case
            when count(*) over (partition by company, period_end) > 1 then error('duplicate cloud cash flow quarter')
            when company is null or company not in ('Alphabet', 'Amazon', 'Meta', 'Microsoft')
              or accounting_standard is distinct from 'US GAAP' or scope is distinct from 'consolidated'
              or unit is distinct from 'USD M' or period_start is null or period_end is null
              or period_start <> date_trunc('quarter', period_end)::date
              or period_end <> last_day(period_start + interval 2 month)
              or as_of is null or as_of < period_end
              or operating_cash_flow is null or cash_ppe_purchase is null or cash_ppe_purchase > 0
              or finance_lease_principal > 0 or noncash_finance_lease_assets < 0 or noncash_operating_lease_assets < 0
              or not coalesce(starts_with(cash_flow_source_url, 'https://'), false)
              or ((noncash_finance_lease_assets is not null or noncash_operating_lease_assets is not null)
                  and not coalesce(starts_with(lease_recognition_source_url, 'https://'), false))
            then error('invalid cloud cash flow scope, period, sign or source')
            else operating_cash_flow + cash_ppe_purchase end as cash_purchase_fcf
    from cash_input
), cash_rows as (
    select *, cash_purchase_fcf + finance_lease_principal as after_finance_lease_fcf
    from cash_validated
), cash_totals as (
    select period_start, period_end, count(*) as company_count, sum(operating_cash_flow) as operating_cash_flow,
        sum(cash_ppe_purchase) as cash_ppe_purchase,
        case when count(finance_lease_principal) = count(*) then sum(finance_lease_principal) end as finance_lease_principal,
        sum(cash_purchase_fcf) as cash_purchase_fcf,
        case when count(after_finance_lease_fcf) = count(*) then sum(after_finance_lease_fcf) end as after_finance_lease_fcf
    from cash_rows
    group by period_start, period_end
    having count(*) = 4
), investment_input as (
    select layer, entry.value as record
    from documents
    cross join (values ('contracts'), ('operator_costs')) layers(layer)
    cross join lateral json_each(case
        when not json_exists(document, '$.investment_evidence') then '[]'::json
        when json_type(document->'investment_evidence'->layer) = 'ARRAY'
            then document->'investment_evidence'->layer
        else error('Missing investment evidence array: ' || layer) end) entry
    where source_ordinal = 0
), investment_fields as (
    select layer, record,
        record->>'company' as company, record->>'kind' as kind, record->>'scope' as scope,
        (record->>'as_of')::date as as_of, (record->>'published_on')::date as published_on,
        (record->>'period_start')::date as period_start, (record->>'period_end')::date as period_end,
        (record->>'amount_usd_m')::bigint as amount,
        (record->>'revenue_next_12m_pct')::decimal(7, 3) as recognition_pct,
        (record->>'cash_payment_due_usd_m')::bigint as next_payment,
        (record->>'compute_and_infrastructure_usd_m')::bigint as compute_cost,
        (record->>'personnel_usd_m')::bigint as personnel_cost
    from investment_input
), investment_keys as (
    select *,
        case layer
            when 'contracts' then json_array(company, kind, scope, as_of)
            when 'operator_costs' then json_array(company, scope, period_start, period_end)
        end as grain
    from investment_fields
), investment_rows as (
    select layer, row_number() over (partition by layer order by published_on, grain::varchar) as ordinal,
        case
            when count(*) over (partition by layer, grain::varchar, published_on) <> 1
                then error('Duplicate AI investment evidence at ' || grain::varchar)
            when published_on is null or not coalesce(starts_with(record->>'source_url', 'https://'), false)
                or nullif(trim(record->>'source_locator'), '') is null
                then error('AI investment evidence requires publication date and primary source locator')
            when layer = 'contracts' then case
                when not coalesce(nullif(company, '') is not null and nullif(scope, '') is not null
                    and as_of <= published_on and amount >= 0 and
                    case when kind = 'rpo'
                        then recognition_pct between 0 and 100 and next_payment is null
                            and record->>'payment_window' is null
                        when kind in ('uncommenced_lease', 'purchase_commitment')
                        then recognition_pct is null and
                            ((next_payment is null and record->>'payment_window' is null)
                            or (next_payment between 0 and amount
                                and nullif(record->>'payment_window', '') is not null))
                        when kind = 'credit_guarantee_maximum_exposure'
                        then recognition_pct is null and next_payment is null and record->>'payment_window' is null
                        else false end, false)
                    then error('Invalid AI contract date, scope, or cash vs revenue basis')
                else json_merge_patch(record, json_object('unit', 'USD M', 'value_type',
                    case when kind = 'credit_guarantee_maximum_exposure' then 'disclosed_maximum_exposure'
                         else 'disclosed_commitment' end,
                    'expected_revenue_next_12m_usd_m', (amount * recognition_pct / 100)::decimal(20, 3)))
                end
            else case
                when coalesce(nullif(company, '') is not null and nullif(scope, '') is not null
                    and period_start <= period_end and period_end <= published_on
                    and compute_cost >= 0 and personnel_cost >= 0, false)
                    then json_merge_patch(record, json_object('unit', 'USD M', 'value_type', 'actual',
                        'compute_to_personnel_ratio', round(compute_cost / nullif(personnel_cost, 0), 3)))
                else error('Invalid AI operator cost period or amount') end
        end as record
    from investment_keys
), bottom_up_input as (
    select unnest(entry.value::struct(
        company varchar, scope varchar, scope_type varchar, business_sector varchar, period_basis varchar,
        period_start date, period_end date, prior_start date, prior_end date, published_on date, unit varchar,
        revenue_usd_m decimal(24,3), prior_revenue_usd_m decimal(24,3),
        operating_income_usd_m decimal(24,3), prior_operating_income_usd_m decimal(24,3),
        source_url varchar, source_locator varchar, context_note varchar
    ))
    from documents, lateral json_each(case
        when not json_exists(document, '$.investment_evidence.bottom_up_earnings') then '[]'::json
        when json_type(document, '$.investment_evidence.bottom_up_earnings') = 'ARRAY'
            then document->'investment_evidence'->'bottom_up_earnings'
        else error('bottom_up_earnings must be an array') end) entry
    where source_ordinal = 0
), bottom_up as (
    select * replace (coalesce(business_sector, 'cloud') as business_sector,
        coalesce(period_basis, 'calendar_quarter') as period_basis),
        revenue_usd_m - prior_revenue_usd_m as revenue_delta_usd_m,
        operating_income_usd_m - prior_operating_income_usd_m as operating_income_delta_usd_m,
        round(100.0 * operating_income_usd_m / nullif(revenue_usd_m, 0), 2) as operating_margin_pct,
        round(100.0 * prior_operating_income_usd_m / nullif(prior_revenue_usd_m, 0), 2) as prior_operating_margin_pct,
        'not_disclosed_in_source' as ai_only_operating_income_status
    from bottom_up_input
    qualify case when count(*) over (partition by company, scope, period_end) = 1
        and coalesce(nullif(trim(company), '') is not null and nullif(trim(scope), '') is not null
            and scope_type in ('reportable_segment', 'product_or_service', 'consolidated') and unit = 'USD M'
            and coalesce(business_sector, 'cloud') in ('cloud', 'semiconductor', 'healthcare')
            and case coalesce(period_basis, 'calendar_quarter')
                when 'calendar_quarter' then period_start = date_trunc('quarter', period_end)::date
                    and period_end = last_day(period_start + interval 2 month)
                    and prior_start = (period_start - interval 1 year)::date
                    and prior_end = (period_end - interval 1 year)::date
                when 'issuer_fiscal_quarter' then date_diff('day', period_start, period_end) between 80 and 100
                    and date_diff('day', prior_start, prior_end) between 80 and 100
                    and date_diff('day', prior_end, period_end) between 350 and 380
                    and date_diff('day', prior_start, period_start) between 350 and 380
                    and abs(date_diff('day', period_start, period_end)
                        - date_diff('day', prior_start, prior_end)) <= 7
                else false end
            and published_on >= period_end and revenue_usd_m > 0 and prior_revenue_usd_m > 0
            and (operating_income_usd_m is null) = (prior_operating_income_usd_m is null)
            and starts_with(source_url, 'https://www.sec.gov/Archives/edgar/data/')
            and nullif(trim(source_locator), '') is not null, false)
        then true else error('invalid bottom-up earnings scope, quarter, source or duplicate') end
), observations as (
    select record, source_ordinal, source_row,
        record->>'entity' as company, record->>'period_end' as period_end,
        record->>'concept_id' as concept, record->>'value_type' as value_type,
        case when json_type(record, '$.id') = 'VARCHAR' then record->>'id' end as id,
        case
            when record->>'sec_concept' = 'PaymentsToAcquirePropertyPlantAndEquipment'
                and concept is distinct from 'cash_paid_for_property_plant_equipment'
                then id || ': SEC cash PP&E must not use a total-capex concept'
            when concept = 'capital_expenditures' and record->>'source_tier' = 'primary_regulatory'
                then id || ': primary regulatory cash-flow fact cannot be total CapEx'
        end as issue,
        case concept
            when 'data_center_compute_revenue' then 'compute'
            when 'data_center_networking_revenue' then 'network'
            when 'data_center_ssd_revenue' then 'memory'
            when 'energy_capacity_added' then 'power'
            when 'capital_expenditures' then 'capital_investment'
            when 'cash_paid_for_property_plant_equipment' then 'capital_investment'
            else 'other' end as domain
    from input
), domains as (
    select domain, count(*) as observations from observations group by domain
), coverage as (
    select case
        when count(id) <> count(*) then error('AI infrastructure observation id is missing or not a string')
        when count(distinct id) <> count(*) then error('duplicate AI infrastructure observation id')
        when count(issue) > 0 then error(first(issue order by source_ordinal, source_row) filter (where issue is not null))
        else json_object(
        'observation_count', count(*),
        'company_count', count(distinct company),
        'companies', coalesce(list(distinct company order by company), []),
        'period_start', min(period_end),
        'period_end', max(period_end),
        'actual_count', count(*) filter (where value_type = 'actual'),
        'guidance_count', count(*) filter (where value_type = 'company_guidance'),
        'domains', (select coalesce(list(domain order by domain), []) from domains),
        'domain_counts', (select coalesce(to_json(map(list(domain order by domain), list(observations order by domain))),
            '{}'::json) from domains)
    ) end as record
    from observations
)
select 'observation' as kind, row_number() over (order by period_end, company, concept, id) as ordinal, record
from observations
union all
select 'coverage', 0, record from coverage
union all
select 'cloud_cash_flow_row', row_number() over (order by cash_rows.period_end, cash_rows.company), to_json(cash_rows)
from cash_rows
union all
select 'cloud_cash_flow_total', row_number() over (order by cash_totals.period_end), to_json(cash_totals)
from cash_totals
union all
select layer, ordinal, record from investment_rows
union all
select 'bottom_up_earnings', row_number() over (order by period_end desc, company, scope), to_json(bottom_up)
from bottom_up
