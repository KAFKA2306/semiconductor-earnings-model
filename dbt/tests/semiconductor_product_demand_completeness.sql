{% set repo = var('repo_root') %}
with demand as (
    select * from {{ ref('mart_semiconductor_product_demand_inputs') }}
), source_issuers as (
    select issuer.value->>'id' as source_entity_id, upper(issuer.value->>'ticker') as ticker
    from read_text('{{ repo }}/data/primary/semiconductor_entities.json') source,
        lateral json_each(source.content::json, '$.entities') issuer
), source_facts as (
    select 'revenue' as metric_id, observation.value as record
    from read_text('{{ repo }}/data/financial_db/micron_business_unit_revenue_fy2026.json') source,
        lateral json_each(source.content::json, '$.observations') observation
    union all
    select 'operating_margin' as metric_id, observation.value as record
    from read_text('{{ repo }}/data/financial_db/micron_business_unit_operating_margin_fy2026.json') source,
        lateral json_each(source.content::json, '$.observations') observation
), primary_facts as (
    select observation.value as record
    from read_text('{{ repo }}/data/financial_db/primary_segment_disclosures.json') source,
        lateral json_each(source.content::json, '$.observations') observation
), expected_facts as (
    select * from (
        select
            'US:' || issuer.ticker as entity_id,
            fact.metric_id,
            fact.record->>'segment' as product_or_segment,
            try_cast(fact.record->>'value' as decimal(38, 8)) as metric_value,
            fact.record->>'unit' as unit,
            case when fact.metric_id = 'revenue' then fact.record->>'unit' end as currency,
            try_cast(fact.record->>'period_end' as date) as period_end,
            try_cast(fact.record->>'as_of' as date) as as_of_date,
            fact.record->>'source_url' as source_url
        from source_facts fact
        join source_issuers issuer on issuer.source_entity_id = fact.record->>'entity_id'
        where fact.record->>'value_type' = 'actual'
          and fact.record->>'source_tier' = 'primary_company'
          and fact.record->>'source_name' = 'Micron Technology, Inc.'
          and (fact.record->>'source_url' like 'https://investors.micron.com/%'
            or fact.record->>'source_url' like 'https://micron.gcs-web.com/%')
          and nullif(trim(fact.record->>'segment'), '') is not null
          and nullif(trim(fact.record->>'unit'), '') is not null
          and try_cast(fact.record->>'value' as decimal(38, 8)) is not null
        union all
        select
            fact.record->>'entity_id' as entity_id,
            fact.record->>'metric_id' as metric_id,
            fact.record->>'segment' as product_or_segment,
            try_cast(fact.record->>'value' as decimal(38, 8)) as metric_value,
            fact.record->>'unit' as unit,
            fact.record->>'currency' as currency,
            try_cast(fact.record->>'period_end' as date) as period_end,
            try_cast(fact.record->>'as_of' as date) as as_of_date,
            fact.record->>'source_url' as source_url
        from primary_facts fact
        where nullif(trim(fact.record->>'entity_id'), '') is not null
          and nullif(trim(fact.record->>'segment'), '') is not null
          and nullif(trim(fact.record->>'unit'), '') is not null
          and try_cast(fact.record->>'value' as decimal(38, 8)) is not null
          and fact.record->>'source_url' like 'https://%'
        union all
        select
            coalesce(nullif(trim(fact.entity_id), ''), 'US:' || issuer.ticker) as entity_id,
            'revenue' as metric_id,
            case fact.concept
                when 'data_center' then 'Data Center'
                when 'hyperscale' then 'Hyperscale'
                when 'acie' then 'AI Clouds and Industrial Enterprise'
                when 'edge_computing' then 'Edge Computing'
                else fact.concept
            end as product_or_segment,
            cast(fact.value as decimal(38, 8)) * case lower(coalesce(fact.source_unit, 'unit'))
                when 'million' then 1000000
                when 'thousand' then 1000
                else 1
            end as metric_value,
            fact.currency as unit,
            fact.currency as currency,
            fact."end" as period_end,
            fact.source_date as as_of_date,
            fact.source_url
        from {{ ref('stg_earnings_ledger__statement_facts') }} fact
        left join source_issuers issuer on issuer.source_entity_id = fact.company_id
        where fact.statement = 'market_revenue'
          and fact.concept <> 'consolidated_revenue'
          and fact."end" = fact.current_end
          and fact.value is not null
          and nullif(trim(fact.currency), '') is not null
          and coalesce(nullif(trim(fact.entity_id), ''), 'US:' || issuer.ticker) is not null
    ) combined
    qualify row_number() over (
        partition by entity_id, metric_id, product_or_segment
        order by as_of_date desc, period_end desc, source_url desc
    ) = 1
), segment_facts as (
    select * from demand
    where demand_type = 'not_disclosed' and product_or_segment is not null and disclosure_status = 'covered'
), company_wide_facts as (
    select * from demand
    where demand_type = 'not_disclosed' and product_or_segment is null and disclosure_status = 'covered'
), expected_company_facts as (
    select entity_id, 'revenue' as metric_id, latest_annual_revenue as metric_value, unit, currency,
        period_end, as_of_date, source_url
    from {{ ref('mart_semiconductor_company_research_coverage') }}
    where latest_annual_revenue is not null
    union all
    select entity_id, 'capex', annual_capex, annual_capex_unit, annual_capex_currency,
        annual_capex_period_end, annual_capex_as_of_date, annual_capex_source_url
    from {{ ref('mart_semiconductor_company_research_coverage') }}
    where annual_capex is not null
    union all
    select entity_id, 'fcf', annual_fcf, annual_fcf_unit, annual_fcf_currency,
        annual_fcf_period_end, annual_fcf_as_of_date, annual_fcf_source_url
    from {{ ref('mart_semiconductor_company_research_coverage') }}
    where annual_fcf is not null
), research_rows as (
    select * from demand where demand_type in ('ai', 'non_ai')
), violations as (
    select 'research_scope_must_have_700_ai_non_ai_metric_rows' as issue
    where (select count(*) from research_rows) <> 700
    union all
    select 'each_company_must_have_all_ai_non_ai_and_metric_combinations'
    where exists (
        select entity_id from research_rows group by entity_id
        having count(*) <> 14 or count(distinct demand_type) <> 2 or count(distinct metric_id) <> 7
    )
    union all
    select 'every_supported_metric_must_exist_for_all_50_companies_and_two_demand_types'
    where exists (
        select metric_id from research_rows group by metric_id
        having count(*) <> 100 or count(distinct entity_id) <> 50 or count(distinct demand_type) <> 2
    )
    union all
    select 'product_metric_taxonomy_must_be_explicit_and_complete'
    where (select count(distinct metric_id) from research_rows) <> 7
       or exists (select 1 from research_rows where metric_id not in
           ('volume','asp','revenue','gross_margin','operating_margin','capex','fcf'))
       or exists (select 1 from research_rows where expected_unit_type not in
           ('reported_quantity','reported_currency_per_unit','reported_currency','ratio'))
    union all
    select 'ai_non_ai_source_pending_rows_must_not_publish_zero_placeholders'
    where exists (
        select 1 from research_rows
        where disclosure_status <> 'undisclosed_in_primary'
           or metric_value is not null or unit is not null or currency is not null
           or period_start is not null or period_end is not null
           or as_of_date is not null or source_url is not null
    )
    union all
    select 'official_segment_facts_must_populate_the_segment_level_mart'
    where (select count(*) from segment_facts) = 0
       or (select count(*) from segment_facts) <> (select count(*) from expected_facts)
       or (select count(*) from segment_facts where disclosure_status = 'covered') <> (select count(*) from expected_facts)
       or (select count(distinct entity_id) from segment_facts where disclosure_status = 'covered') < 9
    union all
    select 'official_segment_facts_must_match_the_latest_company_source_values'
    where exists (
        select 1 from expected_facts expected
        left join segment_facts actual
          on actual.entity_id = expected.entity_id
         and actual.metric_id = expected.metric_id
         and actual.product_or_segment = expected.product_or_segment
         and actual.metric_value = expected.metric_value
         and actual.unit = expected.unit
         and actual.currency is not distinct from expected.currency
         and actual.period_end = expected.period_end
         and actual.as_of_date = expected.as_of_date
         and actual.source_url = expected.source_url
        where actual.entity_id is null
    )
    union all
    select 'disclosed_segment_values_require_source_period_and_currency_or_ratio_units'
    where exists (
        select 1 from segment_facts
        where disclosure_status <> 'covered'
           or scope <> 'segment' or value_type <> 'actual'
           or demand_classification_status <> 'ai_non_ai_attribution_not_supported_by_disclosed_segment'
           or metric_value is null or nullif(unit, '') is null
           or period_end is null or as_of_date is null or source_url is null
           or (expected_unit_type = 'reported_currency' and (currency is null or currency <> unit))
           or (expected_unit_type = 'ratio' and currency is not null)
    )
    union all
    select 'ai_and_non_ai_demand_must_not_be_inferred_from_unmatched_segments'
    where exists (select 1 from demand where demand_type in ('ai','non_ai') and product_or_segment is not null)
    union all
    select 'micron_segment_capex_and_invested_cash_must_remain_explicitly_unavailable'
    where (select count(*) from demand where entity_id = 'US:MU' and period_end = '2026-12-03'
        and metric_id in ('capex', 'post_investment_cash') and metric_value is null
        and nullif(null_reason, '') is not null and length(source_sha256) = 64
        and scope = 'segment' and value_type is null
        and disclosure_status in ('not_disclosed', 'not_calculable')) <> 8
    union all
    select 'company_wide_financial_facts_must_match_coverage_without_product_attribution'
    where (select count(*) from company_wide_facts) <> (select count(*) from expected_company_facts)
       or exists (
          select 1 from expected_company_facts expected
          left join company_wide_facts actual
            on actual.entity_id = expected.entity_id and actual.metric_id = expected.metric_id
           and actual.metric_value = expected.metric_value and actual.unit = expected.unit
           and actual.currency is not distinct from expected.currency and actual.period_end = expected.period_end
           and actual.as_of_date = expected.as_of_date and actual.source_url = expected.source_url
           and actual.demand_classification_status = 'ai_non_ai_attribution_not_supported_by_company_wide_fact'
          where actual.entity_id is null
       )
)
select issue from violations
