{% set input_path = var('annual_cash_flow_input', var('repo_root') ~ '/site/public/api/v3/financial-database/index.json') %}
{% set export_path = var('annual_cash_flow_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }} order by status_order, capex_to_ocf_pct desc nulls last, entity_id) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

-- One row per issuer: did the latest full year's operating cash flow cover capital expenditure?
with document as (
    -- The registry keeps the file list nonempty when the published database has not been built.
    select content::json as doc
    from read_text([
        '{{ var("repo_root") | replace("'", "''") }}/data/registry/entities.json',
        '{{ input_path | replace("'", "''") }}'
    ])
    where not ends_with(replace(filename, chr(92), '/'), '/data/registry/entities.json')
), issuers as (
    select e.value->>'id' as entity_id,
        coalesce(e.value->>'name', e.value->>'id') as company,
        coalesce(e.value->>'ticker', '') as ticker
    from document, lateral json_each(doc, '$.entities') e
    qualify row_number() over (partition by entity_id order by e.key::bigint desc) = 1
), observations as (
    select o.value->>'entity_id' as entity_id, o.value->>'concept_id' as concept,
        try_cast(o.value->>'period_start' as date) as period_start,
        try_cast(o.value->>'period_end' as date) as period_end,
        o.value->>'unit' as currency,
        cast(o.value->>'value' as double) as value,
        nullif(o.value->>'source_url', '') as source_url,
        nullif(o.value->>'source_payload_sha256', '') is not null as hashed,
        coalesce(o.value->>'filed_at', o.value->>'as_of', '') as filed
    from document, lateral json_each(doc, '$.observations') o
    where o.value->>'value_type' = 'actual'
      and o.value->>'concept_id' in ('operating_cash_flow', 'capital_expenditures')
      and o.value->>'value' is not null
      and o.value->>'segment' is null
      and coalesce(o.value->>'scope', 'consolidated') = 'consolidated'
), annual as (
    select entity_id, concept, period_start, period_end, currency,
        arg_max(value, (hashed, filed)) as value,
        arg_max(source_url, (hashed, filed)) as source_url,
        bool_or(hashed) as hashed,
        -- Capital expenditure is an outflow; some issuers record it with a negative sign.
        count(distinct abs(value)) > 1 as conflicting
    from observations
    where date_diff('day', period_start, period_end) between 350 and 380
    group by all
), latest as (
    -- A USD convenience translation never replaces the reporting currency.
    select entity_id, period_start, period_end, currency
    from annual
    qualify row_number() over (partition by entity_id
        order by period_end desc, currency = 'USD', currency, period_start) = 1
), joined as (
    select i.entity_id, i.company, i.ticker, l.period_start, l.period_end, l.currency,
        o.value as ocf, abs(c.value) as capex,
        o.source_url as ocf_source_url, c.source_url as capex_source_url,
        coalesce(o.hashed, false) as ocf_hashed, coalesce(c.hashed, false) as capex_hashed,
        coalesce(o.conflicting, false) or coalesce(c.conflicting, false) as conflicting,
        cast(doc->>'generated_at' as timestamp) as generated_at
    from issuers i
    cross join document
    semi join (select distinct entity_id from observations) seen on seen.entity_id = i.entity_id
    left join latest l on l.entity_id = i.entity_id
    left join annual o on o.concept = 'operating_cash_flow' and o.entity_id = l.entity_id
        and o.period_start = l.period_start and o.period_end = l.period_end and o.currency = l.currency
    left join annual c on c.concept = 'capital_expenditures' and c.entity_id = l.entity_id
        and c.period_start = l.period_start and c.period_end = l.period_end and c.currency = l.currency
), judged as (
    select *, case
        when period_end is null then 'no_annual'
        when conflicting then 'conflict'
        when ocf is null or capex is null then 'missing'
        when not (ocf_hashed and capex_hashed) then 'unverified'
        when ocf >= capex then 'covered'
        else 'short' end as status
    from joined
)
select entity_id, company, ticker, period_start, period_end, currency,
    case currency when 'JPY' then '億円' when 'USD' then '100万米ドル' else '100万' || currency end as unit_label,
    status,
    case status when 'short' then 1 when 'covered' then 2 when 'unverified' then 3
        when 'conflict' then 4 when 'missing' then 5 else 6 end as status_order,
    case when not conflicting then round(ocf / case currency when 'JPY' then 1e8 else 1e6 end)::bigint end as operating_cash_flow,
    case when not conflicting then round(capex / case currency when 'JPY' then 1e8 else 1e6 end)::bigint end as capital_expenditures,
    case when not conflicting then round((ocf - capex) / case currency when 'JPY' then 1e8 else 1e6 end)::bigint end as remaining_cash,
    case when not conflicting and ocf > 0 then round(100 * capex / ocf)::bigint end as capex_to_ocf_pct,
    ocf_source_url, capex_source_url, ocf_hashed, capex_hashed,
    coalesce(date_diff('day', period_end, cast(generated_at as date)) > 550, false) as is_stale,
    generated_at
from judged
