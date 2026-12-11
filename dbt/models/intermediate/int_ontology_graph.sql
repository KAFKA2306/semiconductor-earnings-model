{% set root = var('repo_root', '..') %}
{% set sources = var('ontology_projection_inputs', []) %}
{% set output = var('ontology_projection_output', '') %}
{% set export %}
copy (select payload from {% raw %}{{ this }}{% endraw %})
to '{{ output | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(enabled=(sources | length > 0), materialized='table', post_hook=[export] if output else []) }}
with inputs as (
{% for kind, path in sources %}
    select {{ loop.index }} as file_order, '{{ kind }}' as kind, '{{ path }}' as path,
        sha256(content) as input_hash,
        case when json_type(content::json) = 'OBJECT' then content::json
             else error('expected ontology input object: {{ path }}') end as payload
    from read_text('{{ (root ~ "/" ~ path) | replace("'", "''") }}')
    {% if not loop.last %}union all{% endif %}
{% endfor %}
), documents as (
    select *, case
        when kind = 'issuer' and json_type(payload->'entities') = 'ARRAY' then payload->'entities'
        when kind = 'issuer' and json_type(payload->'sources') = 'ARRAY' then payload->'sources'
        when kind = 'issuer' then error('issuer registry has no entities/sources: ' || path)
        when kind = 'observation' then coalesce(payload->'observations', '[]'::json)
        else coalesce(payload->'concepts', '[]'::json)
    end as rows
    from inputs
), source_rows as (
    select kind, documents.path, file_order, r.key::bigint as row_order, r.value as j
    from documents, lateral json_each(
        case when json_type(rows) = 'ARRAY' then rows
             else error('ontology source collection must be an array: ' || documents.path) end
    ) as r
    where r.type = 'OBJECT'
), issuer_rows as (
    select *, coalesce(nullif(j->>'id', ''), nullif(j->>'entity_id', ''), nullif(j->>'company_id', '')) as id,
        coalesce(nullif(j->>'name', ''), nullif(j->>'company_name', '')) as label,
        nullif(j->>'ticker', '') as ticker, nullif(j->>'cik', '') as cik
    from source_rows where kind='issuer'
), issuers as (
    select id, coalesce(first(label order by file_order, row_order) filter (where label is not null), id) as label,
        first(ticker order by file_order, row_order) filter (where ticker is not null) as ticker,
        first(cik order by file_order, row_order) filter (where cik is not null) as cik,
        first(coalesce(nullif(j->>'class', ''), if(ticker is null, 'unknown', 'public')) order by file_order, row_order) as issuer_class,
        first(coalesce(nullif(j->>'role', ''), 'unknown') order by file_order, row_order) as role,
        first(path order by file_order, row_order) as source_label
    from issuer_rows where id is not null group by id
), ticker_mapping as (
    select upper(ticker) as ticker,
        case when count(*) = 1 then first(id) else error('ticker maps to multiple issuers: ' || upper(ticker)) end as id
    from issuers where ticker is not null group by upper(ticker)
), raw_observations as (
    select *, case when nullif(trim(j->>'id'), '') is null
        then error('observation missing id: ' || path) else trim(j->>'id') end as dedup_id
    from source_rows where kind='observation'
    qualify row_number() over (partition by trim(j->>'id') order by file_order, row_order) = 1
), obs as (
    select r.*, coalesce(nullif(j->>'entity_id', ''), t.id, error('cannot resolve observation issuer: ' || dedup_id)) as issuer_id,
        j->>'id' as observation_id,
        case when nullif(trim(j->>'concept_id'), '') is null
             then error('observation missing concept_id: ' || dedup_id) else j->>'concept_id' end as concept_id,
        coalesce(nullif(trim(j->>'source_url'), ''), error('observation missing source_url: ' || dedup_id)) as source_url,
        left(sha256(nullif(trim(j->>'source_url'), '')), 24) as source_identity, nullif(j->>'as_of', '') as as_of
    from raw_observations r left join ticker_mapping t on upper(r.j->>'ticker')=t.ticker
), concept_catalog as (
    select coalesce(nullif(trim(j->>'id'), ''), error('metric catalog concept missing id')) as id, j
    from source_rows where kind='concept'
    qualify row_number() over (partition by trim(j->>'id') order by file_order desc, row_order desc)=1
), inferred_concepts as (
    select trim(concept_id) as id, case when count(distinct nullif(j->>'unit', ''))=1
        then first(nullif(j->>'unit', '')) filter (where nullif(j->>'unit', '') is not null) else 'mixed' end as units
    from obs where nullif(j->>'unit', '') is not null
    group by trim(concept_id)
), first_sources as (
    select * from obs qualify row_number() over (partition by source_identity order by file_order, row_order)=1
), objects as (
    select 'Issuer' as kind, id as id, json_object('id', id, 'name', label, 'cik', cik, 'issuer_class', issuer_class, 'role', role, 'source_label', source_label) as properties from issuers
    union all select 'Security', id || ':' || ticker, json_object('id', id || ':' || ticker, 'ticker', ticker) from issuers where ticker is not null
    union all select 'NormalizedConcept', id, json_object('id', id, 'statement', coalesce(nullif(j->>'statement',''),'unknown'), 'default_unit', coalesce(nullif(j->>'default_unit',''),'unknown'), 'aggregation', coalesce(nullif(j->>'aggregation',''),'unknown'), 'status', coalesce(nullif(j->>'status',''),'catalogued'), 'formula', j->'formula') from concept_catalog
    union all select 'NormalizedConcept', i.id, json_object('id', i.id, 'statement', 'uncatalogued', 'default_unit', i.units, 'aggregation', 'unknown', 'status', 'observed_uncatalogued', 'formula', null)
    from inferred_concepts i where not exists (select 1 from concept_catalog c where c.id=i.id)
    union all select 'Source', 'source:' || source_identity, json_object('id','source:' || source_identity,'name',coalesce(nullif(j->>'source_name',''),nullif(j->>'entity',''),nullif(j->>'ticker',''),source_url),'source_tier',coalesce(nullif(j->>'source_tier',''),'unknown'),'url',source_url) from first_sources
    union all select 'Document', 'document:' || source_identity, json_object('id','document:' || source_identity,'document_type',coalesce(nullif(j->>'document_form',''),'web_document'),'source_id','source:' || source_identity,'source_url',source_url,'as_of',as_of) from first_sources
    union all select 'Observation', observation_id, json_object('id',observation_id,'entity_id',issuer_id,'concept_id',concept_id,'value',j->'value','value_low',j->'value_low','value_high',j->'value_high','unit',coalesce(nullif(j->>'unit',''),'unknown'),'value_type',coalesce(nullif(j->>'value_type',''),'unknown'),'period_start',j->'period_start','period_end',j->'period_end','as_of',as_of,'source_id','source:' || source_identity,'source_url',source_url,'status',if(exists (select 1 from obs as later where later.j->>'supersedes_id'=b.observation_id),'superseded','active')) from obs b
), links as (
    select 'issuedBy' as kind, 'Security' as source_type, id || ':' || ticker as source_key, 'Issuer' as target_type, id as target_key from issuers where ticker is not null
    union all select 'observationSubject', 'Observation', observation_id, 'Issuer', issuer_id from obs
    union all select 'observationConcept', 'Observation', observation_id, 'NormalizedConcept', concept_id from obs
    union all select 'observationSource', 'Observation', observation_id, 'Source', 'source:' || source_identity from obs
    union all select 'disclosedIn', 'Observation', observation_id, 'Document', 'document:' || source_identity from obs
)
select json_object(
    'schema_version', 'kafka-ontology-base-graph.v1',
    'input_hashes', (select case when count(*) = {{ sources | length }}
        then to_json(map_from_entries(list(struct_pack(key := path, value := input_hash) order by path)))
        else error('ontology projection input file is missing') end from inputs),
    'objects', (select coalesce(to_json(list(json_object('object_type', kind, 'primary_key', id, 'properties', properties)
        order by kind, id)), '[]'::json) from objects),
    'links', (select coalesce(to_json(list(json_object('link_type', kind,
        'source', json_object('object_type', source_type, 'primary_key', source_key),
        'target', json_object('object_type', target_type, 'primary_key', target_key))
        order by kind, source_type, source_key, target_type, target_key)), '[]'::json) from links)
) as payload
