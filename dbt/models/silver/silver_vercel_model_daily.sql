with raw as (
    select *, 'text' as modality,
        'https://vercel.com/api/ai/leaderboard-export?dataset=models&modality=text' as source_url
    from read_csv('{{ var("repo_root") }}/data/canonical/vercel_model_daily_text_shares.csv',
        header = true, columns = {'date':'DATE', 'model':'VARCHAR', 'metric':'VARCHAR', 'share_pct':'DECIMAL(9,4)'})
    union all
    select date, model, metric, share_pct, 'all' as modality,
        'https://routerflow.vercel.app/docs/data.html#vercel_leaderboard_daily' as source_url
    from read_csv('{{ var("repo_root") }}/data/canonical/vercel_model_daily_all_shares/*.csv',
        header = true, columns = {'date':'DATE', 'model':'VARCHAR', 'metric':'VARCHAR', 'share_pct':'DECIMAL(9,4)', 'snapshot':'DATE'})
    where snapshot > date
), input_errors as (
    select date, model, metric, modality
    from raw
    group by date, model, metric, modality
    having count(*) <> 1 or date is null or model is null or metric not in ('spend', 'tokens', 'requests')
        or metric is null or count(share_pct) <> 1 or min(share_pct) < 0 or max(share_pct) > 100
)
select date as observation_date, model, metric, share_pct, modality, source_url
from raw
where case when exists (select 1 from input_errors)
    then error('Vercel model daily input: duplicate key, missing field, or invalid share')
    else true end
