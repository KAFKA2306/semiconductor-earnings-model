{% set export_path = var('nand_changes_export', '') %}
{{ config(post_hook=[
    "copy (select * from (select * from {{ this }} union all select 'observation', record, " ~
      "row_number() over (order by record->>'entity_id', coalesce(record->>'period_end', ''), " ~
      "record->>'concept_id', record->>'id'), null::date " ~
      "from {{ ref('int_financial_observations') }}) order by kind, row_order, date_order) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with ordered as (
    select record, row_number() over (
        order by record->>'entity_id', coalesce(record->>'period_end', ''),
            record->>'concept_id', record->>'id'
    ) as row_order
    from {{ ref('int_financial_observations') }}
), ranges as (
    select record, row_order, record->>'entity_id' as issuer,
        record->>'concept_id' as concept, record->>'value_type' as value_type,
        cast(nullif(record->>'period_end', '') as date) as period_end,
        record->>'id' as evidence_id,
        (record->>'value_low')::double as raw_low,
        (record->>'value_high')::double as raw_high,
        (record->>'value')::double as point
    from ordered
    where (record->>'concept_id') in ('nand_asp_change_qoq', 'nand_bit_shipments_change_qoq')
), inputs as (
    select * exclude (raw_low, raw_high, point),
        case when raw_low is not null and raw_high is not null then raw_low else point end as lo,
        case when raw_low is not null and raw_high is not null then raw_high else point end as hi
    from ranges
), compare as (
    select * from inputs
    where lo is not null and hi is not null and period_end is not null
), quarter_windows as (
    select *, min(row_order) over (partition by issuer, concept) as group_order,
        {% for n in range(1, 4) %}
        lag(period_end, {{ n }}) over quarters as p{{ n }},
        lag(evidence_id, {{ n }}) over quarters as e{{ n }},
        lag(lo, {{ n }}) over quarters as lo{{ n }},
        lag(hi, {{ n }}) over quarters as hi{{ n }}{% if not loop.last %},{% endif %}
        {% endfor %}
    from compare where value_type = 'actual'
    window quarters as (partition by issuer, concept order by period_end, row_order)
), latest_per_period as (
    select *, min(row_order) over (partition by issuer, concept, period_end, value_type) as first_order
    from compare
    qualify row_number() over (partition by issuer, concept, period_end, value_type order by row_order desc) = 1
), comparisons as (
select 'year' as kind, record, group_order as row_order, period_end as date_order,
    round_even((1 + lo3) * (1 + lo2) * (1 + lo1) * (1 + lo) - 1, 8) as value_low,
    round_even((1 + hi3) * (1 + hi2) * (1 + hi1) * (1 + hi) - 1, 8) as value_high,
    [e3, e2, e1, evidence_id] as evidence_ids, null::varchar as comparison_result
from quarter_windows
where period_end - p1 between 70 and 120 and p1 - p2 between 70 and 120 and p2 - p3 between 70 and 120
union all
select 'guidance', a.record, a.first_order, a.period_end,
    round_even(a.lo - g.hi, 8), round_even(a.hi - g.lo, 8),
    [a.evidence_id, g.evidence_id],
    case when a.lo > g.hi then 'above' when a.hi < g.lo then 'below' else 'overlap' end
from latest_per_period a
join latest_per_period g using (issuer, concept, period_end)
where a.value_type = 'actual' and g.value_type = 'company_guidance'
), identified as (
    select *, record->>'entity_id' as issuer, record->>'period_end' as period,
        replace(record->>'concept_id', '_change_qoq',
            case when kind = 'year' then '_change_yoy' else '_vs_company_guidance' end) as target
    from comparisons
), projected as (
    select *, json_merge_patch(
        json_object(
            'id', 'nand-kpi:' || issuer || ':' || period || ':' || target || ':derived',
            'entity_id', issuer, 'concept_id', target, 'value_type', 'internal_estimate',
            'value_low', value_low, 'value_high', value_high,
            'unit', case when kind = 'year' then 'ratio' else 'percentage_points' end,
            'period_end', period, 'period_type', 'quarter',
            'fiscal_year', record->'fiscal_year', 'fiscal_period', record->'fiscal_period',
            'scope', case when kind = 'year' or not json_exists(record, '$.scope')
                then '"product"'::json else record->'scope' end,
            'segment', 'NAND', 'as_of', coalesce(nullif(record->>'as_of', ''), period),
            'source_tier', 'model', 'source_name', 'NAND KPI deterministic comparison model',
            'source_url', record->'source_url', 'document_form', 'derived_from_company_disclosures',
            'model_id', case when kind = 'year' then 'nand-kpi-compound-yoy.v1' else 'nand-kpi-vs-company-guidance.v1' end,
            'formula', case when kind = 'year' then 'product(1 + four sequential QoQ changes) - 1'
                else 'actual interval minus comparable company-guidance interval' end,
            'assumptions', case when kind = 'year' then ['Four source quarters are consecutive.', 'Bounds are compounded independently.']
                else ['Actual and guidance match issuer, KPI, scope and period.'] end,
            'evidence_ids', evidence_ids, 'quality_flags', case when kind = 'year'
                then ['derived_from_qualitative_intervals'] else ['comparison_result:' || comparison_result] end
        ),
        case when kind = 'year' then '{}'::json else json_object('comparison_result', comparison_result) end
    ) as attributes
    from identified
)
select kind, (
    select json_group_object(key, value)
    from (
        select key, value from json_each(coalesce(
            (select record from {{ ref('stg_financial_database__view_inputs') }} where kind = 'observation_defaults'),
            error('NAND observation defaults are required')
        )) as defaults
        where not list_contains(json_keys(p.attributes), key)
        union all
        select key, value from json_each(p.attributes)
    ) as fields
) as record, row_order, date_order
from projected p
