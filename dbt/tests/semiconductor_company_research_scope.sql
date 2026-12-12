-- A missing target must not disappear merely because its issuer or financials are absent.
select count(*) as requested_count
from {{ ref('mart_semiconductor_company_research_coverage') }}
where requested
having count(*) <> 50
