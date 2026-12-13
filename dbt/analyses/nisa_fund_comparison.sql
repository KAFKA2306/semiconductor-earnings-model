{# Local analysis only: never ingest a personal projection or fund-price series into the public archive. #}
{% set nav_input = var('nisa_private_nav_csv', '') %}
{% set scenario_input = var('nisa_private_scenario_csv', '') %}
with nav as (
    {% if nav_input %}
    select fund_id, nav_date, adjusted_nav_jpy, source_url
    from read_csv('{{ nav_input | replace("'", "''") }}', header=true,
        columns={'fund_id':'VARCHAR','isin':'VARCHAR','nav_date':'DATE','nav_jpy':'DOUBLE',
                 'adjusted_nav_jpy':'DOUBLE','distribution_jpy':'DOUBLE','source_url':'VARCHAR'})
    {% else %}
    select null::varchar fund_id, null::date nav_date, null::double adjusted_nav_jpy,
        null::varchar source_url where false
    {% endif %}
), allocations(portfolio_id, fund_id, weight) as (
    values ('sox','sox',1.0), ('jp50','jp50',1.0), ('topix','topix',1.0),
        ('ndx','ndx',1.0), ('acwi','acwi',1.0), ('sp500','sp500',1.0), ('vym','vym',1.0),
        ('jp50_sox','jp50',0.5), ('jp50_sox','sox',0.5),
        ('ndx_sox','ndx',0.5), ('ndx_sox','sox',0.5)
), common_dates as (
    select nav_date from nav
    where fund_id in (select distinct fund_id from allocations) and adjusted_nav_jpy > 0
    group by nav_date
    having count(*) = (select count(distinct fund_id) from allocations)
       and count(distinct fund_id) = count(*)
), fund_series as (
    select fund_id, nav_date, adjusted_nav_jpy /
        first_value(adjusted_nav_jpy) over (partition by fund_id order by nav_date) as multiple, source_url
    from nav inner join common_dates using(nav_date)
), portfolio_series as (
    select portfolio_id, nav_date, sum(weight * multiple) * 100 as value_base100,
        string_agg(distinct source_url, ' | ' order by source_url) as source_urls
    from fund_series inner join allocations using(fund_id)
    group by portfolio_id, nav_date
    having sum(weight) = 1
), history as (
    select *, 100 * (value_base100 / max(value_base100) over
        (partition by portfolio_id order by nav_date rows between unbounded preceding and current row) - 1) as drawdown_pct,
        'observed_jpy_fund_nav_reinvested; initial_weights_buy_and_hold; no_additional_fee_or_fx' as evidence_status
    from portfolio_series
), imported_summary as (
    {% if scenario_input %}
    select * from read_csv('{{ scenario_input | replace("'", "''") }}', header=true,
        columns={'portfolio_id':'VARCHAR','mean_jpy':'BIGINT','p50_jpy':'BIGINT',
                 'p5_jpy':'BIGINT','loss_probability_pct':'DOUBLE'})
    {% else %}
    select null::varchar portfolio_id, null::bigint mean_jpy, null::bigint p50_jpy,
        null::bigint p5_jpy, null::double loss_probability_pct where false
    {% endif %}
), summary as (
    select p.*, not exists (select 1 from imported_summary q where
        q.mean_jpy >= p.mean_jpy and q.p5_jpy >= p.p5_jpy and
        (q.mean_jpy > p.mean_jpy or q.p5_jpy > p.p5_jpy)) as on_displayed_frontier,
        'user_supplied_summary; not_reproduced_or_calibrated' as evidence_status
    from imported_summary p
)
select 'history' as kind, portfolio_id, nav_date, to_json(h) as record from history h
union all
select 'scenario_summary', portfolio_id, null::date, to_json(s) from summary s
order by kind, portfolio_id, nav_date
