{{ config(materialized='table') }}

with captured as (
    select date as observation_date, model_permaslug as model_id, variant, model as source_model_id,
        lab, prompt_tokens, completion_tokens, cached_tokens, reasoning_tokens, snapshot as collected_on
    from read_parquet('{{ var("repo_root") }}/data/canonical/openrouter_model_activity/*.parquet')
), input_errors as (
    select observation_date, model_id, variant
    from captured
    group by observation_date, model_id, variant
    having count(*) <> 1 or observation_date is null or model_id is null or variant is null
        or count(collected_on) <> 1 or min(collected_on) <= observation_date
        or min(prompt_tokens) < 0 or min(completion_tokens) < 0
        or min(cached_tokens) < 0 or min(reasoning_tokens) < 0
)
select observation_date, 'openrouter_public_model_activity' as scope, model_id, variant, source_model_id,
    lab, series.metric, series.tokens as value, 'token' as unit, collected_on,
    'https://routerflow.vercel.app/docs/data.html#openrouter_model_daily' as source_url
from captured
cross join lateral (
    values ('prompt_tokens', prompt_tokens), ('completion_tokens', completion_tokens),
        ('cached_tokens', cached_tokens), ('reasoning_tokens', reasoning_tokens)
) as series(metric, tokens)
where case when exists (select 1 from input_errors)
    then error('OpenRouter daily model activity: duplicate key, invalid date or negative count')
    else true end
