{% set input_path = var('financial_views_input', '') %}
{% if input_path %}
with supplied as (
    select *
    from read_ndjson(
        '{{ input_path | replace("'", "''") }}',
        columns = {kind: 'VARCHAR', ordinal: 'BIGINT', record: 'JSON'}
    )
), registered_entities as (
    select 'research_entity' as kind,
        registry.ordinal + coalesce((select max(ordinal) + 1 from supplied where kind = 'research_entity'), 0) as ordinal,
        json_object('id', registry.record->'id',
            'name', case when coalesce(registry.record->>'name', '') = '' then registry.record->'company_name'
                else registry.record->'name' end,
            'ticker', registry.record->'ticker', 'cik', registry.record->'cik',
            'role', registry.record->'role', 'class', 'public') as record
    from supplied registry
    where registry.kind = 'semiconductor_registry_entity'
        and coalesce(registry.record->>'id', '') <> ''
        and not exists (
            select 1 from supplied known
            where known.kind in ('primary_entity', 'research_entity', 'industry_entity')
                and known.record->>'id' = registry.record->>'id'
        )
    qualify row_number() over (partition by registry.record->>'id' order by registry.ordinal) = 1
), input as (
    select * from supplied where kind <> 'semiconductor_registry_entity'
    union all
    select * from registered_entities
), primary_facts as (
    select 'primary_fact' as kind,
        row_number() over (order by company.ordinal, fact.key::bigint) - 1 as ordinal,
        case when json_type(fact.value) = 'OBJECT' and company.record->>'id' is not null
            then json_merge_patch(fact.value, json_object('issuer_id', company.record->'id'))
            else error('Primary fact requires an object and issuer ID')
        end as record
    from (select * from input where kind = 'primary_entity') company,
        lateral json_each(case
            when not json_exists(company.record, '$.facts') then '[]'::json
            when json_type(company.record, '$.facts') = 'ARRAY' then company.record->'facts'
            else error('Primary company facts must be an array')
        end) fact
), manual_issuer_aliases as (
    select source.value->>'id' as source_id, issuer.record->>'id' as target_id
    from read_text('{{ var("repo_root") | replace("'", "''") }}/data/earnings_ledger/source_registry.json') registry,
        lateral json_each(registry.content::json, '$.sources') source
    join input issuer on issuer.kind = 'research_entity'
        and issuer.record->>'id' = 'US:' || upper(source.value->>'ticker')
        and try_cast(issuer.record->>'cik' as bigint) = try_cast(source.value->>'cik' as bigint)
    where source.value->>'adapter' = 'sec_edgar'
      and nullif(source.value->>'id', '') is not null
      and nullif(source.value->>'ticker', '') is not null
      and try_cast(source.value->>'cik' as bigint) is not null
    qualify count(*) over (partition by source_id) = 1
), manual_rows as (
    select ledger.ordinal as ledger_ordinal, item.key::bigint as item_ordinal,
        case when alias.target_id is not null and not exists (
                select 1 from input known where known.kind in ('primary_entity', 'research_entity', 'industry_entity')
                    and known.record->>'id' = item.value->>'entity_id'
            ) then json_merge_patch(item.value, json_object('entity_id', alias.target_id,
                'source_entity_id', item.value->'entity_id')) else item.value end as record,
        (select string_agg(json_extract_string(required.value, '$'), ', ' order by json_extract_string(required.value, '$'))
         from json_each(json_extract(ledger.record, '$.policy.required_fields')) as required
         where coalesce(json_extract_string(item.value, json_extract_string(required.value, '$')), '') = '') as missing_fields
    from (select * from input where kind = 'manual_ledger') ledger,
        lateral json_each(case
            when json_type(ledger.record, '$.policy.required_fields') is distinct from 'ARRAY'
                then error('Missing manual observation field policy')
            when not json_exists(ledger.record, '$.observations') then '[]'::json
            when json_type(ledger.record, '$.observations') = 'ARRAY' then ledger.record->'observations'
            else error('Manual observations must be an array')
        end) item
    left join manual_issuer_aliases alias on alias.source_id = item.value->>'entity_id'
), manual_facts as (
    select 'manual_fact' as kind, row_number() over (order by ledger_ordinal, item_ordinal) - 1 as ordinal,
        case
            when missing_fields is not null
                then error('Manual observation ' || coalesce(m.record->>'id', '(missing ID)') || ' missing [' || missing_fields || ']')
            when not exists (
                select 1 from input e where e.kind in ('primary_entity', 'research_entity', 'industry_entity')
                    and (e.record->>'id') = (m.record->>'entity_id')
            ) then error('Unknown entity_id: ' || coalesce(m.record->>'entity_id', '(missing)'))
            when not exists (
                select 1 from input c where c.kind = 'audit_concept' and (c.record->>'id') = (m.record->>'concept_id')
            ) then error('Unknown concept_id: ' || coalesce(m.record->>'concept_id', '(missing)'))
            when json_type(m.record, '$.value_type') is distinct from 'VARCHAR'
                or not coalesce(json_contains(catalog.record->'value_types', m.record->'value_type'), false)
                then error('Invalid value_type: ' || coalesce(m.record->>'value_type', '(missing)'))
            when json_type(m.record, '$.source_tier') is distinct from 'VARCHAR'
                or not coalesce(json_contains(catalog.record->'source_tiers', m.record->'source_tier'), false)
                then error('Invalid source_tier: ' || coalesce(m.record->>'source_tier', '(missing)'))
            when not coalesce(starts_with(m.record->>'source_url', 'https://'), false)
                then error('source_url must be HTTPS: ' || coalesce(m.record->>'source_url', '(missing)'))
            when coalesce(m.record->>'value', m.record->>'value_low', m.record->>'value_high') is null
                then error('Manual observation requires a point or range: ' || (m.record->>'id'))
            when (m.record->>'value_type') in ('internal_estimate', 'scenario')
                and coalesce(cast(m.record->'model_id' as varchar), 'null') in ('null', '""', 'false', '0', '0.0', '-0.0', '[]', '{}')
                then error((m.record->>'value_type') || ' requires model_id: ' || (m.record->>'id'))
            when (m.record->>'value_type') = 'analyst_consensus'
                and coalesce(cast(m.record->'source_name' as varchar), 'null') in ('null', '""', 'false', '0', '0.0', '-0.0', '[]', '{}')
                then error('analyst_consensus requires source_name: ' || (m.record->>'id'))
            else m.record
        end as record
    from manual_rows m
    left join (select record from input where kind = 'manual_catalog') catalog on true
), source_facts as (
    select * from input where kind = 'research_fact'
    union all
    select * from primary_facts
    union all
    select * from manual_facts
), facts as (
    select kind, ordinal, json_merge_patch(record, normalized.dates) as record,
        kind = 'primary_fact' as is_primary,
        case when kind <> 'research_fact' then record->>'fiscal_period' end as fiscal_period
    from source_facts f
    cross join lateral (
        select json_group_object(field, to_json(case
            when raw_date is null or raw_date = '' then null
            when week_date is not null and strftime(parsed, '%G-W%V-%u') = week_date
                and year(parsed) between 1 and 9999 then cast(parsed as varchar)
            when week_date is null and year(parsed) between 1 and 9999 then cast(parsed as varchar)
            else error('Invalid ISO date: ' || raw_date)
        end)) as dates
        from (
            select *, case
                when week_date is not null then try_strptime(week_date, '%G-W%V-%u')::date
                when regexp_full_match(prefix, '[0-9]{8}') then try_strptime(prefix, '%Y%m%d')::date
                when regexp_full_match(prefix, '[0-9]{4}-[0-9]{2}-[0-9]{2}') then try_cast(prefix as date)
            end as parsed
            from (
                select *, case
                    when regexp_full_match(prefix, '[0-9]{4}-W[0-9]{2}(-[1-7])?')
                        then case when length(prefix) = 8 then prefix || '-1' else prefix end
                    when regexp_full_match(prefix, '[0-9]{4}W[0-9]{2}[1-7]?')
                        then left(prefix, 4) || '-W' || substr(prefix, 6, 2) || '-' ||
                            case when length(prefix) = 7 then '1' else right(prefix, 1) end
                end as week_date
                from (
                    select field, f.record->>field as raw_date, left(f.record->>field, 10) as prefix
                    from (values ('period_start'), ('period_end'), ('filed'), ('as_of')) as fields(field)
                    where field in ('period_start', 'period_end')
                        or (field = 'filed' and f.kind = 'primary_fact')
                        or (field = 'as_of' and f.kind = 'manual_fact')
                ) raw_dates
            ) iso_dates
        ) parsed_dates
    ) normalized
), classified as (
    select *, case
        when record->>'period_start' is null then case when record->>'period_end' is null then 'unknown' else 'instant' end
        when fiscal_period = 'FY' then 'annual'
        when starts_with(fiscal_period, 'Q') then 'quarter'
        else 'duration'
    end as inferred_period_type
    from facts
), observation_fields as (
    select kind, ordinal, json_object(
        'id', case
            when is_primary then to_json('observation:' || left(sha256(concat_ws('|',
                {%- for key in ['issuer_id', 'kind', 'period_start', 'period_end', 'fiscal_period', 'unit', 'source_url', 'accession'] %}
                coalesce(record->>'{{ key }}', ''){{ ',' if not loop.last }}
                {%- endfor %}
            )), 24))
            when json_exists(record, '$.id') then record->'id'
            else error('Research fact requires an ID')
        end,
        'entity_id', case when json_exists(record, '$.issuer_id') then record->'issuer_id' else error('Reported fact requires an issuer ID') end,
        'concept_id', case
            when is_primary then record->'kind'
            when json_exists(record, '$.concept_id') then record->'concept_id'
            else error('Research fact requires a concept ID')
        end,
        'value_type', 'actual',
        'value', case when is_primary then record->'reported_value' else record->'value' end,
        'unit', record->'unit',
        'currency', case when record->>'unit' in ('USD', 'JPY', 'EUR', 'KRW', 'TWD') then record->'unit' end,
        'period_start', record->'period_start', 'period_end', record->'period_end',
        'period_type', case
            when not is_primary and cast(record->'period_type' as varchar) not in ('null', '""', 'false', '0', '0.0', '[]', '{}') then record->'period_type'
            else to_json(inferred_period_type)
        end,
        'fiscal_year', case when is_primary then record->'fiscal_year' end,
        'fiscal_period', case when is_primary then record->'fiscal_period' end,
        'as_of', coalesce(nullif(record->>'filed', ''), record->>'period_end'),
        'observed_at', record->'retrieved_at',
        'filed_at', record->'filed',
        'source_tier', case when record->>'source_url' like 'https://www.sec.gov/%'
                or record->>'source_url' like 'https://data.sec.gov/%' then 'primary_regulatory' else 'primary_company' end,
        'source_name', case when record->>'source_url' like 'https://www.sec.gov/%'
                or record->>'source_url' like 'https://data.sec.gov/%' then 'SEC EDGAR' else 'Company investor relations' end,
        'source_url', record->'source_url',
        'source_api_url', record->'source_api_url',
        'source_payload_sha256', record->'source_payload_sha256',
        'source_locator', record->'source_locator',
        'document_form', record->'form', 'accession', record->'accession',
        'source_tag', case when is_primary then record->'fact_tag' else record->'xbrl_tag' end,
        'taxonomy', record->'taxonomy'
    ) as fields
    from classified where kind <> 'manual_fact'
    union all
    select kind, ordinal, case
        when not json_exists(record, '$.period_type') or record->>'period_type' = 'unknown'
            then json_merge_patch(record, json_object('period_type', inferred_period_type))
        else record
    end as fields
    from classified where kind = 'manual_fact'
), observations as (
    select kind, ordinal, {{ financial_observation('fields') }} as record
    from observation_fields
)
select kind, ordinal, record
from input where kind not in ('research_fact', 'manual_ledger', 'manual_catalog')
union all
select 'observation',
    row_number() over (order by case kind when 'research_fact' then 1 when 'primary_fact' then 2 else 3 end, ordinal) - 1,
    record
from observations
{% else %}
select null::varchar as kind, null::bigint as ordinal, null::json as record where false
{% endif %}
