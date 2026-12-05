{% set export_path = var('financial_views_export', '') %}
{{ config(post_hook=[
    "copy (select kind, record from (select * from {{ this }} union all " ~
      "select kind, record, ordinal, record->>'entity_id', coalesce(record->>'period_end', '') from {{ ref('int_financial_observations') }}) " ~
      "order by kind, first_key, second_key, case when kind = 'observation' then record->>'concept_id' end, " ~
      "case when kind = 'observation' then record->>'id' end, ordinal) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with input as (
    select * from {{ ref('stg_financial_database__view_inputs') }}
), latest_actuals as (
    select 'latest_actuals' as kind, record, ordinal,
        record->>'entity_id' as first_key, record->>'concept_id' as second_key
    from {{ ref('int_financial_observations') }}
    where (record->>'value_type') = 'actual'
    qualify row_number() over (
        partition by first_key, second_key
        order by coalesce(record->>'period_end', '') desc,
            coalesce(record->>'filed_at', '') desc,
            coalesce(try_cast(record->>'revision' as integer), 0) desc, record->>'id', ordinal
    ) = 1
), latest_metrics as (
    select 'latest_metrics' as kind, record, ordinal,
        record->>'issuer_id' as first_key, record->>'metric_id' as second_key
    from input
    where kind = 'metric'
    qualify row_number() over (
        partition by first_key, second_key
        order by coalesce(record->>'period_end', '') desc, ordinal
    ) = 1
), entity_lookup as (
    select 'entity_lookup' as kind,
        json_object('id', record->>'id', 'name', record->>'name',
            'ticker', record->>'ticker', 'role', record->>'role') as record,
        ordinal, record->>'id' as first_key, '' as second_key
    from input
    where kind = 'entity'
)
select * from latest_actuals
union all
select * replace (coalesce(first_key, '') as first_key, coalesce(second_key, '') as second_key) from latest_metrics
union all
select * from entity_lookup
