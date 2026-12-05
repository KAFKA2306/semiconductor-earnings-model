{% set export_path = var('nand_changes_export', '') %}
{{ config(post_hook=[
    "copy (select * from (select * from {{ this }} union all select 'observation', record, " ~
      "row_number() over (order by record->>'entity_id', coalesce(record->>'period_end', ''), " ~
      "record->>'concept_id', record->>'id'), null::date, null::double, null::double, null::varchar[], null::varchar " ~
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
)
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
