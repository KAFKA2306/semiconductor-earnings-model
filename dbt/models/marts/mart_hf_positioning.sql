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
), paired as (
    select n.*, g.value_pct as paired_gross_pct,
        g.source_url as paired_gross_source_url, g.source_tier as paired_gross_source_tier,
        g.raw_sha256 as paired_gross_raw_sha256, g.published_date as paired_gross_published_date,
        case when g.value_pct is not null then greatest(n.published_date, g.published_date) end as long_short_known_date,
        case when g.value_pct < abs(n.value_pct) then error('gross leverage below absolute net leverage')
            else (g.value_pct + n.value_pct) / 2 end as long_leverage_pct,
        (g.value_pct - n.value_pct) / 2 as short_leverage_pct,
        (g.reported_wow_pp + n.reported_wow_pp) / 2 as long_reported_wow_pp,
        (g.reported_wow_pp - n.reported_wow_pp) / 2 as short_reported_wow_pp
    from known n
    left join known g on n.metric = 'net_leverage' and g.metric = 'gross_leverage'
        and n.source_id = g.source_id and n.entity = g.entity
        and n.period_end = g.period_end and n.period_precision = g.period_precision
), history as (
    select *, lag(value_pct) over series as previous_value_pct,
        lag(period_end) over series as previous_period_end,
        lag(source_url) over series as previous_source_url,
        lag(long_leverage_pct) over series as previous_long_leverage_pct,
        lag(short_leverage_pct) over series as previous_short_leverage_pct
    from paired
    window series as (partition by source_id, entity, metric, period_precision order by period_end)
)
select *, value_pct - previous_value_pct as change_pp,
    date_diff('day', previous_period_end, period_end) as elapsed_days,
    long_leverage_pct - previous_long_leverage_pct as long_change_pp,
    short_leverage_pct - previous_short_leverage_pct as short_change_pp,
    source_tier = 'primary' and raw_sha256 is not null as has_primary_receipt
from history
