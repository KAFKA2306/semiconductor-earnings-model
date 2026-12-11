{% set path = var('market_publication_input', '') %}
{% set output = var('market_publication_export', '') %}
{% set publication %}
copy (
    select count(*) as observation_count,
        coalesce(list(record order by entity, metric, observed_date, source_id), []) as observations,
        coalesce(to_json(map_from_entries(
            list(struct_pack(key := series, value := record)) filter (where is_latest)
        )), '{}'::json) as latest
    from {% raw %}{{ this }}{% endraw %}
) to '{{ output | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[publication] if output else []) }}

with incoming as (
{% if var('market_merge_source', false) %}
    select (j.value->>'ordinal')::bigint as ordinal, j.value->>'entity' as entity,
        j.value->>'metric' as metric, j.value->>'observed_date' as observed_date,
        j.value->>'source_id' as source_id
    from market_positioning_input, lateral json_each(doc) as j
{% elif path %}
    select ordinal::bigint as ordinal, record->>'entity' as entity, record->>'metric' as metric,
        record->>'observed_date' as observed_date, record->>'source_id' as source_id, record
    from read_text('{{ path | replace("'", "''") }}'),
        lateral json_each(
            {% if var('market_publication_snapshot', false) %}
            case when json_type(content::json, '$.observations') = 'ARRAY'
                then json_extract(content::json, '$.observations')
                else error('market positioning snapshot is missing its observations array') end
            {% else %}
            content::json
            {% endif %}
        ) as j(ordinal, record)
    where case when starts_with(record->>'source_id', 'jquants_v2_')
      then error('J-Quants source rows cannot enter market positioning publication')
      when json_exists(record, '$.entity') and json_exists(record, '$.metric')
        and json_exists(record, '$.observed_date') and json_exists(record, '$.source_id')
      then true else error('market positioning observation is missing a publication key') end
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
{% if var('market_merge_source', false) %}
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
select *, row_number() over (
    partition by series order by observed_date desc, entity, metric, source_id, ordinal
) = 1 as is_latest
from merged as m
where m.series <> 'WORLD:semiconductors::monthly_sales_mom_pct'
    or exists (
        select 1 from sia_sales as c
        join sia_sales as p on p.day = c.day - interval '1 month'
        where c.day = try_cast(m.observed_date as date) and p.value <> 0
          and abs(try_cast(m.record->>'value' as double) - (c.value / p.value - 1) * 100) < 0.00000001
    )
{% endif %}
