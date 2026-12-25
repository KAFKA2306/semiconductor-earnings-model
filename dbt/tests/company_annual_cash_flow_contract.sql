-- One row per issuer, and a covered/short verdict needs both hashed source values.
select entity_id, 'duplicate_issuer' as issue
from {{ ref('mart_company_annual_cash_flow') }}
group by entity_id
having count(*) > 1
union all
select entity_id, 'verdict_without_provenance'
from {{ ref('mart_company_annual_cash_flow') }}
where status in ('covered', 'short')
  and (not ocf_hashed or not capex_hashed or ocf_source_url is null or capex_source_url is null)
