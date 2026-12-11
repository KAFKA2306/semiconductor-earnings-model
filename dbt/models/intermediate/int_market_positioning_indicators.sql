with candidates as (
{% if var('market_positioning_in_memory', false) %}
    select (j.value->>'ordinal')::bigint as ordinal, j.value->>'entity' as entity, j.value->>'metric' as metric,
        j.value->>'day' as day, (j.value->>'value')::double as value
    from market_positioning_input, lateral json_each(doc) as j
{% else %}
    select null::varchar as entity, null::varchar as metric, null::varchar as day,
        null::double as value, null::bigint as ordinal where false
{% endif %}
), input as (
    select candidates.* replace (
        {% if var('market_positioning_in_memory', false) %}s.source_order as ordinal, {% endif %}
        coalesce(
        try_strptime(day, ['%Y-%m-%d', '%Y%m%d', '%Y/%m/%d'])::date::varchar,
        error('unsupported date: ' || day)) as day)
    from candidates
    {% if var('market_positioning_in_memory', false) %}
    join market_source_selection s using (ordinal)
    {% endif %}
    where value is not null and ((entity like 'JPX:%' and metric in ('margin_long_balance_shares', 'margin_short_balance_shares',
            'trading_volume_shares', 'close_price'))
       or (entity = 'KR:equity_market' and metric in ('credit_financing_total_won', 'investor_deposits_won',
            'forced_liquidation_amount_won'))
       or (entity = 'WORLD:semiconductors' and metric = 'monthly_sales_usd_bn_3mma'))
), longs as (
    select *, lag(value) over series as previous, row_number() over series as row_order
    from input where entity like 'JPX:%' and metric = 'margin_long_balance_shares'
    window series as (partition by entity order by day, value, ordinal)
), shorts as (
    select entity, day, max(value) as value
    from input where entity like 'JPX:%' and metric = 'margin_short_balance_shares'
    group by entity, day
), volume_window as (
    select l.*, v.volume_values, v.volume_mean
    from longs l
    left join lateral (
        select list(value order by day, value, ordinal) as volume_values,
            fsum(value order by day, value, ordinal) / count(*) as volume_mean
        from (
            select day, value, ordinal from input
            where entity = l.entity and metric = 'trading_volume_shares' and day <= l.day
            order by day desc, value desc, ordinal desc limit 20
        ) as sample_values
    ) v on true
), closes as (
    select *, first_value(value) over y as base, row_number() over y as row_order
    from input where entity like 'JPX:%' and metric = 'close_price'
    window y as (partition by entity, left(day, 4) order by day, value, ordinal)
), balances as (
    select entity, metric, day, max(value) as value
    from input where entity = 'KR:equity_market' and metric in ('investor_deposits_won', 'credit_financing_total_won')
    group by entity, metric, day
), credit as (
    select *, max(value) over (order by day rows between 59 preceding and current row) as peak
    from balances where metric = 'credit_financing_total_won'
), liquidations as (
    select *,
        list(value) over w as sample_values, (fsum(value) over w) / (count(*) over w) as trailing_mean
    from input where entity = 'KR:equity_market' and metric = 'forced_liquidation_amount_won'
    window w as (order by day, value, ordinal rows between 4 preceding and current row)
), sales as (
    select *, lag(value) over w as previous, lag(day) over w as previous_day, row_number() over w as row_order
    from input where entity = 'WORLD:semiconductors' and metric = 'monthly_sales_usd_bn_3mma'
    window w as (order by day, value, ordinal)
), indicators as (
select 1 as series_order, 1 as metric_order, l.row_order, l.entity, 'margin_buy_to_sell_ratio' as metric,
    l.day, l.value / s.value as value, 'ratio' as unit, 'weekly' as frequency,
    'derived://jquants_v2_margin_interest' as source_url, json_object('long', l.value, 'short', s.value) as evidence
from longs l join shorts s using (entity, day) where s.value > 0
union all
select 1, 2, row_order, entity, 'margin_long_wow_pct', day, (value / previous - 1) * 100,
    'percent', 'weekly', 'derived://jquants_v2_margin_interest', json_object('current', value, 'previous', previous)
from longs where previous <> 0
union all
select 1, 3, row_order, entity, 'margin_long_to_20_observation_volume_days', day, value / volume_mean,
    'trading_days', 'weekly', 'derived://jquants_v2', json_object('long', value, 'volume_hash', volume_values)
from volume_window where volume_mean > 0
union all
select 1, 4, row_order, entity, 'calendar_year_close_index_base100', day, value / base * 100,
    'index', 'daily', 'derived://jquants_v2_daily_bars', json_object('year', left(day, 4), 'close_hash', value, 'base_hash', base)
from closes where base > 0
union all
select 2, 1, 0, c.entity, 'credit_to_investor_deposits_ratio', c.day, c.value / d.value,
    'ratio', 'daily', 'derived://data_go_kr_kofia', json_object('credit', c.value, 'deposits', d.value)
from credit c join balances d using (entity, day) where d.metric = 'investor_deposits_won' and d.value > 0
union all
select 3, 1, 0, entity, 'credit_drawdown_from_60_observation_peak_pct', day, (1 - value / peak) * 100,
    'percent', 'daily', 'derived://data_go_kr_kofia', json_object('value', value, 'peak', peak)
from credit where peak > 0
union all
select 4, 1, row_number() over (order by day, value, ordinal), entity, 'forced_liquidation_5_observation_average_won',
    day, trailing_mean, 'KRW', 'daily', 'derived://data_go_kr_kofia', json_object('window', sample_values)
from liquidations
union all
select 5, 1, row_order, entity, 'monthly_sales_mom_pct', day, (value / previous - 1) * 100,
    'percent', 'monthly', 'derived://sia_wsts_monthly_sales', json_object('current', value, 'previous', previous)
from sales where previous <> 0 and date_diff('month', previous_day::date, day::date) = 1
)
{% if var('market_positioning_in_memory', false) %}
select coalesce(to_json(list(x order by series_order, entity,
    case when metric_order = 4 then 1 else 0 end, day, row_order, metric_order)), '[]'::json) as rows
from (
    select series_order, metric_order, row_order, day, entity,
        struct_pack(entity := entity, metric := metric, day := day, value := value,
            unit := unit, frequency := frequency, source_url := source_url, evidence := evidence) as x
    from indicators
) ordered
{% else %}
select * from indicators
{% endif %}
