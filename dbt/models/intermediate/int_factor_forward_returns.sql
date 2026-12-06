{% set max_lag = var('factor_returns_max_lag', 7) | int %}

with input as (
    {% if var('factor_returns_in_memory', false) %}
    select doc from factor_return_input
    {% else %}
    select null::json as doc where false
    {% endif %}
), factors as (
    select f.key::bigint as ordinal, trim(f.value->>'entity_id') as entity_id,
        left(trim(f.value->>'as_of'), 10)::date as as_of,
        (f.value->'value')::double as value, f.value as observation
    from input, lateral json_each(doc, '$.factors') f
    where json_type(f.value->'value') in ('BIGINT', 'UBIGINT', 'DOUBLE')
        and isfinite((f.value->'value')::double)
        and nullif(trim(f.value->>'entity_id'), '') is not null
        and nullif(trim(f.value->>'factor_name'), '') is not null
        and nullif(trim(f.value->>'as_of'), '') is not null
), prices as (
    select trim(p.value->>'entity_id') as entity_id,
        left(trim(p.value->>'date'), 10)::date as price_date,
        (p.value->'close')::double as close
    from input, lateral json_each(doc, '$.prices') p
    where json_type(p.value->'close') in ('BIGINT', 'UBIGINT', 'DOUBLE')
        and isfinite((p.value->'close')::double) and (p.value->'close')::double > 0
        and nullif(trim(p.value->>'entity_id'), '') is not null
        and nullif(trim(p.value->>'date'), '') is not null
    qualify row_number() over (partition by entity_id, price_date order by p.key::bigint) = 1
), starts as (
    select f.*, p.price_date as start_price_date, p.close as start_close
    from factors f asof left join prices p on f.entity_id = p.entity_id and f.as_of <= p.price_date
), horizons as (
    select h.key as horizon, h.value::integer as days
    from input, lateral json_each(doc, '$.horizons') h
), targets as (
    select s.*, h.horizon, s.as_of + h.days as target
    from starts s cross join horizons h
    where start_price_date is not null and date_diff('day', as_of, start_price_date) <= {{ max_lag }}
), matched as (
    select t.*, case when date_diff('day', target, p.price_date) <= {{ max_lag }}
        then p.close / t.start_close - 1.0 end as forward_return
    from targets t asof left join prices p on t.entity_id = p.entity_id and t.target <= p.price_date
), returns as (
    select ordinal, to_json(map(list(horizon order by horizon), list(forward_return order by horizon))) as forward_returns
    from matched group by ordinal
)
select s.ordinal, to_json(map_concat(
    s.observation::map(varchar, json),
    map(['value', 'forward_returns'], [to_json(s.value), coalesce(r.forward_returns, '{}'::json)]),
    case when r.forward_returns is null
        then map(['missing_reason'], [to_json('no_start_price_within_lag'::varchar)])
        else map(['start_price_date'], [to_json(s.start_price_date)])
    end
)) as record
from starts s left join returns r using (ordinal)
