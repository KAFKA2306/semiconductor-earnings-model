{{ config(materialized='view') }}

with catalog as (
    select *, count(*) over (partition by model_name) as name_matches
    from read_csv('{{ var("repo_root") }}/data/canonical/vercel_model_catalog_2026-12-05.csv',
        header = true, columns = {'catalog_date':'DATE', 'model_id':'VARCHAR', 'model_name':'VARCHAR'})
), november as (
    select model, model_days, source_days, full_month_daily_mean_pct,
        full_month_daily_share_floor_pct, full_month_daily_share_ceiling_pct
    from {{ ref('mart_vercel_model_monthly_share') }}
    where scope = 'vercel_gateway_all' and metric = 'spend_share' and month = date '2026-11-01'
)
select catalog_date, model_id, model_name, date '2026-11-01' as coverage_month,
    case when name_matches > 1 then 'ambiguous_name'
         when november.model is null then 'not_named'
         when model_days < source_days then 'partially_named'
         else 'named_all_days' end as coverage_status,
    model_days, source_days, full_month_daily_mean_pct,
    full_month_daily_share_floor_pct, full_month_daily_share_ceiling_pct,
    'https://ai-gateway.vercel.sh/v1/models' as catalog_source_url
from catalog left join november on catalog.model_name = november.model and name_matches = 1
