with raw as (
    select *
    from read_csv('{{ var("repo_root") }}/data/canonical/vercel_model_daily_text_shares.csv',
        header = true, columns = {'date':'DATE', 'model':'VARCHAR', 'metric':'VARCHAR', 'share_pct':'DECIMAL(9,4)'})
), input_errors as (
    select date, model, metric
    from raw
    group by date, model, metric
    having count(*) <> 1 or date is null or model is null or metric not in ('spend', 'tokens', 'requests')
        or metric is null or count(share_pct) <> 1 or min(share_pct) < 0 or max(share_pct) > 100
)
select date as observation_date, model, metric, share_pct
from raw
where case when exists (select 1 from input_errors)
    then error('Vercel model daily input: duplicate key, missing field, or invalid share')
    else true end
