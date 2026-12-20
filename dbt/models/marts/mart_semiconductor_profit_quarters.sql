{% set input_path = var('semiconductor_profit_input', '') %}
{% set sec_paths = var('semiconductor_profit_companyfacts', []) %}
{% set export_path = var('semiconductor_profit_export', '') %}
{% set export_query %}
    copy (
        select coalesce(list(record order by company_ordinal) filter (where kind = 'company'), []) as companies,
            first(record) filter (where kind = 'cohort') as cohort,
            ({{ flat_sec_facts("select company_ordinal, record from {{ this }} where kind = 'company'") }}) as facts
        from {% raw %}{{ this }}{% endraw %}
    ) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with source_context as (
    {% if input_path %}
    select * replace (coalesce(taxonomy, 'us-gaap') as taxonomy)
    from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {company_ordinal: 'BIGINT', entity_id: 'VARCHAR', cik: 'BIGINT',
            source_api_url: 'VARCHAR', retrieved_at: 'VARCHAR', source_sha256: 'VARCHAR',
            taxonomy: 'VARCHAR', forms: 'VARCHAR[]', path: 'VARCHAR',
            revenue_tag: 'VARCHAR', operating_income_tag: 'VARCHAR', registry_entity: 'JSON'})
    {% else %}
    select null::bigint as company_ordinal, null::varchar as entity_id, null::bigint as cik,
        null::varchar as source_api_url, null::varchar as retrieved_at, null::varchar as source_sha256,
        null::varchar as taxonomy, null::varchar[] as forms,
        null::varchar as path, null::varchar as revenue_tag,
        null::varchar as operating_income_tag, null::json as registry_entity where false
    {% endif %}
), source_facts as (
    {{ sec_companyfacts_documents(sec_paths) }}
), input as (
    select company_ordinal, entity_id, taxonomy, metric, f.key::bigint as ordinal,
        json_merge_patch(f.value, json_object('tag', tag, 'unit', 'USD')) as record
    from source_context join source_facts using (path),
        lateral (values ('revenue', revenue_tag), ('operating_income', operating_income_tag)) m(metric, tag),
        lateral json_each(json_extract({{ sec_companyfacts_taxonomy('doc', 'taxonomy', 'path') }}, tag), '$.units.USD') f
), direct_quarters as (
    select *, (record->>'start')::date as period_start, (record->>'end')::date as period_end,
        date_diff('day', period_start, period_end) as days
    from input
    where ((record->>'form') = '10-Q' or (taxonomy = 'ifrs-full' and (record->>'form') = '6-K'))
        and nullif(record->>'start', '') is not null and nullif(record->>'end', '') is not null
), latest as (
    select *, min(ordinal) over (
        partition by entity_id, metric, period_start, period_end
    ) as first_ordinal
    from direct_quarters
    where days between 70 and 110
    qualify row_number() over (
        partition by entity_id, metric, period_start, period_end
        order by coalesce(record->>'filed', '') desc, coalesce(record->>'accn', '') desc, ordinal
    ) = 1
), recent as (
    select * replace (json_merge_patch(record, json_object('duration_days', days)) as record)
    from latest
    qualify row_number() over (
        partition by entity_id, metric order by period_end desc, first_ordinal
    ) <= 20
), paired as (
    select r.company_ordinal, entity_id, period_start, period_end, r.record as revenue, p.record as operating_income
    from recent r join recent p using (entity_id, period_start, period_end)
    where r.metric = 'revenue' and p.metric = 'operating_income'
), coverage as (
    select period_start, period_end, list(entity_id order by company_ordinal) as company_ids
    from paired
    group by period_start, period_end
    qualify rank() over (order by count(*) desc) = 1
), cohort as (
    select case count(*) when 0 then 'no_common_period' when 1 then 'unique' else 'ambiguous' end as status,
        case when count(*) = 1 then min(period_start) end as period_start,
        case when count(*) = 1 then min(period_end) end as period_end,
        case when count(*) = 1 then first(company_ids) else []::varchar[] end as company_ids,
        coalesce(list(struct_pack(period_start := period_start, period_end := period_end)
            order by period_start, period_end), []) as candidate_periods
    from coverage
), disclosures as (
    select p.company_ordinal, p.entity_id, period_start, period_end,
        json_merge_patch({{ sec_quarter_fact('p.revenue', 'p.entity_id', 'c', 'SEC EDGAR Companyfacts / quarterly filing', 'revenue') }},
            json_object('taxonomy', c.taxonomy, 'source_payload_sha256', c.source_sha256)) as revenue,
        json_merge_patch({{ sec_quarter_fact('p.operating_income', 'p.entity_id', 'c', 'SEC EDGAR Companyfacts / quarterly filing', 'operating_income') }},
            json_object('taxonomy', c.taxonomy, 'source_payload_sha256', c.source_sha256)) as operating_income
    from paired p join source_context c using (company_ordinal, entity_id)
), output as (
    select company_ordinal, entity_id,
        list(json_object('period_start', period_start, 'period_end', period_end,
            'fiscal_year', revenue->'fiscal_year', 'fiscal_period', revenue->'fiscal_period',
            'revenue', revenue, 'operating_income', operating_income)
            order by period_end desc, period_start desc) as quarters,
        flatten(list([revenue, operating_income] order by period_end desc, period_start desc)) as facts
    from disclosures
    group by company_ordinal, entity_id
), companies as (
    select min(company_ordinal) over (partition by entity_id) as first_ordinal,
        json_merge_patch(registry_entity, json_object(
            'availability', 'sec_companyfacts', 'quarters', coalesce(quarters, []), 'facts', coalesce(facts, []),
            'quantitative_status', case
            when quarters is not null then 'reported_profit_facts_same_period'
            when list_contains(forms, '10-Q') or (taxonomy = 'ifrs-full' and list_contains(forms, '6-K')) then 'public_no_quarterly_profit_facts'
            else 'public_no_10q_facts_yet'
        end)) as record
    from source_context left join output using (company_ordinal, entity_id)
    qualify row_number() over (partition by entity_id order by company_ordinal desc) = 1
)
select 'company' as kind, first_ordinal as company_ordinal,
    null::date as period_start, null::date as period_end, record
from companies
union all
select 'cohort', null, null, null, to_json(cohort) from cohort
