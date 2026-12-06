{% set input_path = var('primary_sec_quarter_input', '') %}
{% set context_path = var('primary_sec_quarter_context', '') %}
{% set export_path = var('primary_sec_quarter_export', '') %}
{% set export_query %}
    copy (select * from {% raw %}{{ this }}{% endraw %} order by entity_id)
    to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with input as (
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {entity_id: 'VARCHAR', metric: 'VARCHAR', tag: 'VARCHAR', record: 'JSON'})
    {% else %}
    select null::varchar as entity_id, null::varchar as metric, null::varchar as tag,
        null::json as record where false
    {% endif %}
), dated as (
    select *, (record->>'end')::date as period_end,
        date_diff('day', (record->>'start')::date, period_end) as days
    from input
    where record->>'form' = '10-Q'
      and nullif(record->>'start', '') is not null and nullif(record->>'end', '') is not null
), latest as (
    select * from dated where days between 70 and 110
    qualify dense_rank() over (partition by entity_id, metric order by period_end desc) = 1
), selected as (
    select entity_id, metric,
        case when count(*) = 1
             then json_merge_patch(any_value(record), json_object('tag', any_value(tag), 'unit', 'USD',
                 'duration_days', any_value(days)))
             else error('ambiguous quarterly fact candidates: ' || entity_id || '/' || metric)
        end as record
    from latest
    group by entity_id, metric
), companies as (
    {% if context_path %}
    select * from read_json('{{ context_path | replace("'", "''") }}', format = 'array',
        columns = {entity_id: 'VARCHAR', cik: 'BIGINT', source_api_url: 'VARCHAR',
            retrieved_at: 'VARCHAR', filings: 'JSON'})
    {% else %}
    select null::varchar as entity_id, null::bigint as cik, null::varchar as source_api_url,
        null::varchar as retrieved_at, null::json as filings where false
    {% endif %}
)
select c.entity_id, list_filter([
        case when ocf.record is not null then
            {{ sec_quarter_fact('ocf.record', 'c.entity_id', 'c', 'SEC EDGAR Companyfacts / 10-Q', 'operating_cash_flow', false) }} end,
        case when capex.record is not null then
            {{ sec_quarter_fact('capex.record', 'c.entity_id', 'c', 'SEC EDGAR Companyfacts / 10-Q', 'capital_expenditures', false) }} end
    ], lambda fact: fact is not null) as facts,
    case
        when ocf.record is null and capex.record is null then
            case when exists (select 1 from json_each(c.filings) where value->>'form' = '10-Q')
                then 'public_no_quarterly_10q_facts' else 'public_no_10q_facts_yet' end
        when capex.record is null then 'capital_expenditure_fact_unavailable'
        when ocf.record->>'start' = capex.record->>'start'
            and ocf.record->>'end' = capex.record->>'end' then 'reported_facts_same_period'
        else 'reported_facts_period_mismatch'
    end as quantitative_status
from companies c
left join selected ocf on c.entity_id = ocf.entity_id and ocf.metric = 'operating_cash_flow'
left join selected capex on c.entity_id = capex.entity_id and capex.metric = 'capital_expenditures'
