{% set input_path = var('sandisk_policy_input', var('repo_root') ~ '/data/financial_analysis/sandisk-long-term-financial-model-2026.json') %}

-- One row for the issuer's Investor Day capture. Wording and units stay as the issuer stated them;
-- the mart decides how each value is displayed.
with document as (
    select content::json as doc
    from read_text('{{ input_path | replace("'", "''") }}')
)
select
    doc,
    json_extract_string(doc, '$.schema_version') as schema_version,
    cast(json_extract_string(doc, '$.provenance.verified_on') as date) as verified_on,
    json_extract_string(doc, '$.long_term_financial_model.period') as long_term_period,
    json_extract_string(doc, '$.long_term_financial_model.revenue_growth.value') as revenue_growth_text,
    json_extract_string(doc, '$.long_term_financial_model.revenue_growth.scope') as revenue_growth_scope,
    json_extract_string(doc, '$.long_term_financial_model.revenue_growth.rate_basis') as revenue_growth_rate_basis,
    json_extract_string(doc, '$.long_term_financial_model.revenue_growth.comparison_basis') as revenue_growth_comparison_basis,
    json_extract_string(doc, '$.long_term_financial_model.revenue_growth.source_wording') as revenue_growth_wording,
    json_extract_string(doc, '$.long_term_financial_model.bit_growth_relation.scope') as bit_growth_scope,
    json_extract_string(doc, '$.long_term_financial_model.bit_growth_relation.source_wording') as bit_growth_wording,
    json_extract_string(doc, '$.actual_growth_context.q3_fy2026.period') as actual_period,
    cast(json_extract_string(doc, '$.actual_growth_context.q3_fy2026.revenue_usd_billion') as double) as actual_revenue_usd_billion,
    cast(json_extract_string(doc, '$.actual_growth_context.q3_fy2026.revenue_qoq_growth_pct') as double) as actual_revenue_qoq_pct,
    cast(json_extract_string(doc, '$.actual_growth_context.q3_fy2026.revenue_yoy_growth_pct') as double) as actual_revenue_yoy_pct,
    from_json(json_extract(doc, '$.actual_growth_context.q3_fy2026.driver_disclosure'), '["VARCHAR"]') as actual_drivers,
    cast(json_extract_string(doc, '$.long_term_financial_model.non_gaap_gross_margin.approx_value') as double) as gross_margin_pct,
    cast(json_extract_string(doc, '$.long_term_financial_model.non_gaap_operating_margin.approx_value') as double) as operating_margin_pct,
    cast(json_extract_string(doc, '$.long_term_financial_model.operating_expense.approx_value') as double) as operating_expense_pct,
    cast(json_extract_string(doc, '$.long_term_financial_model.adjusted_free_cash_flow_margin.approx_value') as double) as adjusted_fcf_margin_pct,
    cast(json_extract_string(doc, '$.long_term_financial_model.excess_cash_return_after_business_investment.value') as double) as excess_cash_return_pct,
    cast(json_extract_string(doc, '$.new_business_model.customers_signed') as integer) as customers_signed,
    cast(json_extract_string(doc, '$.new_business_model.fy2027_bit_shipments_covered.approx_value') as double) as fy2027_coverage_pct,
    json_extract_string(doc, '$.new_business_model.fy2027_bit_shipments_covered.scope') as fy2027_coverage_scope,
    json_extract_string(doc, '$.new_business_model.fy2028_bit_shipments_covered.value') as fy2028_coverage_text,
    json_extract_string(doc, '$.new_business_model.fy2028_bit_shipments_covered.scope') as fy2028_coverage_scope
from document
