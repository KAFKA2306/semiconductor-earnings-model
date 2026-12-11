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
            report_date: 'VARCHAR', ocf_facts: 'JSON', facts: 'JSON', evidence: 'JSON'})
    {% else %}
    select null::bigint as ordinal, null::varchar as accession, null::varchar as form,
        null::varchar as report_date, null::json as ocf_facts, null::json as facts, null::json as evidence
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
        date_diff('day', {{ verified_sec_fact_date('f.value', 'start') }}, {{ verified_sec_fact_date('f.value', 'end') }}) + 1 as days,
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
select c.ordinal, c.fact, c.signatures, c.issue_code,
    case when c.issue_code is null then json_object(
        'event_id', i.evidence->'event_id',
        'company_id', i.evidence->'company_id',
        'ticker', i.evidence->'ticker',
        {% if metric == 'revenue' %}'cik', i.evidence->'cik',{% endif %}
        'accession_number', i.accession,
        'period_end', i.report_date, 'document_type', i.form,
        'metric', '{{ "inventory_net" if metric == "inventory" else "revenue" }}',
        'value', c.fact->'val', 'unit', 'USD', 'taxonomy', 'us-gaap',
        'concept', c.fact->'tag', 'frame', c.fact->'frame',
        'fiscal_year', c.fact->'fy', 'fiscal_period', c.fact->'fp', 'filed', c.fact->'filed',
        'source', i.evidence->'source'->'source',
        'source_url', i.evidence->'source'->'source_url',
        {% if metric == 'revenue' %}'source_kind', i.evidence->'source'->'kind',{% endif %}
        'verification', 'exact accession + exact form + exact period end + USD + {{ "standard us-gaap taxonomy" if metric == "revenue" else "us-gaap InventoryNet" }}'
    ) end as record
from classified c join inputs i using (ordinal)
{% elif metric == 'capex' %}
, finished as (
select ordinal, fact, signatures,
    case
        when issue_code is not null then issue_code
        when start_date is null or end_date is null or start_date > end_date then 'INVALID_CAPEX_PERIOD'
    end as issue_code,
    date_diff('day', start_date, end_date) + 1 as duration_days
from (
    select *, {{ verified_sec_fact_date('fact', 'start') }} as start_date,
        {{ verified_sec_fact_date('fact', 'end') }} as end_date
    from classified
)
)
{% else %}
, paired as (
    select a.ordinal, a.fact as ocf, b.fact as capex,
        a.issue_code as ocf_issue, b.issue_code as capex_issue,
        a.signatures as ocf_signatures, b.signatures as capex_signatures,
        {{ verified_sec_fact_date('a.fact', 'start') }} as start_date,
        {{ verified_sec_fact_date('a.fact', 'end') }} as end_date,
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
), finished as (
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
)
{% endif %}
{% if has_duration %}
select f.ordinal, list_filter([
    {% if metric == 'capex' %}
    case when f.issue_code is not null then json_merge_patch(
        json_object('code', f.issue_code, 'event_id', i.evidence->'event_id', 'accession_number', i.accession),
        case when f.issue_code = 'AMBIGUOUS_STANDARD_CAPEX_FACT' then json_object('facts', f.signatures) else '{}'::json end
    ) end
    {% else %}
    {% for leg, concept in (('ocf', 'NetCashProvidedByUsedInOperatingActivities'), ('capex', 'PaymentsToAcquirePropertyPlantAndEquipment')) %}
    case when f.{{ leg }}_issue is not null then json_merge_patch(
        json_object('code', f.{{ leg }}_issue, 'event_id', i.evidence->'event_id',
            'accession_number', i.accession, 'concept', '{{ concept }}'),
        case when f.{{ leg }}_issue = 'AMBIGUOUS_FCF_INPUT_FACT' then json_object('facts', f.{{ leg }}_signatures) else '{}'::json end
    ) end,
    {% endfor %}
    case when f.period_issue is not null then json_merge_patch(
        json_object('code', f.period_issue, 'event_id', i.evidence->'event_id', 'accession_number', i.accession),
        case when f.period_issue = 'FCF_INPUT_PERIOD_MISMATCH' then json_object(
            'operating_cash_flow_period', json_object('start', f.ocf->'start', 'end', f.ocf->'end'),
            'capex_period', json_object('start', f.capex->'start', 'end', f.capex->'end')
        ) else '{}'::json end
    ) end
    {% endif %}
    ], lambda issue: issue is not null) as issues, case
    {% if metric == 'capex' %}
    when f.issue_code is null then json_object(
    {% else %}
    when coalesce(f.ocf_issue, f.capex_issue, f.period_issue) is null then json_object(
    {% endif %}
        'event_id', i.evidence->'event_id',
        'company_id', i.evidence->'company_id',
        'ticker', i.evidence->'ticker',
        'accession_number', i.accession,
        {% if metric == 'capex' %}
        'period_start', f.fact->'start',
        'period_end', f.fact->'end',
        {% else %}
        'period_start', f.ocf->'start',
        'period_end', f.ocf->'end',
        {% endif %}
        'duration_days', f.duration_days,
        'document_type', i.form,
        {% if metric == 'capex' %}
        'metric', 'capital_expenditures',
        'value', f.fact->'val',
        {% else %}
        'metric', 'free_cash_flow',
        'value', f.value,
        {% endif %}
        'unit', 'USD',
        {% if metric == 'capex' %}
        'taxonomy', 'us-gaap',
        'concept', f.fact->'tag',
        'frame', f.fact->'frame',
        'fiscal_year', f.fact->'fy',
        'fiscal_period', f.fact->'fp',
        'filed', f.fact->'filed',
        {% else %}
        'accounting_basis', 'derived-non-gaap',
        'derivation', 'NetCashProvidedByUsedInOperatingActivities - PaymentsToAcquirePropertyPlantAndEquipment',
        'inputs', json_object(
            'operating_cash_flow', json_object('taxonomy', 'us-gaap', 'concept', f.ocf->'tag', 'value', f.ocf->'val'),
            'capital_expenditures', json_object('taxonomy', 'us-gaap', 'concept', f.capex->'tag', 'value', f.capex->'val')
        ),
        'filed', f.ocf->'filed',
        {% endif %}
        'source', 'SEC Company Facts API',
        'source_url', i.evidence->'source'->'source_url',
        {% if metric == 'capex' %}
        'verification', 'live <=24h event + exact accession + exact form + exact period end + one unambiguous duration + USD + us-gaap PaymentsToAcquirePropertyPlantAndEquipment'
        {% else %}
        'verification', 'derived only from two live <=24h SEC Company Facts USD inputs sharing exact accession, form, period start and period end; FCF is explicitly non-GAAP derived'
        {% endif %}
    ) end as record
from finished f join inputs i using (ordinal)
{% endif %}
