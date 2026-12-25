-- A displayed number needs a unit, USD revenue is shown in 100万米ドル, and nothing is verified without its own source.
select row_id, 'number_without_unit' as issue
from {{ ref('mart_sandisk_investment_policy') }}
where value_number is not null and unit_label is null
union all
select row_id, 'usd_revenue_not_in_million'
from {{ ref('mart_sandisk_investment_policy') }}
where metric = 'revenue' and value_type = 'actual' and unit_label <> '100万米ドル'
union all
select row_id, 'verified_without_source'
from {{ ref('mart_sandisk_investment_policy') }}
where verified and (source_url is null or value_type = 'source')
union all
select row_id, 'approximation_not_flagged'
from {{ ref('mart_sandisk_investment_policy') }}
where row_id in ('gross_margin', 'operating_margin', 'operating_expense', 'adjusted_fcf_margin') and not approx
