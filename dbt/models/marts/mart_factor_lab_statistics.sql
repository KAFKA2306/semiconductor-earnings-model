{% set path = var('factor_statistics_input', '') %}
{% set output = var('factor_statistics_export', '') %}
{{ config(post_hook=[
    "copy (select kind, record from {{ this }} order by kind, factor_name, item_order, ordinal) to '"
      ~ (output | replace("'", "''")) ~ "' (format json, array true)"
] if output else []) }}

with input as materialized (
    {% if var('factor_statistics_in_memory', false) %}
    select doc from factor_statistics_input
    {% elif path %}
    select content::json as doc from read_text('{{ path | replace("'", "''") }}')
    {% else %}
    select '{}'::json as doc
    {% endif %}
), factor_rows as materialized (
    select key::bigint as ordinal, value->>'factor_name' as factor_name,
        left(value->>'as_of', 10) as day,
        case when json_type(value->'value') in ('BIGINT', 'UBIGINT', 'DOUBLE') then try_cast(value->>'value' as double) end as x,
        value->'forward_returns' as returns, value as observation
    from json_each((select doc from input), '$.rows')
), horizons as materialized (
    select key::bigint as item_order, json_extract_string(value, '$') as horizon
    from json_each((select doc from input), '$.horizons')
), factors as (
    select distinct factor_name from factor_rows where coalesce(factor_name, '') <> ''
), normalized as (
    select ordinal, factor_name, day, observation, coalesce((x - favg(x) over section) /
        nullif(stddev_pop(x) over section, 0), 0) as zscore
    from factor_rows where x is not null and isfinite(x) and coalesce(factor_name, '') <> ''
    window section as (partition by factor_name, day order by ordinal rows between unbounded preceding and unbounded following)
), matched as (
    select fr.ordinal, fr.factor_name, fr.day, fr.x, h.horizon,
        case when json_type(fr.returns->h.horizon) in ('BIGINT', 'UBIGINT', 'DOUBLE') then try_cast(fr.returns->>h.horizon as double) end as y,
        count(*) over (partition by fr.factor_name, h.horizon, fr.day) as sample_count
    from factor_rows fr cross join horizons h
    where fr.x is not null and isfinite(fr.x) and y is not null and isfinite(y)
), ranked as (
    select *,
        rank() over (partition by factor_name, horizon, day order by x)::double
            + (count(*) over (partition by factor_name, horizon, day, x) - 1) / 2.0 as rx,
        rank() over (partition by factor_name, horizon, day order by y)::double
            + (count(*) over (partition by factor_name, horizon, day, y) - 1) / 2.0 as ry,
        rank() over (partition by factor_name, horizon order by x)::double
            + (count(*) over (partition by factor_name, horizon, x) - 1) / 2.0 as pooled_rx,
        rank() over (partition by factor_name, horizon order by y)::double
            + (count(*) over (partition by factor_name, horizon, y) - 1) / 2.0 as pooled_ry,
        least({{ var('factor_statistics_bins', 5) }}, sample_count) as bins_used,
        row_number() over (partition by factor_name, horizon, day order by x, ordinal) as position
    from matched where sample_count >= {{ var('factor_statistics_min_cross_section', 3) }}
), sections as (
    select factor_name, horizon, day, count(*) as sample_size,
        case when min(x) <> max(x) and min(y) <> max(y) then corr(x, y order by ordinal) end as ic,
        (count(*) * sum(rx * ry) - sum(rx) * sum(ry)) /
        nullif(sqrt((count(*) * sum(rx * rx) - sum(rx) * sum(rx)) *
            (count(*) * sum(ry * ry) - sum(ry) * sum(ry))), 0) as rank_ic
    from ranked group by factor_name, horizon, day
), section_stats as (
    select factor_name, horizon, count(*) as cross_section_count,
        list(json_object('as_of', day, 'sample_size', sample_size, 'ic', ic, 'rank_ic', rank_ic) order by day) as cross_sections,
        favg(rank_ic order by day) as rank_ic_mean, stddev_samp(rank_ic order by day) as rank_ic_std,
        count(rank_ic) as measured, count(*) filter (where rank_ic > 0) / nullif(count(rank_ic), 0) as positive_ratio
    from sections group by factor_name, horizon
), pooled as (
    select factor_name, horizon, count(*) as sample_size,
        case when min(x) <> max(x) and min(y) <> max(y) then corr(x, y order by ordinal) end as pooled_ic,
        (count(*) * sum(pooled_rx * pooled_ry) - sum(pooled_rx) * sum(pooled_ry)) /
        nullif(sqrt((count(*) * sum(pooled_rx * pooled_rx) - sum(pooled_rx) * sum(pooled_rx)) *
            (count(*) * sum(pooled_ry * pooled_ry) - sum(pooled_ry) * sum(pooled_ry))), 0) as pooled_rank_ic
    from ranked group by factor_name, horizon
), buckets as (
    select factor_name, horizon, case when bins_used >= 2 then
        1 + ((position - 1) * bins_used) // sample_count else error('bins must be >= 2') end as bucket,
        favg(y order by day, ordinal) as mean_return
    from ranked group by factor_name, horizon, bucket
), bucket_ranks as (
    select *, rank() over (partition by factor_name, horizon order by mean_return)::double
        + (count(*) over (partition by factor_name, horizon, mean_return) - 1) / 2.0 as return_rank
    from buckets
), bucket_stats as (
    select factor_name, horizon, to_json(map(list(bucket order by bucket), list(mean_return order by bucket))) as quantiles,
        arg_max(mean_return, bucket) - arg_min(mean_return, bucket) as top_minus_bottom,
        (count(*) * sum(bucket * return_rank) - sum(bucket) * sum(return_rank)) /
        nullif(sqrt((count(*) * sum(bucket * bucket) - sum(bucket) * sum(bucket)) *
            (count(*) * sum(return_rank * return_rank) - sum(return_rank) * sum(return_rank))), 0) as monotonicity
    from bucket_ranks group by factor_name, horizon
)
select 'normalized' as kind, factor_name, day as item_order, ordinal,
    json_object(
        'entity_id', observation->'entity_id', 'factor_name', observation->'factor_name', 'as_of', day,
        'known_at', observation->'known_at', 'age_days', observation->'age_days',
        'unit', observation->'unit', 'source_type', observation->'source_type',
        'raw_value', observation->'value', 'zscore', zscore,
        'forward_returns', coalesce(observation->'forward_returns', '{}'::json),
        'evidence_ids', coalesce(observation->'evidence_ids', '[]'::json)
    ) as record
from normalized
union all
select 'test', factor_name, lpad(item_order::varchar, 10, '0'), 0::bigint,
    json_object('factor_name', factor_name, 'horizon', horizon, 'sample_size', coalesce(p.sample_size, 0),
        'cross_section_count', coalesce(s.cross_section_count, 0), 'pooled_ic', p.pooled_ic,
        'pooled_rank_ic', p.pooled_rank_ic, 'rank_ic_mean', s.rank_ic_mean, 'rank_ic_std', s.rank_ic_std,
        'rank_ic_ir', s.rank_ic_mean / nullif(s.rank_ic_std, 0),
        'rank_ic_tstat', s.rank_ic_mean / nullif(s.rank_ic_std / sqrt(s.measured), 0),
        'rank_ic_positive_ratio', s.positive_ratio, 'quantile_mean_returns', coalesce(b.quantiles, '{}'::json),
        'quantile_monotonicity', b.monotonicity, 'top_minus_bottom', b.top_minus_bottom,
        'cross_sections', coalesce(to_json(s.cross_sections), '[]'::json))
from factors cross join horizons
left join pooled p using (factor_name, horizon)
left join section_stats s using (factor_name, horizon)
left join bucket_stats b using (factor_name, horizon)
union all
select 'audit', '', '', 0::bigint,
    json_object(
        'attached_row_count', count(*),
        'factor_count', case when (select count(*) from horizons) = 0 then 0 else (select count(*) from factors) end,
        'test_count', (select count(*) from factors) * (select count(*) from horizons),
        'rows_without_start_price', count(*) filter (where (observation->>'missing_reason') = 'no_start_price_within_lag'),
        'rows_with_any_forward_return', count(*) filter (where exists (
            select 1 from json_each(returns) where type <> 'NULL'
        ))
    )
from factor_rows
