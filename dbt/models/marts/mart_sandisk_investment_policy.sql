{% set export_path = var('sandisk_investment_policy_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }} order by section_order, row_order) to '"
    ~ (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

-- One row per displayed value. Every value stays unverified until its own source URL and payload hash are recorded.
with s as (
    select *,
        case when bit_growth_scope like 'unspecified%' then null else bit_growth_scope end as bit_scope,
        case when fy2027_coverage_scope like 'unspecified%' then null else fy2027_coverage_scope end as fy2027_scope,
        case revenue_growth_rate_basis when 'issuer_long_term_model_target' then '発行体の長期モデル目標' else revenue_growth_rate_basis end as rate_basis_ja
    from {{ ref('stg_sandisk__long_term_model') }}
), disclosed_drivers as (
    select row_number() over () as driver_n, driver_text
    from (select unnest(actual_drivers) as driver_text from s)
), sources as (
    select row_number() over () as source_n,
        json_extract_string(x.value, '$.publisher') as publisher,
        json_extract_string(x.value, '$.type') as source_type,
        json_extract_string(x.value, '$.date') as published_on,
        json_extract_string(x.value, '$.url') as url
    from s, lateral json_each(s.doc, '$.primary_sources') x
)
select 'actual_revenue' as row_id, 1 as section_order, 1 as row_order, '01 何の成長率か' as section,
    'revenue' as metric, 'actual' as value_type, actual_period as period, null::varchar as scope,
    null::varchar as comparison_basis, '四半期の報告値（比較なし）' as rate_basis,
    round(actual_revenue_usd_billion * 1000, 0) as value_number, null::varchar as value_text,
    '100万米ドル' as unit_label, false as approx, null::varchar as source_wording, null::varchar as source_url,
    false as verified, 'unverified_no_source_hash' as verification_status, schema_version, verified_on as as_of
from s
union all
select 'actual_revenue_qoq', 1, 2, '01 何の成長率か', 'revenue_growth', 'actual', actual_period, null, null,
    'QoQ（前四半期比）', actual_revenue_qoq_pct, null, '%', false, null, null, false, 'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'actual_revenue_yoy', 1, 3, '01 何の成長率か', 'revenue_growth', 'actual', actual_period, null, null,
    'YoY（前年同期比）', actual_revenue_yoy_pct, null, '%', false, null, null, false, 'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'issuer_revenue_growth', 1, 4, '01 何の成長率か', 'revenue_growth', 'issuer_target', long_term_period, revenue_growth_scope,
    revenue_growth_comparison_basis, rate_basis_ja, null, revenue_growth_text, '%', false, revenue_growth_wording, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'bit_growth_relation', 1, 5, '01 何の成長率か', 'bit_growth', 'issuer_qualifier', long_term_period, bit_scope,
    null, null, null, bit_growth_wording, null, false, bit_growth_wording, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'disclosed_driver_' || driver_n, 2, 5 + driver_n, '02 成長の要因', 'disclosed_driver', 'disclosure', actual_period,
    null, null, null, null, driver_text, null, false, null, null, false, 'unverified_no_source_hash', s.schema_version, s.verified_on
from disclosed_drivers, s
union all
select 'gross_margin', 3, 1, '03 長期モデルの経済性', 'non_gaap_gross_margin', 'issuer_target', long_term_period, null,
    null, 'non-GAAP（発行体の長期モデル目標）', gross_margin_pct, null, '%（売上比）', true, null, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'operating_margin', 3, 2, '03 長期モデルの経済性', 'non_gaap_operating_margin', 'issuer_target', long_term_period, null,
    null, 'non-GAAP（発行体の長期モデル目標）', operating_margin_pct, null, '%（売上比）', true, null, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'operating_expense', 3, 3, '03 長期モデルの経済性', 'operating_expense', 'issuer_target', long_term_period, null,
    null, '発行体の長期モデル目標', operating_expense_pct, null, '%（売上比）', true, null, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'adjusted_fcf_margin', 3, 4, '03 長期モデルの経済性', 'adjusted_free_cash_flow_margin', 'issuer_target', long_term_period, null,
    null, 'non-GAAP（発行体の長期モデル目標）', adjusted_fcf_margin_pct, null, '%（売上比）', true, null, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'excess_cash_return', 3, 5, '03 長期モデルの経済性', 'excess_cash_return_after_business_investment', 'issuer_target', long_term_period, null,
    null, '発行体の長期モデル目標', excess_cash_return_pct, null, '%（事業投資後の超過現金）', false, null, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'signed_customers', 4, 1, '04 契約化された持続性', 'signed_customers', 'issuer_fact', null, null,
    null, null, customers_signed, null, '社', false, null, null, false, 'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'fy2027_contracted_share', 4, 2, '04 契約化された持続性', 'contracted_bit_share', 'issuer_target', 'FY2027', fy2027_scope,
    null, '発行体の契約カバー率', fy2027_coverage_pct, null, '%（bit出荷のうち契約枠）', true, null, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'fy2028_contracted_share', 4, 3, '04 契約化された持続性', 'contracted_bit_share', 'issuer_qualifier', 'FY2028', fy2028_coverage_scope,
    null, '発行体の契約カバー率', null, fy2028_coverage_text, null, false, fy2028_coverage_text, null, false,
    'unverified_no_source_hash', schema_version, verified_on
from s
union all
select 'source_' || source_n, 5, 100 + source_n, '05 一次資料', 'primary_source', 'source', published_on, null,
    null, null, null, publisher || ' / ' || source_type, null, false, null, url, false, 'source_link_only', s.schema_version, s.verified_on
from sources, s
