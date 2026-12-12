{% set path = var('hf_positioning_private_csv', '') %}
{% set cutoff = var('hf_positioning_as_of', '') %}
{{ config(enabled=path != '', materialized='view') }}

with observations as (
    select * from read_csv('{{ path | replace("'", "''") }}', header=true, columns={
        'source_id': 'varchar', 'entity': 'varchar', 'metric': 'varchar',
        'period_end': 'date', 'period_precision': 'varchar', 'published_date': 'date',
        'value_pct': 'double', 'reported_wow_pp': 'double', 'reported_percentile_1y': 'double',
        'source_tier': 'varchar', 'source_url': 'varchar', 'raw_sha256': 'varchar'
    })
    where case when source_id is null or entity is null or metric is null or period_end is null
        or published_date is null or published_date < period_end
        or value_pct is null or not isfinite(value_pct)
        or coalesce(period_precision, '') not in ('day', 'week', 'month')
        or coalesce(source_tier, '') not in ('primary', 'secondary')
        or not coalesce(starts_with(source_url, 'https://'), false)
        or (source_tier = 'primary' and not coalesce(regexp_full_match(raw_sha256, '[a-fA-F0-9]{64}'), false))
        or (reported_percentile_1y is not null and not (reported_percentile_1y between 0 and 100))
        then error('invalid HF positioning observation') else true end
), known as (
    select * from observations
    where published_date <= {% if cutoff %}'{{ cutoff | replace("'", "''") }}'::date{% else %}current_date{% endif %}
    qualify row_number() over (
        partition by source_id, entity, metric, period_end, period_precision
        order by published_date desc, source_tier, source_url
    ) = 1
), history as (
    select *, lag(value_pct) over series as previous_value_pct,
        lag(period_end) over series as previous_period_end,
        lag(source_url) over series as previous_source_url
    from known
    window series as (partition by source_id, entity, metric, period_precision order by period_end)
)
select *, value_pct - previous_value_pct as change_pp,
    date_diff('day', previous_period_end, period_end) as elapsed_days,
    source_tier = 'primary' and raw_sha256 is not null as has_primary_receipt
from history
