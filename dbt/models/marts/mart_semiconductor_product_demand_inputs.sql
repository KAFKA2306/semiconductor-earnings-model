{% set primary_segment_path = var('repo_root') ~ '/data/financial_db/primary_segment_disclosures.json' %}
{% set registry_path = var('repo_root') ~ '/data/registry/entities.json' %}
{% set semiconductor_registry_path = var('repo_root') ~ '/data/primary/semiconductor_entities.json' %}
{% set micron_revenue_path = var('repo_root') ~ '/data/financial_db/micron_business_unit_revenue_fy2026.json' %}
{% set micron_margin_path = var('repo_root') ~ '/data/financial_db/micron_business_unit_operating_margin_fy2026.json' %}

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
), source_issuers as (
    select issuer.value->>'id' as source_entity_id,
        upper(issuer.value->>'ticker') as ticker
    from read_text('{{ semiconductor_registry_path | replace("'", "''") }}') source,
        lateral json_each(source.content::json, '$.entities') issuer
), demand_types as (
    select * from (values ('ai'), ('non_ai')) as demand_group(kind)
), product_metrics as (
    select * from (values
        ('volume', 'reported_quantity'),
        ('asp', 'reported_currency_per_unit'),
        ('revenue', 'reported_currency'),
        ('gross_margin', 'ratio'),
        ('operating_margin', 'ratio'),
        ('capex', 'reported_currency'),
        ('fcf', 'reported_currency')
    ) as metric(metric_id, expected_unit_type)
), source_micron_segment_facts as (
    select 'revenue' as metric_id, observation.value as record
    from read_text('{{ micron_revenue_path | replace("'", "''") }}') source,
        lateral json_each(source.content::json, '$.observations') observation
    union all
    select 'operating_margin' as metric_id, observation.value as record
    from read_text('{{ micron_margin_path | replace("'", "''") }}') source,
        lateral json_each(source.content::json, '$.observations') observation
), source_primary_segment_facts as (
    select observation.value as record
    from read_text('{{ primary_segment_path | replace("'", "''") }}') source,
        lateral json_each(source.content::json, '$.observations') observation
), normalized_segment_facts as (
    select
        'US:' || issuer.ticker as entity_id,
        fact.metric_id,
        fact.record->>'segment' as product_or_segment,
        try_cast(fact.record->>'value' as decimal(38, 8)) as metric_value,
        fact.record->>'unit' as unit,
        case when fact.metric_id in ('revenue', 'capex', 'fcf')
              and fact.record->>'unit' in ('USD', 'EUR', 'JPY', 'KRW', 'TWD', 'HKD')
            then fact.record->>'unit' end as currency,
        try_cast(fact.record->>'period_end' as date) as period_end,
        try_cast(fact.record->>'as_of' as date) as as_of_date,
        fact.record->>'source_url' as source_url,
        null::date as period_start, null::varchar as source_form, null::varchar as source_sha256,
        null::varchar as source_locator, null::varchar as record_id, null::varchar as source_tag
    from source_micron_segment_facts fact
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
        fact.record->>'source_url' as source_url,
        try_cast(fact.record->>'period_start' as date) as period_start,
        fact.record->>'source_form' as source_form, fact.record->>'source_sha256' as source_sha256,
        fact.record->>'source_locator' as source_locator, fact.record->>'record_id' as record_id,
        fact.record->>'source_tag' as source_tag
    from source_primary_segment_facts fact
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
        fact.source_url,
        null::date as period_start, null::varchar as source_form, null::varchar as source_sha256,
        null::varchar as source_locator, null::varchar as record_id, null::varchar as source_tag
    from {{ ref('stg_earnings_ledger__statement_facts') }} fact
    left join source_issuers issuer on issuer.source_entity_id = fact.company_id
    where fact.statement = 'market_revenue'
      and fact.concept <> 'consolidated_revenue'
      and fact."end" = fact.current_end
      and fact.value is not null
      and nullif(trim(fact.currency), '') is not null
      and coalesce(nullif(trim(fact.entity_id), ''), 'US:' || issuer.ticker) is not null
), latest_segment_facts as (
    select *
    from normalized_segment_facts
    qualify row_number() over (
        partition by entity_id, metric_id, product_or_segment
        order by as_of_date desc, period_end desc, source_url desc
    ) = 1
), company_financial_facts as (
    select entity_id, 'revenue' as metric_id, latest_annual_revenue as metric_value,
        unit, currency, period_end, as_of_date, source_url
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
    select
        scope.universe_id,
        scope.scope_ordinal,
        scope.entity_id,
        scope.value_chain_stage,
        scope.classification_basis,
        coalesce(entity.record->>'company_name', entity.record->>'name') as company_name,
        demand_types.kind as demand_type,
        null::varchar as product_or_segment,
        product_metrics.metric_id,
        product_metrics.expected_unit_type,
        null::decimal(38, 8) as metric_value,
        null::varchar as unit,
        null::varchar as currency,
        null::date as period_start,
        null::date as period_end,
        null::date as as_of_date,
        null::varchar as source_url,
        case when exists (select 1 from latest_segment_facts seg where seg.entity_id = scope.entity_id)
            then 'segment_disclosed_ai_mix_unseparated'
            else 'undisclosed_in_primary' end::varchar as demand_classification_status,
        'undisclosed_in_primary'::varchar as disclosure_status
    from scope
    join entities entity on entity.record->>'id' = scope.entity_id
    cross join demand_types
    cross join product_metrics
), disclosed_segment_rows as (
    select
        scope.universe_id,
        scope.scope_ordinal,
        scope.entity_id,
        scope.value_chain_stage,
        scope.classification_basis,
        coalesce(entity.record->>'company_name', entity.record->>'name') as company_name,
        'not_disclosed'::varchar as demand_type,
        fact.product_or_segment,
        fact.metric_id,
        case when fact.metric_id in ('gross_margin', 'operating_margin') then 'ratio'
            when fact.metric_id = 'volume' then 'reported_quantity'
            when fact.metric_id = 'asp' then 'reported_currency_per_unit'
            else 'reported_currency' end as expected_unit_type,
        fact.metric_value,
        fact.unit,
        fact.currency,
        fact.period_start,
        fact.period_end,
        fact.as_of_date,
        fact.source_url, fact.source_form, fact.source_sha256, fact.source_locator, fact.record_id, fact.source_tag,
        'segment'::varchar as scope, 'actual'::varchar as value_type,
        'ai_non_ai_attribution_not_supported_by_disclosed_segment'::varchar as demand_classification_status,
        'covered'::varchar as disclosure_status
    from scope
    join entities entity on entity.record->>'id' = scope.entity_id
    join latest_segment_facts fact on fact.entity_id = scope.entity_id
), disclosed_segment_absences as (
    select scope.universe_id, scope.scope_ordinal, scope.entity_id, scope.value_chain_stage,
        scope.classification_basis, coalesce(entity.record->>'company_name', entity.record->>'name') as company_name,
        'not_disclosed'::varchar as demand_type, fact.record->>'segment' as product_or_segment,
        fact.record->>'metric_id' as metric_id, 'reported_currency'::varchar as expected_unit_type,
        null::decimal(38, 8) as metric_value, fact.record->>'unit' as unit,
        fact.record->>'currency' as currency, try_cast(fact.record->>'period_start' as date) as period_start,
        try_cast(fact.record->>'period_end' as date) as period_end,
        try_cast(fact.record->>'as_of' as date) as as_of_date,
        fact.record->>'source_url' as source_url, fact.record->>'source_form' as source_form,
        fact.record->>'source_sha256' as source_sha256, fact.record->>'source_locator' as source_locator,
        fact.record->>'record_id' as record_id, fact.record->>'null_reason' as null_reason,
        'segment'::varchar as scope, null::varchar as value_type,
        'ai_non_ai_attribution_not_supported_by_disclosed_segment'::varchar as demand_classification_status,
        fact.record->>'disclosure_status' as disclosure_status
    from scope join entities entity on entity.record->>'id' = scope.entity_id
    join source_primary_segment_facts fact on fact.record->>'entity_id' = scope.entity_id
    where json_type(fact.record, '$.value') = 'NULL'
      and fact.record->>'disclosure_status' in ('not_disclosed', 'not_calculable')
      and nullif(fact.record->>'null_reason', '') is not null
      and nullif(fact.record->>'segment', '') is not null
      and fact.record->>'source_url' like 'https://www.sec.gov/%'
      and regexp_full_match(fact.record->>'source_sha256', '[a-f0-9]{64}')
), company_wide_rows as (
    select
        scope.universe_id,
        scope.scope_ordinal,
        scope.entity_id,
        scope.value_chain_stage,
        scope.classification_basis,
        coalesce(entity.record->>'company_name', entity.record->>'name') as company_name,
        'not_disclosed'::varchar as demand_type,
        null::varchar as product_or_segment,
        fact.metric_id,
        'reported_currency'::varchar as expected_unit_type,
        fact.metric_value,
        fact.unit,
        fact.currency,
        null::date as period_start,
        fact.period_end,
        fact.as_of_date,
        fact.source_url,
        'ai_non_ai_attribution_not_supported_by_company_wide_fact'::varchar as demand_classification_status,
        'covered'::varchar as disclosure_status
    from scope
    join entities entity on entity.record->>'id' = scope.entity_id
    join company_financial_facts fact using (entity_id)
)
select * from research_rows
union all by name
select * from disclosed_segment_rows
union all by name
select * from disclosed_segment_absences
union all by name
select * from company_wide_rows
