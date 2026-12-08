{% set metric = var('verified_sec_facts_metric', 'fcf') %}
{% set has_duration = metric in ('capex', 'fcf') %}
{% set label = 'FCF_INPUT' if metric == 'fcf' else 'STANDARD_' ~ metric | upper %}
{% set no_fact = 'NO_VERIFIED_FCF_INPUT_FACT' if metric == 'fcf' else 'NO_VERIFIED_' ~ label ~ '_FACT' %}
{% set input_path = var('verified_sec_facts_input', '') %}
{% set export_path = var('verified_sec_facts_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }} order by ordinal) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with inputs as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {ordinal: 'BIGINT', accession: 'VARCHAR', form: 'VARCHAR',
            report_date: 'VARCHAR', ocf_facts: 'JSON', facts: 'JSON'})
    {% else %}
    select null::bigint as ordinal, null::varchar as accession, null::varchar as form,
        null::varchar as report_date, null::json as ocf_facts, null::json as facts
    where false
    {% endif %}
), legs as (
    select i.ordinal, i.accession, i.form, i.report_date, l.leg, l.facts
    from inputs i
    cross join lateral (values
        {% if metric == 'fcf' %}('ocf', i.ocf_facts),{% endif %}
        ('capex', i.facts)
    ) as l(leg, facts)
), matching_facts as (
    select l.ordinal, l.leg, f.value as fact, cast(f.key as bigint) as fact_order,
        {% if metric == 'revenue' %}
        case when l.form = '10-Q' then 65 else 330 end as min_days,
        case when l.form = '10-Q' then 110 else 380 end as max_days,
        date_diff('day', cast(f.value ->> 'start_date' as date), cast(f.value ->> 'end_date' as date)) + 1 as days,
        bool_or(cast(f.value ->> 'has_start' as boolean)) over (partition by l.ordinal) as require_duration,
        {% endif %}
        {% if has_duration %}f.value ->> 'start'{% else %}null::varchar{% endif %} as start_day,
        f.value ->> 'end' as end_day, f.value ->> 'value_key' as value_key
    from legs l, lateral json_each(l.facts) f
    where (f.value ->> 'accn') = l.accession
        and json_type(f.value, 'accn') = 'VARCHAR'
        and (f.value ->> 'form') = l.form
        and (f.value ->> 'end') = l.report_date
), signatures as (
    select ordinal, leg, start_day, end_day, value_key,
        first(fact order by fact_order) as fact, min(fact_order) as fact_order
    from matching_facts
    {% if metric == 'revenue' %}
    where not require_duration or days between min_days and max_days
    {% endif %}
    group by ordinal, leg, start_day, end_day, value_key
), classified as (
    select l.ordinal, l.leg,
        case
            when l.facts is null then '{{ "NO_STANDARD_FCF_INPUT_CONCEPT" if metric == "fcf" else "NO_" ~ label ~ "_CONCEPT" }}'
            {% if metric == 'revenue' %}
            when count(s.fact) = 0 and l.ordinal in (select ordinal from matching_facts) then 'NO_MATCHING_REVENUE_DURATION'
            {% endif %}
            when count(s.fact) = 0 then '{{ no_fact }}'
            when count(s.fact) > 1 then '{{ "AMBIGUOUS_" ~ label ~ "_FACT" }}'
        end as issue_code,
        first(s.fact order by s.fact_order) as fact,
        list(struct_pack(start := s.start_day, "end" := s.end_day, value := s.fact -> 'val'))
            filter (where s.fact is not null) as signatures
    from legs l
    left join signatures s using (ordinal, leg)
    group by l.ordinal, l.leg, l.facts is null
)
{% if metric in ('revenue', 'inventory') %}
select ordinal, fact, signatures, issue_code from classified
{% elif metric == 'capex' %}
select ordinal, fact, signatures,
    case
        when issue_code is not null then issue_code
        when start_date is null or end_date is null or start_date > end_date then 'INVALID_CAPEX_PERIOD'
    end as issue_code,
    date_diff('day', start_date, end_date) + 1 as duration_days
from (
    select *, cast(fact ->> 'start_date' as date) as start_date,
        cast(fact ->> 'end_date' as date) as end_date
    from classified
)
{% else %}
, paired as (
    select a.ordinal, a.fact as ocf, b.fact as capex,
        a.issue_code as ocf_issue, b.issue_code as capex_issue,
        a.signatures as ocf_signatures, b.signatures as capex_signatures,
        cast(a.fact ->> 'start_date' as date) as start_date,
        cast(a.fact ->> 'end_date' as date) as end_date,
        a.fact ->> 'value_text' as operating_cash_flow,
        b.fact ->> 'value_text' as capital_expenditures
    from classified a
    join classified b on a.ordinal = b.ordinal and a.leg = 'ocf' and b.leg = 'capex'
), matched as (
    select *,
        case
            when ocf_issue is not null or capex_issue is not null then null
            when (ocf ->> 'start') is distinct from (capex ->> 'start')
                or (ocf ->> 'end') is distinct from (capex ->> 'end') then 'FCF_INPUT_PERIOD_MISMATCH'
            when start_date is null or end_date is null or start_date > end_date then 'INVALID_FCF_PERIOD'
        end as period_issue
    from paired
)
select ordinal, ocf, capex, ocf_issue, capex_issue, ocf_signatures, capex_signatures, period_issue,
    case when coalesce(ocf_issue, capex_issue, period_issue) is null
        then date_diff('day', start_date, end_date) + 1 end as duration_days,
    case
        when coalesce(ocf_issue, capex_issue, period_issue) is not null then null
        when regexp_full_match(operating_cash_flow, '-?[0-9]+')
          and regexp_full_match(capital_expenditures, '-?[0-9]+')
            then to_json(cast(operating_cash_flow as hugeint) - cast(capital_expenditures as hugeint))
        else to_json(cast(operating_cash_flow as double) - cast(capital_expenditures as double))
    end as value
from matched
{% endif %}
