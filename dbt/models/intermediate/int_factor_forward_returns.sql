{% set max_lag = var('factor_returns_max_lag', 7) | int %}

with input as materialized (
    {% if var('factor_returns_in_memory', false) %}
    select doc from factor_return_input
    {% else %}
    select null::json as doc where false
    {% endif %}
), factors_raw as materialized (
    select f.key::bigint as ordinal, trim(f.value->>'entity_id') as entity_id,
        left(trim(f.value->>'as_of'), 10)::date as as_of,
        (f.value->'value')::double as value, f.value as observation
    from json_each((select doc from input), '$.factors') f
    where json_type(f.value->'value') in ('BIGINT', 'UBIGINT', 'DOUBLE')
        and isfinite((f.value->'value')::double)
        and nullif(trim(f.value->>'entity_id'), '') is not null
        and nullif(trim(f.value->>'factor_name'), '') is not null
        and nullif(trim(f.value->>'as_of'), '') is not null
), factors as (
    select ordinal, entity_id, as_of, value
    from factors_raw
), prices as materialized (
    select trim(p.value->>'entity_id') as entity_id,
        left(trim(p.value->>'date'), 10)::date as price_date,
        (p.value->'close')::double as close
    from json_each((select doc from input), '$.prices') p
    where json_type(p.value->'close') in ('BIGINT', 'UBIGINT', 'DOUBLE')
        and isfinite((p.value->'close')::double) and (p.value->'close')::double > 0
        and nullif(trim(p.value->>'entity_id'), '') is not null
        and nullif(trim(p.value->>'date'), '') is not null
    qualify row_number() over (partition by entity_id, price_date order by p.key::bigint) = 1
), starts as materialized (
    select f.ordinal, f.entity_id, f.as_of, f.value,
        p.price_date as start_price_date, p.close as start_close
    from factors f asof left join prices p on f.entity_id = p.entity_id and f.as_of <= p.price_date
), horizons as (
    select h.key as horizon, h.value::integer as days
    from json_each((select doc from input), '$.horizons') h
), targets as (
    select s.ordinal, s.entity_id, s.start_close, h.horizon, s.as_of + h.days as target
    from starts s cross join horizons h
    where s.start_price_date is not null and date_diff('day', s.as_of, s.start_price_date) <= {{ max_lag }}
), matched as (
    select t.ordinal, t.horizon,
        case when date_diff('day', t.target, p.price_date) <= {{ max_lag }}
            then p.close / t.start_close - 1.0 end as forward_return
    from targets t asof left join prices p on t.entity_id = p.entity_id and t.target <= p.price_date
), returns as (
    select ordinal, to_json(map(list(horizon order by horizon), list(forward_return order by horizon))) as forward_returns
    from matched group by ordinal
)
select s.ordinal, to_json(map_concat(
    m.observation::map(varchar, json),
    map(['value', 'forward_returns'], [to_json(s.value), coalesce(r.forward_returns, '{}'::json)]),
    case when r.forward_returns is null
        then map(['missing_reason'], [to_json('no_start_price_within_lag'::varchar)])
        else map(['start_price_date'], [to_json(s.start_price_date)])
    end
)) as record
from starts s
join factors_raw m using (ordinal)
left join returns r using (ordinal)
