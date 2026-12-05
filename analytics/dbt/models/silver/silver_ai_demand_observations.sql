select
    scope,
    entity,
    metric,
    unit,
    basis,
    cast(period_start as date) as period_start,
    cast(period_end as date) as period_end,
    cast(value as decimal(38, 4)) as value,
    source_url
from read_ndjson('{{ var("repo_root") }}/data/canonical/ai_demand_observations.jsonl')
where scope is not null
    and entity is not null
    and metric is not null
    and unit is not null
    and basis is not null
    and source_url like 'https://%'
    and cast(period_end as date) >= cast(period_start as date)
