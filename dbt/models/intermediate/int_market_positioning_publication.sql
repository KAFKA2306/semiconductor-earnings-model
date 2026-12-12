{% set path = var('market_publication_input', '') %}
{% set output = var('market_publication_export', '') %}
{% set snapshot = path and var('market_publication_snapshot', false) %}
{% set market_payload %}
    select count(*) as observation_count,
        coalesce(list(record order by entity, metric, observed_date, source_id), []) as observations,
        coalesce(to_json(map_from_entries(
            list(struct_pack(key := series, value := record)) filter (where is_latest)
        )), '{}'::json) as latest
{% endset %}
{% set publication %}
copy (
{% if snapshot %}
    select * from {% raw %}{{ this }}{% endraw %}
{% else %}
    {{ market_payload }} from {% raw %}{{ this }}{% endraw %}
{% endif %}
) to '{{ output | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[publication] if output else []) }}

with
{% if snapshot %}
document as materialized (
    select content::json as doc from read_text('{{ path | replace("'", "''") }}')
),
{% endif %}
incoming as (
{% if var('market_positioning_in_memory', false) %}
    select (j.value->>'ordinal')::bigint as ordinal, j.value->>'entity' as entity,
        j.value->>'metric' as metric, j.value->>'observed_date' as observed_date,
        j.value->>'source_id' as source_id
    from market_positioning_input, lateral json_each(doc) as j
{% elif path %}
    select ordinal::bigint as ordinal, record->>'entity' as entity, record->>'metric' as metric,
        record->>'observed_date' as observed_date, record->>'source_id' as source_id, record
    from {% if snapshot %}document{% else %}read_text('{{ path | replace("'", "''") }}'){% endif %},
        lateral json_each(
            {% if snapshot %}
            case when json_type(doc, '$.observations') = 'ARRAY'
                then json_extract(doc, '$.observations')
                else error('market positioning snapshot is missing its observations array') end
            {% else %}
            content::json
            {% endif %}
        ) as j(ordinal, record)
    where case when starts_with(record->>'source_id', 'jquants_v2_')
      then error('J-Quants source rows cannot enter market positioning publication')
      when json_exists(record, '$.entity') and json_exists(record, '$.metric')
        and json_exists(record, '$.observed_date') and json_exists(record, '$.source_id')
      then case when not json_exists(record, '$.weekly_release') then true
        when coalesce(
            record->>'source_id' = 'frb_h10_usdjpy'
            and record->>'metric' = 'usd_jpy_ny_noon'
            and record->>'unit' = 'JPY_per_USD'
            and try_cast(record->>'$.weekly_release.date' as date) > try_cast(record->>'observed_date' as date)
            and record->>'$.weekly_release.source_url' =
                'https://www.federalreserve.gov/releases/h10/' ||
                strftime(try_cast(record->>'$.weekly_release.date' as date), '%Y%m%d') || '/'
            and try_cast(record->>'$.weekly_release.rate_as_published' as decimal(16, 6)) = try_cast(record->>'value' as decimal(16, 6)),
            false
        ) then true else error('H.10 dated-release evidence is inconsistent with the observation') end
      else error('market positioning observation is missing a publication key') end
{% else %}
    select null::bigint as ordinal, null::varchar as entity, null::varchar as metric,
        null::varchar as observed_date, null::varchar as source_id, null::json as record where false
{% endif %}
), merged as (
    select *, entity || '::' || metric as series
    from incoming
    qualify row_number() over (
        partition by entity, metric, observed_date, source_id order by ordinal desc
    ) = 1
)
{% if var('market_positioning_in_memory', false) %}
{% set first_new = var('market_first_new_ordinal', none) %}
select ordinal, row_number() over (order by entity, metric, observed_date, source_id) as source_order,
    count(*) filter (where source_id = 'sia_wsts_monthly_sales'
        and ordinal >= {{ 'null' if first_new is none else first_new | int }}) over () as new_sia_count
from merged
{% else %}
, sia_sales as (
    select try_cast(observed_date as date) as day, try_cast(record->>'value' as double) as value
    from merged
    where entity = 'WORLD:semiconductors' and metric = 'monthly_sales_usd_bn_3mma'
      and source_id = 'sia_wsts_monthly_sales'
)
, treasury_yields as (
    select *, try_cast(record->>'value' as decimal(16, 6)) as yield_pct
    from merged
    where entity = 'US:treasury' and source_id = 'investor2_us_treasury_10y'
        and metric in ('treasury_10y_nominal_yield_pct', 'treasury_10y_real_yield_pct')
        and record->>'frequency' = 'daily' and record->>'unit' = 'percent' and record->>'quality' = 'reported'
        and record->>'source_url' is not null and record->>'raw_sha256' is not null
        and try_cast(record->>'fetched_at' as timestamptz) is not null
        and try_cast(observed_date as date) is not null
        and yield_pct is not null
), ten_year_inflation_compensation as (
    select n.ordinal, n.entity, 'treasury_10y_nominal_real_spread_pp' as metric, n.observed_date,
        'derived_market_positioning' as source_id, n.entity || '::' || 'treasury_10y_nominal_real_spread_pp' as series,
        json_object('schema_version', '1.0.0', 'entity', n.entity, 'metric', 'treasury_10y_nominal_real_spread_pp',
            'source_id', 'derived_market_positioning', 'observed_date', n.observed_date, 'value', n.yield_pct - r.yield_pct,
            'unit', 'percentage_points', 'frequency', 'daily', 'quality', 'derived',
            'fetched_at', case when (n.record->>'fetched_at')::timestamptz >= (r.record->>'fetched_at')::timestamptz
                then n.record->>'fetched_at' else r.record->>'fetched_at' end,
            'source_url', 'https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics',
            'canonical_source_url', n.record->>'canonical_source_url',
            'canonical_snapshot_sha256', n.record->>'canonical_snapshot_sha256',
            'reference_time', n.record->>'reference_time', 'reference_timezone', n.record->>'reference_timezone',
            'reference_time_precision', n.record->>'reference_time_precision',
            'raw_sha256', sha256((n.record->>'raw_sha256') || ':' || (r.record->>'raw_sha256')),
            'inputs', json_array(json_object('metric', n.metric, 'value', n.yield_pct,
                'source_url', n.record->>'source_url', 'raw_sha256', n.record->>'raw_sha256'),
                json_object('metric', r.metric, 'value', r.yield_pct,
                'source_url', r.record->>'source_url', 'raw_sha256', r.record->>'raw_sha256'))) as record
    from treasury_yields n join treasury_yields r using (observed_date)
    where n.metric = 'treasury_10y_nominal_yield_pct' and r.metric = 'treasury_10y_real_yield_pct'
        and n.record->>'canonical_snapshot_sha256' = r.record->>'canonical_snapshot_sha256'
        and n.record->>'reference_time' = r.record->>'reference_time'
        and n.record->>'reference_timezone' = r.record->>'reference_timezone'
), publishable as (
select * from merged as m
where not (m.series = 'US:treasury::treasury_10y_nominal_real_spread_pp'
    and m.source_id = 'derived_market_positioning')
    and (m.series <> 'WORLD:semiconductors::monthly_sales_mom_pct' or exists (
        select 1 from sia_sales as c
        join sia_sales as p on p.day = c.day - interval '1 month'
        where c.day = try_cast(m.observed_date as date) and p.value <> 0
          and abs(try_cast(m.record->>'value' as double) - (c.value / p.value - 1) * 100) < 0.00000001
    ))
union all by name
select * from ten_year_inflation_compensation
), ranked as (
select *, row_number() over (
    partition by series order by observed_date desc, entity, metric, source_id, ordinal
) = 1 as is_latest
from publishable
)
{% if snapshot %}
select
    case when list_count(list_filter(json_keys(doc), lambda key: key = 'schema_version')) = 1
        then doc->'schema_version' else error('market positioning snapshot requires one schema_version') end as schema_version,
    case when list_count(list_filter(json_keys(doc), lambda key: key = 'generated_at')) = 1
        then doc->'generated_at' else error('market positioning snapshot requires one generated_at') end as generated_at,
    payload.*
from document cross join ({{ market_payload }} from ranked) payload
{% else %}
select * from ranked
{% endif %}
{% endif %}
