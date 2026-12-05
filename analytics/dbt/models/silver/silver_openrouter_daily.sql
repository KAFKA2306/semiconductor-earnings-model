with by_region as (
    select date as observation_date, 'total' as population, 'all' as entity,
        tokens_total as tokens, usd_total as spend_estimate_usd,
        'https://06.ai/data/openrouter-daily-by-region.csv' as source_url
    from read_csv('{{ var("repo_root") }}/data/canonical/openrouter_daily_by_region.csv',
        header = true, columns = {'date':'DATE', 'tokens_total':'BIGINT', 'tokens_us':'BIGINT',
          'tokens_china':'BIGINT', 'tokens_other':'BIGINT', 'tokens_free':'BIGINT',
          'usd_total':'BIGINT', 'usd_us':'BIGINT', 'usd_china':'BIGINT', 'usd_other':'BIGINT'})
), by_lab as (
    select date as observation_date, 'lab' as population, lab as entity,
        tokens, usd as spend_estimate_usd,
        'https://06.ai/data/openrouter-daily-by-lab.csv' as source_url
    from read_csv('{{ var("repo_root") }}/data/canonical/openrouter_daily_by_lab.csv',
        header = true, columns = {'date':'DATE', 'lab':'VARCHAR', 'based_in':'VARCHAR',
          'tokens':'BIGINT', 'usd':'BIGINT'})
)
select * from by_region
union all
select * from by_lab
