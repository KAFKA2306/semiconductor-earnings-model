{% set sec_paths = var('primary_sec_quarter_companyfacts', []) %}
{% set context_path = var('primary_sec_quarter_context', '') %}
{% set export_path = var('primary_sec_quarter_export', '') %}
{% set export_query %}
    copy (
        select coalesce(list(record order by company_ordinal), []) as companies,
            ({{ flat_sec_facts('select company_ordinal, record from {{ this }}') }}) as facts
        from {% raw %}{{ this }}{% endraw %}
    ) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with registry as (
    {% if context_path %}
    select * from read_json('{{ context_path | replace("'", "''") }}', format = 'array',
        columns = {company_ordinal: 'BIGINT', entity_id: 'VARCHAR', cik: 'BIGINT', source_api_url: 'VARCHAR',
            retrieved_at: 'VARCHAR', submissions: 'JSON', path: 'VARCHAR', source_sha256: 'VARCHAR',
            fact_tags: 'JSON', registry_entity: 'JSON'})
    {% else %}
    select null::bigint as company_ordinal, null::varchar as entity_id, null::bigint as cik, null::varchar as source_api_url,
        null::varchar as retrieved_at, null::json as submissions, null::varchar as path, null::varchar as source_sha256,
        null::json as fact_tags, null::json as registry_entity where false
    {% endif %}
), companies as (
    select * from registry where cik is not null
), source_facts as (
    {{ sec_companyfacts_us_gaap(sec_paths) }}
), tagged as materialized (
    select entity_id, metric, tag, json_extract(facts, tag) as metric_facts
    from companies join source_facts using (path),
        lateral (values
            ('operating_cash_flow', fact_tags->>'operating_cash_flow'),
            ('capital_expenditures', fact_tags->>'capital_expenditures')
        ) m(metric, tag)
), input as (
    select entity_id, metric, tag, f.value as record
    from tagged, lateral json_each(metric_facts, '$.units.USD') f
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
), extra_candidates as (
    select c.entity_id, t.metric, t.tag, f.value as record,
        try_cast(f.value->>'end' as date) as period_end,
        try_cast(f.value->>'start' as date) as period_start,
        date_diff('day', period_start, period_end) as days
    from companies c join source_facts using (path), lateral (values
        ('depreciation_amortization', 'DepreciationDepletionAndAmortization', false),
        ('depreciation', 'Depreciation', false),
        ('asset_impairment_charges', 'AssetImpairmentCharges', false),
        ('remaining_performance_obligations', 'RevenueRemainingPerformanceObligation', true)
    ) t(metric, tag, instant), lateral json_each(json_extract(facts, t.tag), '$.units.USD') f
    where f.value->>'form' in ('10-Q', '10-K')
      and period_end <= current_date and try_cast(f.value->>'filed' as date) <= current_date
      and ((instant and period_start is null)
        or (not instant and ((f.value->>'form' = '10-Q' and days between 70 and 110)
          or (f.value->>'form' = '10-K' and days between 330 and 380))))
      and json_type(f.value, '$.val') in ('BIGINT', 'UBIGINT', 'DOUBLE')
    qualify dense_rank() over (partition by c.entity_id, t.metric
        order by period_end desc, f.value->>'filed' desc, f.value->>'accn' desc) = 1
), extra_signatures as (
    select entity_id, metric, tag, period_start, period_end, days,
        record->>'val' as value, first(record) as record
    from extra_candidates group by all
), extra_selected as (
    select entity_id, metric,
        case when count(*) = 1 then json_merge_patch(any_value(record),
            json_object('tag', any_value(tag), 'unit', 'USD', 'duration_days', any_value(days)))
        else error('ambiguous consolidated SEC fact candidates: ' || entity_id || '/' || metric) end as record
    from extra_signatures group by entity_id, metric
), extra_reported as (
    select c.entity_id, list(json_merge_patch(
        {{ sec_quarter_fact('e.record', 'c.entity_id', 'c', 'SEC EDGAR Companyfacts / consolidated filing', none, true) }},
        json_object('kind', e.metric, 'taxonomy', 'us-gaap', 'source_payload_sha256', c.source_sha256)
    ) order by e.metric) as facts
    from companies c join extra_selected e using (entity_id)
    group by c.entity_id
), filing_rows as (
    select entity_id, cik, forms.key::bigint as ordinal, json_extract_string(forms.value, '$') as form,
        submissions->'filingDate'->forms.key::bigint->>'$' as filed,
        submissions->'reportDate'->forms.key::bigint->>'$' as report_date,
        submissions->'accessionNumber'->forms.key::bigint->>'$' as accession,
        submissions->'primaryDocument'->forms.key::bigint->>'$' as document,
        forms.key::bigint < least(
            coalesce(json_array_length(submissions, '$.filingDate'), 0),
            coalesce(json_array_length(submissions, '$.reportDate'), 0),
            coalesce(json_array_length(submissions, '$.accessionNumber'), 0),
            coalesce(json_array_length(submissions, '$.primaryDocument'), 0)
        ) as complete
    from companies, lateral json_each(
        case when json_type(submissions, '$.form') = 'ARRAY' then submissions->'form'
             else error('missing SEC form array: ' || entity_id) end
    ) forms
    where json_extract_string(forms.value, '$') in ('10-Q', '10-K', 'S-1', 'S-1/A', '8-K')
), filing_urls as (
    select *, 'https://www.sec.gov/Archives/edgar/data/' || cik || '/' ||
        replace(accession, '-', '') || '/' as archive_url
    from filing_rows
), filings as (
    select entity_id,
        case when bool_and(complete and accession is not null) then
            list_slice(list(json_object(
                'form', form, 'filed', filed, 'report_date', report_date, 'accession', accession,
                'source_url', archive_url || coalesce(document, 'None'),
                'index_url', archive_url || accession || '-index.html'
            ) order by filed desc, accession desc, ordinal), 1, 12)
        else error('incomplete SEC submissions row: ' || entity_id) end as recent_filings
    from filing_urls
    group by entity_id
), reported as (
select c.entity_id, list_filter([
        case when ocf.record is not null then
            {{ sec_quarter_fact('ocf.record', 'c.entity_id', 'c', 'SEC EDGAR Companyfacts / 10-Q', 'operating_cash_flow', false) }} end,
        case when capex.record is not null then
            {{ sec_quarter_fact('capex.record', 'c.entity_id', 'c', 'SEC EDGAR Companyfacts / 10-Q', 'capital_expenditures', false) }} end
    ], lambda fact: fact is not null) || coalesce(extra.facts, []::json[]) as facts,
    coalesce(f.recent_filings, []) as recent_filings,
    case
        when ocf.record is null and capex.record is null then
            case when list_has_any(list_transform(f.recent_filings, lambda entry: entry->>'form'), ['10-Q'])
                then 'public_no_quarterly_10q_facts' else 'public_no_10q_facts_yet' end
        when capex.record is null then 'capital_expenditure_fact_unavailable'
        when ocf.record->>'start' = capex.record->>'start'
            and ocf.record->>'end' = capex.record->>'end' then 'reported_facts_same_period'
        else 'reported_facts_period_mismatch'
    end as quantitative_status
from companies c
left join filings f using (entity_id)
left join selected ocf on c.entity_id = ocf.entity_id and ocf.metric = 'operating_cash_flow'
left join selected capex on c.entity_id = capex.entity_id and capex.metric = 'capital_expenditures'
left join extra_reported extra on c.entity_id = extra.entity_id

)
select company_ordinal, json_merge_patch(registry_entity, case
    when cik is null then json_object('availability', 'no_public_sec_10q_10k',
        'facts', '[]'::json, 'quantitative_status', 'excluded_without_estimate')
    else json_object('availability', case when path is null then 'sec_submissions' else 'sec_companyfacts' end, 'facts', facts,
        'recent_filings', recent_filings, 'quantitative_status', quantitative_status)
    end) as record
from registry left join reported using (entity_id)
