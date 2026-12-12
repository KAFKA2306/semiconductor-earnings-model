-- Research scope is a user-selected list (#336), not a verified current index basket.
-- Unresolved identities stay visible; exact canonical IDs only, no fuzzy ticker/name joins.
with requested(research_key, research_role) as (
    values
        ('US:NVDA', 'compute'),
        ('US:AMD', 'compute'),
        ('US:INTC', 'compute'),
        ('US:ARM', 'compute'),
        ('US:AVGO', 'connectivity'),
        ('US:QCOM', 'connectivity'),
        ('US:MRVL', 'connectivity'),
        ('US:ALAB', 'connectivity'),
        ('US:COHR', 'connectivity'),
        ('US:CRDO', 'connectivity'),
        ('US:MTSI', 'connectivity'),
        ('US:MU', 'memory'),
        ('JP:285A', 'memory'),
        ('US:SNDK', 'memory'),
        ('sk-hynix', 'memory'),
        ('samsung-electronics', 'memory'),
        ('US:TXN', 'analog_embedded'),
        ('US:ADI', 'analog_embedded'),
        ('US:NXPI', 'analog_embedded'),
        ('US:MPWR', 'analog_embedded'),
        ('US:MCHP', 'analog_embedded'),
        ('US:ON', 'analog_embedded'),
        ('US:LSCC', 'analog_embedded'),
        ('US:SITM', 'analog_embedded'),
        ('Infineon', 'analog_embedded'),
        ('STMicroelectronics', 'analog_embedded'),
        ('US:TSM', 'foundry'),
        ('US:GFS', 'foundry'),
        ('US:TSEM', 'foundry'),
        ('SMIC', 'foundry'),
        ('US:ASML', 'equipment'),
        ('US:KLAC', 'equipment'),
        ('US:AMAT', 'equipment'),
        ('US:LRCX', 'equipment'),
        ('US:TER', 'equipment'),
        ('JP:8035', 'equipment'),
        ('JP:6857', 'equipment'),
        ('JP:6146', 'equipment'),
        ('JP:7735', 'equipment'),
        ('JP:6920', 'equipment'),
        ('ASM International', 'equipment'),
        ('US:Q', 'materials'),
        ('US:ENTG', 'materials'),
        ('JP:4063', 'materials'),
        ('JP:3436', 'materials'),
        ('ASE', 'packaging'),
        ('Amkor', 'packaging'),
        ('US:SNPS', 'eda'),
        ('US:CDNS', 'eda'),
        ('MediaTek', 'compute')
), registry as (
    select coalesce(nullif(e.value->>'entity_id', ''), e.value->>'id') as entity_id,
        e.value as issuer
    from read_text('{{ var("repo_root") | replace("'", "''") }}/data/registry/entities.json'),
        lateral json_each(content::json, '$.entities') e
), historical_sox as (
    select r.entity_id, m.value as membership
    from registry r, lateral json_each(r.issuer, '$.index_membership') m
    where m.value->>'index_name' = 'SOX'
    qualify row_number() over (partition by r.entity_id
        order by m.value->>'as_of_date' desc nulls last, m.key::bigint desc) = 1
), scope as (
    select research_key, research_role, true as requested
    from requested
    union all
    select entity_id, null, false
    from historical_sox h
    where not exists (select 1 from requested q where q.research_key = h.entity_id)
), order_coverage as (
    select entity_id, count(*) as reported_order_observations,
        max(period_end) as latest_order_period,
        list(distinct source_url order by source_url) as order_source_urls
    from {{ ref('stg_infrastructure_ledger__orders_backlog') }}
    where basis = 'reported' and value is not null
      and metric in ('new_orders', 'equipment_backlog', 'capex_commitment')
      and nullif(trim(source_url), '') is not null
      and nullif(trim(source_doc_id), '') is not null
    group by entity_id
)
select s.research_key, s.research_role, s.requested,
    r.entity_id, r.issuer->>'company_name' as company_name,
    r.issuer->>'role' as registered_role,
    case when r.entity_id is null then 'registry_identity_unresolved'
         else 'registered' end as identity_status,
    h.membership->>'as_of_date' as historical_sox_as_of,
    h.membership->>'source_url' as historical_sox_source_url,
    h.membership->>'verification_status' as historical_sox_verification,
    'not_verified' as current_sox_membership_status,
    v.latest_annual_period_end, v.latest_annual_revenue, v.latest_annual_revenue_unit,
    v.latest_annual_source_url,
    v.latest_quarter_period_end, v.latest_quarter_revenue, v.latest_quarter_revenue_unit,
    v.latest_quarter_source_url,
    c.project_count, c.capacity_project_count, c.source_document_count as capex_source_document_count,
    c.latest_announcement_date as latest_capex_announcement_date,
    o.reported_order_observations, o.latest_order_period, o.order_source_urls,
    case when r.entity_id is null then 'identity_unresolved'
         when v.latest_annual_revenue is null and v.latest_quarter_revenue is null then 'not_in_verified_sec_revenue_mart'
         else 'observed' end as sec_revenue_coverage,
    case when r.entity_id is null then 'identity_unresolved'
         when c.entity_id is null then 'not_in_capex_mart' else 'observed' end as capex_coverage,
    case when r.entity_id is null then 'identity_unresolved'
         when o.entity_id is null then 'not_in_reported_order_ledger' else 'observed' end as orders_coverage
from scope s
left join registry r on r.entity_id = s.research_key
left join historical_sox h on h.entity_id = r.entity_id
left join {{ ref('mart_company_revenue_latest') }} v on v.entity_id = r.entity_id
left join {{ ref('mart_capex_company_coverage') }} c on c.entity_id = r.entity_id
left join order_coverage o on o.entity_id = r.entity_id
