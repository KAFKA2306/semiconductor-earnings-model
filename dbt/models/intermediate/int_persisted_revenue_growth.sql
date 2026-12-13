{% set input_path = var('persisted_revenue_growth_input', '') %}
{% set live_sec = var('revenue_growth_live_sec', false) %}
{% set export_path = var('persisted_revenue_growth_export', '') %}
{{ config(post_hook=[
    "copy (select " ~ ("input_index, " if live_sec else "") ~ "kind, record from {{ this }} order by event_order, growth_order) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
{% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {kind: 'VARCHAR', ordinal: 'BIGINT', record: 'JSON'})
{% else %}
    select null::varchar as kind, null::bigint as ordinal, null::json as record where false
{% endif %}
), normalized as (
    select kind, ordinal,
        {% if live_sec %}
        case when kind = 'actual' then json_merge_patch(record, json_object(
            'accession_number', record->'raw'->'accn',
            'document_type', record->'raw'->'form',
            'fiscal_period', record->'raw'->'fp',
            'value', record->'raw'->'val'
        )) else record end as record
        {% else %}
        record
        {% endif %}
    from input
), period_keys as (
    select *,
        {% if live_sec %}
        case when kind = 'actual' then ({{ sec_revenue_source_date("record->'raw'", 'start') }})::varchar
            else record->>'period_start' end as start_key,
        case when kind = 'actual' then ({{ sec_revenue_source_date("record->'raw'", 'end') }})::varchar
            else record->>'period_end' end as end_key
        {% else %}
        record->>'period_start' as start_key, record->>'period_end' as end_key
        {% endif %}
    from normalized
), projected as (
    select *, record->>'company_id' as issuer, record->>'concept' as concept,
        record->>'accession_number' as accession, record->>'document_type' as form,
        record->>'{{ "source_url" if live_sec else "source_group" }}' as source_scope,
        record->>'requested_growth_type' as requested_growth_type,
        record->>'fiscal_period' as fiscal_period,
        try_cast(end_key as date) as end_date, try_cast(start_key as date) as start_date,
        {% if live_sec %}
        date_diff('day', start_date, end_date) as duration_days,
        {% else %}
        try_cast(record->>'duration_days' as integer) as duration_days,
        {% endif %}
        try_cast(record->>'value' as decimal(32, 9)) as amount
    from period_keys
), metrics as (
    select * from projected where kind = 'metric'
), actuals as (
    select * from projected where kind = 'actual'
      and (record->>'unit') = 'USD'
      and coalesce(nullif(record->>'taxonomy', ''), 'us-gaap') = 'us-gaap'
    {% if live_sec %}
        and json_type(record, '$.raw.val') in ('BIGINT', 'UBIGINT', 'DOUBLE', 'BOOLEAN')
    {% endif %}
), current_facts as (
    select m.ordinal as event_order, a.record as current_fact, a.end_date as current_end,
        a.duration_days as current_duration, a.amount as current_amount
    from metrics m
    join actuals a on a.issuer is not distinct from m.issuer and a.concept is not distinct from m.concept
        and a.source_scope is not distinct from m.source_scope
        and (m.requested_growth_type is null or (a.start_date is not null and a.end_date is not null
            and (m.requested_growth_type <> 'QoQ' or a.duration_days > 0)))
        and a.accession is not distinct from m.accession and a.form is not distinct from m.form
        and a.end_key is not distinct from m.end_key and a.amount is not distinct from m.amount
    qualify row_number() over (
        partition by m.ordinal, a.start_key, a.end_key, a.amount order by a.ordinal desc
    ) = 1
), current_pick as (
    select event_order, count(*) as matches, any_value(current_fact) as current_fact,
        any_value(current_end) as current_end, any_value(current_duration) as current_duration,
        any_value(current_amount) as current_amount
    from current_facts
    group by event_order
), current_state as (
    select m.ordinal as event_order, m.record as metric_record, m.issuer, m.concept, m.accession,
        m.source_scope, m.requested_growth_type, m.form, m.fiscal_period,
        c.current_fact, c.current_end, c.current_duration, c.current_amount,
        coalesce(c.matches, 0) as matches
    from metrics m left join current_pick c on m.ordinal = c.event_order
), specs as (
    select * from (values (1, 'QoQ', 'QUARTER', 70, 110), (2, 'YoY', 'YEAR', 350, 380))
        as s(growth_order, growth_type, comparison_label, min_gap, max_gap)
), comparisons as (
    select * from current_state cross join specs
    where matches = 1 and current_end is not null
        and (requested_growth_type is null or requested_growth_type = growth_type)
), prior_facts as (
    select c.event_order, c.growth_order, a.record as prior_fact, a.amount as prior_amount
    from comparisons c
    join actuals a on a.issuer is not distinct from c.issuer and a.concept is not distinct from c.concept
        and a.source_scope is not distinct from c.source_scope
        and (c.growth_type = 'QoQ' or a.accession is not distinct from c.accession)
        and (c.requested_growth_type is null or (a.amount is not null and (
            (c.growth_type = 'QoQ' and a.duration_days > 0 and a.form in ('10-Q', '10-K'))
            or (c.growth_type = 'YoY' and a.form is not distinct from c.form
                and (nullif(c.fiscal_period, '') is null or a.fiscal_period is null or a.fiscal_period = c.fiscal_period))
        )))
        and c.current_end - a.end_date between c.min_gap and c.max_gap
        and abs(c.current_duration - a.duration_days) <= 7
        and (c.growth_type <> 'QoQ' or c.current_duration between 70 and 110)
    qualify row_number() over (
        partition by c.event_order, c.growth_order, a.start_key, a.end_key, a.amount order by a.ordinal desc
    ) = 1
), prior_pick as (
    select event_order, growth_order, count(*) as matches, any_value(prior_fact) as prior_fact,
        any_value(prior_amount) as prior_amount
    from prior_facts
    group by event_order, growth_order
), comparable as (
    select c.*, p.matches as prior_matches, p.prior_fact, p.prior_amount,
        ((c.current_amount - p.prior_amount) * 1000000000)::hugeint as diff_units,
        (abs(p.prior_amount) * 1000000000)::hugeint as prior_units
    from comparisons c left join prior_pick p using (event_order, growth_order)
), decisions as (
select event_order, 0 as growth_order, null::varchar as growth_type, metric_record,
    null::json as current_fact, null::json as prior_fact, null::double as percent,
    case when matches <> 1 then 'AMBIGUOUS_CURRENT_PERSISTED_ACTUAL' else 'INVALID_CURRENT_PERIOD' end as issue_code,
    case when matches <> 1 then matches end as issue_count, null::varchar as gap_reason
from current_state where matches <> 1 or current_end is null
union all
select event_order, growth_order, growth_type, metric_record, current_fact, prior_fact,
    case when prior_matches = 1 and prior_units <> 0 then
        sign(diff_units) * ((abs(diff_units) * 2000000 + prior_units) // (2 * prior_units)) / 10000.0
    end as percent,
    case when prior_matches > 1 then 'AMBIGUOUS_PRIOR_' || comparison_label || '_ACTUAL'
        when prior_matches = 1 and (coalesce(prior_units, 0) = 0 or diff_units is null) then 'ZERO_OR_INVALID_PRIOR_VALUE'
    end as issue_code,
    case when prior_matches > 1 then prior_matches end as issue_count,
    case when growth_type = 'QoQ' and current_duration not between 70 and 110
        then 'CURRENT_FACT_NOT_STANDALONE_QUARTER'
        when prior_matches is null then 'NO_COMPARABLE_PRIOR_' || comparison_label || '_ACTUAL'
    end as gap_reason
from comparable

)
{% if live_sec %}
, live_outcomes as (
    select *, metric_record->>'requested_growth_type' as requested_type,
        case when issue_code = 'AMBIGUOUS_CURRENT_PERSISTED_ACTUAL' then 'AMBIGUOUS_CURRENT_DURATION_FACT'
            when gap_reason is not null then null
            when issue_count is not null then
                case when growth_type = 'YoY' then 'AMBIGUOUS_PRIOR_YEAR_FACT' else 'AMBIGUOUS_PRIOR_QUARTER_FACT' end
            when percent is null then 'ZERO_PRIOR_VALUE'
        end as live_issue
    from decisions
)
select event_order, growth_order, (metric_record->>'input_index')::bigint as input_index,
    case when live_issue is not null then 'issues'
        when gap_reason is not null then 'not_calculated'
        else 'growth' end as kind,
    case when live_issue is not null then
        case when issue_count is not null then
            json_object('code', live_issue, 'event_id', metric_record->'event_id', 'count', issue_count)
        else json_object('code', live_issue, 'event_id', metric_record->'event_id') end
    when gap_reason is not null then
        json_object('event_id', metric_record->'event_id', 'growth_type', requested_type,
            'reason', case when gap_reason = 'CURRENT_FACT_NOT_STANDALONE_QUARTER' then gap_reason
                when requested_type = 'YoY' then 'NO_COMPARABLE_PRIOR_YEAR_FACT_IN_SAME_FILING'
                else 'NO_COMPARABLE_PRIOR_QUARTER_FACT' end)
    else json_object(
        'event_id', metric_record->'event_id', 'company_id', metric_record->'company_id',
        'ticker', metric_record->'ticker', 'metric', 'revenue', 'growth_type', growth_type,
        'current_value', metric_record->'value', 'prior_value', prior_fact->'raw'->'val', 'unit', 'USD',
        'current_period_start', current_fact->'raw'->'start', 'current_period_end', current_fact->'raw'->'end',
        'prior_period_start', prior_fact->'raw'->'start', 'prior_period_end', prior_fact->'raw'->'end',
        case when growth_type = 'YoY' then 'yoy_percent' else 'qoq_percent' end, percent,
        'accession_number', metric_record->'accession_number', 'document_type', metric_record->'document_type',
        'taxonomy', 'us-gaap', 'concept', metric_record->'concept', 'source_url', metric_record->'source_url',
        'verification', case when growth_type = 'YoY' then
            'current and prior-year revenue are duration facts in the same SEC filing accession, same form/concept/unit, with period ends 350-380 days apart and durations within 7 days'
        else 'current and prior revenue are standalone quarter-duration facts from SEC Company Facts using the same us-gaap concept and USD unit; period ends are 70-110 days apart and durations differ by at most 7 days' end
    ) end as record
from live_outcomes
{% else %}
select event_order, growth_order,
    case when issue_code is not null then 'issues'
        when gap_reason is not null then 'not_calculated'
        else 'growth' end as kind,
    case when issue_code is not null then
        case when issue_count is not null then
            json_object('code', issue_code, 'event_id', metric_record->'event_id', 'count', issue_count)
        when issue_code = 'ZERO_OR_INVALID_PRIOR_VALUE' then
            json_object('code', issue_code, 'event_id', metric_record->'event_id', 'growth_type', growth_type)
        else json_object('code', issue_code, 'event_id', metric_record->'event_id') end
    when gap_reason is not null then
        json_object('event_id', metric_record->'event_id', 'growth_type', growth_type, 'reason', gap_reason)
    else json_object(
        'event_id', metric_record->'event_id', 'company_id', metric_record->'company_id',
        'ticker', metric_record->'ticker', 'metric', 'revenue', 'growth_type', growth_type,
        'current_value', current_fact->'value', 'prior_value', prior_fact->'value', 'unit', 'USD',
        'current_period_start', current_fact->'period_start', 'current_period_end', current_fact->'period_end',
        'prior_period_start', prior_fact->'period_start', 'prior_period_end', prior_fact->'period_end',
        'taxonomy', 'us-gaap', 'concept', metric_record->'concept', 'source_url', current_fact->'source_url',
        'actuals_ledger', 'data/earnings_ledger/verified_revenue_actuals.ndjson',
        'verification', 'current and prior values were joined from the persisted verified revenue actual ledger; this comparator performs no network access',
        case when growth_type = 'QoQ' then 'qoq_percent' else 'yoy_percent' end, percent
    ) end as record
from decisions
{% endif %}
