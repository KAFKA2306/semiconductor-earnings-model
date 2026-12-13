select *
from {{ ref('int_verified_sec_financial_actuals') }}
where fiscal_period = 'FY'
  and duration_days between 300 and 450
qualify row_number() over (
    partition by entity_id, metric
    order by period_end desc, filed_date desc, accession_number desc
) = 1
