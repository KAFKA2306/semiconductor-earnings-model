{% set archive = var('sec_bulk_archive', '') %}
{% set context = var('sec_bulk_context', '') %}
{% set sources = var('sec_bulk_files', []) %}
{% set export_path = var('sec_bulk_export', '') %}
{% set cached_path = var('sec_bulk_cached', '') %}
{% set counts_path = var('sec_bulk_counts', '') %}
{% set hooks = [] %}
{% if export_path %}
{% do hooks.append("copy (select record from {{ this }} order by record_id, source_order, taxonomy, concept, unit, position) to '"
        ~ (export_path | replace("'", "''")) ~ "' (format json, array false)") %}
{% endif %}
{% if counts_path %}
{% do hooks.append("copy (select count(*) as record_count, count(distinct cik) as issuer_count from {{ this }}) to '"
        ~ (counts_path | replace("'", "''")) ~ "' (format json, array true)") %}
{% endif %}
{{ config(materialized="table" if export_path else "view", post_hook=hooks) }}

{% if cached_path %}
select case when json_type(json, 'cik') in ('UBIGINT', 'BIGINT')
            then (json ->> 'cik')::bigint else error('cached SEC record has no valid CIK') end as cik
from read_json_objects('{{ cached_path | replace("'", "''") }}', format='newline_delimited')
{% elif not context %}
select null::bigint as cik, null::varchar as record_id, null::bigint as source_order, null::varchar as taxonomy,
    null::varchar as concept, null::varchar as unit, null::bigint as position,
    null::json as record
where false
{% else %}
with sources as (
    select m.source_id, m.source_order, r.content::json as payload,
        (r.content::json ->> 'cik')::bigint as cik
    from read_ndjson('{{ context | replace("'", "''") }}',
        columns = {path: 'VARCHAR', source_id: 'VARCHAR', source_order: 'BIGINT'}) m
    join read_text([{% for path in sources %}'{{ path | replace("'", "''") }}'{{ ', ' if not loop.last }}{% endfor %}])
      r on r.filename = m.path
)
{% if archive == 'companyfacts' %}
, taxonomies as (
    select source_id, source_order, cik, payload -> 'entityName' as entity_name,
        unnest(map_entries((case when json_type(payload, 'facts') = 'OBJECT'
            then payload -> 'facts' else error('companyfacts payload for CIK ' ||
                cik || ' has no facts object') end)::map(varchar, json))) as taxonomy
    from sources
), concepts as (
    select source_id, source_order, cik, entity_name, taxonomy.key as taxonomy,
        unnest(map_entries(try_cast(taxonomy.value as map(varchar, json)))) as concept
    from taxonomies
), units as (
    select source_id, source_order, cik, entity_name, taxonomy, concept.key as concept,
        concept.value -> 'label' as label, concept.value -> 'description' as description,
        unnest(map_entries(try_cast(concept.value -> 'units' as map(varchar, json)))) as unit
    from concepts
    where json_type(concept.value) = 'OBJECT'
), observations as (
    select source_id, source_order, cik, entity_name, taxonomy, concept, label, description,
        unit.key as unit, generate_subscripts(unit.value::json[], 1) as position,
        unnest(unit.value::json[]) as fact
    from units where json_type(unit.value) = 'ARRAY'
), records as (
    select *, sha256(concat_ws('|', 'company_fact', cik::varchar, taxonomy, concept, unit,
        coalesce(fact ->> 'start', ''), coalesce(fact ->> 'end', ''),
        coalesce(fact ->> 'accn', ''), coalesce(fact ->> 'form', ''),
        coalesce(fact ->> 'filed', ''), coalesce(fact ->> 'frame', ''))) as record_id
    from observations where json_type(fact) = 'OBJECT'
)
select cik, record_id, source_order, taxonomy, concept, unit, position, json_object(
    'schema_version', 'sec-normalized-record.v1', 'record_type', 'company_fact',
    'record_id', record_id, 'source_id', source_id, 'cik', cik, 'entity_name', entity_name,
    'taxonomy', taxonomy, 'concept', concept, 'label', label,
    'description', description, 'unit', unit, 'value', fact -> 'val',
    'start', fact -> 'start', 'end', fact -> 'end', 'accession_number', fact -> 'accn',
    'fiscal_year', fact -> 'fy', 'fiscal_period', fact -> 'fp',
    'form', fact -> 'form', 'filed', fact -> 'filed', 'frame', fact -> 'frame'
) as record
from records
{% elif archive == 'submissions' %}
{% set fields = [
      ('filingDate', 'filing_date'), ('reportDate', 'report_date'), ('acceptanceDateTime', 'acceptance_datetime'),
      ('act', 'act'), ('form', 'form'), ('fileNumber', 'file_number'), ('filmNumber', 'film_number'),
      ('items', 'items'), ('size', 'size'), ('isXBRL', 'is_xbrl'), ('isInlineXBRL', 'is_inline_xbrl'),
      ('primaryDocument', 'primary_document'), ('primaryDocDescription', 'primary_document_description')] %}
, submissions as (
    select source_id, source_order, cik, payload -> 'name' as entity_name, case
        when coalesce(json_type(payload, 'filings'), 'OBJECT') != 'OBJECT'
          or coalesce(json_type(payload, '/filings/recent'), 'OBJECT') != 'OBJECT'
            then error('submissions payload for CIK ' || cik || ' has no filings.recent object')
        when coalesce(json_type(payload, '/filings/recent/accessionNumber'), 'ARRAY') != 'ARRAY'
            then error('submissions payload for CIK ' || cik || ' has invalid accessionNumber')
        else payload -> '/filings/recent'
    end as recent
    from sources
), columns as materialized (
    select source_id, source_order, cik, entity_name, (recent -> 'accessionNumber')::json[] as accessions,
        {% for key, target in fields %}
        (recent -> '{{ key }}')::json[] as "{{ key }}"{{ ',' if not loop.last }}
        {% endfor %}
    from submissions
), filings as (
    select *, accessions[position] as accession,
        sha256('filing|' || cik || '|' || (accessions[position] ->> '$')) as record_id
    from columns, lateral range(1, len(accessions) + 1) a(position)
    where json_type(accessions[position]) != 'NULL' and (accessions[position] ->> '$') != ''
)
select cik, record_id, source_order, null::varchar as taxonomy, null::varchar as concept,
    null::varchar as unit, position, json_object(
    'schema_version', 'sec-normalized-record.v1', 'record_type', 'filing',
    'record_id', record_id, 'source_id', source_id, 'cik', cik, 'entity_name', entity_name,
    'accession_number', accession,
    {% for source, target in fields %}
    '{{ target }}', "{{ source }}"[position]{{ ',' if not loop.last }}
    {% endfor %}
) as record
from filings
{% endif %}
{% endif %}
