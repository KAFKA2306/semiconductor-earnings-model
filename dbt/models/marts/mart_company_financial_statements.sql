{% set export_path = var('financial_statements_export', '') %}
{{ config(post_hook=[
    "copy (select * from {{ this }} order by company_id, current_end, statement) to '" ~
      (export_path | replace("'", "''")) ~ "' (format json, array true)"
] if export_path else []) }}

with raw as (
    select * from {{ ref('stg_earnings_ledger__statement_facts') }}
    where disclosure_status is distinct from 'not_disclosed'
), rollup_components(target_concept, source_concept) as (
    values
    ('operating_expenses', 'research_and_development'),
    ('operating_expenses', 'selling_general_admin'),
    ('operating_expenses', 'other_operating_expense'),
    ('other_income', 'interest_income'),
    ('other_income', 'interest_expense'),
    ('other_income', 'other_nonoperating_income'),
    ('other_income', 'equity_method_income')
), calculated as (
    select r.* exclude (concept, value), c.target_concept as concept, sum(r.value) as value
    from raw r join rollup_components c on r.statement = 'PL' and r.concept = c.source_concept
    group by all
    having count(distinct r.concept) = (
        select count(*) from rollup_components where target_concept = c.target_concept
    )
), income_bridge as (
    select r.* exclude (concept, value), 'other_income' as concept,
        max(value) filter (where concept = 'profit_before_income_tax')
        - max(value) filter (where concept = 'operating_income') as value
    from raw r
    where statement = 'PL' and concept in ('profit_before_income_tax', 'operating_income')
    group by all
    having count(distinct concept) = 2
), operating_expenses_bridge as (
    select r.* exclude (concept, value), 'operating_expenses' as concept,
        max(value) filter (where concept = 'gross_profit')
        - max(value) filter (where concept = 'operating_income') as value
    from raw r
    where statement = 'PL' and concept in ('gross_profit', 'operating_income')
    group by all
    having count(distinct concept) = 2
), facts as (
    select *, false as is_derived from raw
    union all by name
    select *, true as is_derived from calculated c
    where not exists (
        select 1 from raw r where r.source_id = c.source_id and r.end = c.end and r.concept = c.concept
    )
    union all by name
    select *, true as is_derived from operating_expenses_bridge b
    where not exists (
        select 1 from raw r where r.source_id = b.source_id and r.end = b.end and r.concept = b.concept
    ) and not exists (
        select 1 from calculated c where c.source_id = b.source_id and c.end = b.end and c.concept = b.concept
    )
    union all by name
    select *, true as is_derived from income_bridge b
    where not exists (
        select 1 from raw r where r.source_id = b.source_id and r.end = b.end and r.concept = b.concept
    ) and not exists (
        select 1 from calculated c where c.source_id = b.source_id and c.end = b.end and c.concept = b.concept
    )
), line_map(statement, ord, concept, label, role, sign) as (
    values
    ('PL', 1, 'revenue', '売上高', 'revenue', 1),
    ('PL', 2, 'cost_of_revenue', '売上原価', 'component', -1),
    ('PL', 3, 'other_operating_income', 'その他の営業収益', 'component', 1),
    ('PL', 4, 'operating_expenses', '営業費用', 'component', -1),
    ('PL', 5, 'operating_income', '営業利益', 'subtotal', 1),
    ('PL', 6, 'other_income', 'その他損益（純額）', 'component', 1),
    ('PL', 7, 'income_tax', '法人税費用', 'component', -1),
    ('PL', 8, 'discontinued_net_income', '非継続事業の損益（税引後）', 'component', 1),
    ('PL', 9, 'net_income', '純利益', 'profit', 1),
    ('BS', 1, 'assets', '資産合計', 'assets', 1),
    ('BS', 2, 'receivables', '&emsp;うち売掛金（純額）', 'detail', 1),
    ('BS', 3, 'net_property_equipment', '&emsp;うち有形固定資産（純額）', 'detail', 1),
    ('BS', 4, 'liabilities', '負債合計', 'liabilities', 1),
    ('BS', 5, 'long_term_debt', '&emsp;うち長期借入債務', 'detail', 1),
    ('BS', 6, 'customer_contract_liabilities_noncurrent', '&emsp;うち長期の顧客契約負債', 'detail', 1),
    ('BS', 7, 'equity', '株主資本', 'equity', 1),
    ('BS', 7, 'equity_total', '純資産合計', 'equity', 1),
    ('CF', 1, 'opening_cash', '期首現金及び現金同等物', 'opening', 1),
    ('CF', 2, 'operating_cf', '営業CF', 'operating', 1),
    ('CF', 3, 'investing_cf', '投資CF', 'investing', 1),
    ('CF', 4, 'capital_purchases', '&emsp;うち設備・無形資産の取得', 'detail', 1),
    ('CF', 4, 'property_equipment_purchases', '&emsp;うち有形固定資産の取得', 'detail', 1),
    ('CF', 5, 'financing_cf', '財務CF', 'financing', 1),
    ('CF', 6, 'stock_repurchases', '&emsp;うち自社株買い', 'detail', 1),
    ('CF', 7, 'fx_cash_effect', '為替換算の影響', 'other', 1),
    ('CF', 8, 'cash_consolidation_scope_effect', '新規連結による現金の増加', 'other', 1),
    ('CF', 9, 'cash_held_for_sale_reclassification', '売却目的保有への現金の振替', 'other', 1),
    ('CF', 10, 'closing_cash', '期末現金及び現金同等物', 'closing', 1)
), paired as (
    select f.company_id, f.company_name, f.fiscal_period, f.current_end,
        f.currency, f.accounting_standard, f.scope, f.source_form, f.assurance, f.source_id, f.source_date,
        f.source_url, f.update_url, f.update_note, m.statement, m.ord, m.concept,
        case when m.concept = 'equity' and f.accounting_standard = 'J-GAAP'
            then '純資産合計' else m.label end as label, m.role, f.cash_scope, f.source_unit, f.unit_scale, f.source_decimal_places,
        bool_or(f.is_derived) as is_derived,
        max(concat_ws('〜', cast(f.start as varchar), cast(f.end as varchar))) filter (where f.end = f.current_end) as current_label,
        max(concat_ws('〜', cast(f.start as varchar), cast(f.end as varchar))) filter (where f.end <> f.current_end) as prior_label,
        (max(f.value * m.sign) filter (where f.end = f.current_end)) as current_value,
        (max(f.value * m.sign) filter (where f.end <> f.current_end)) as prior_value
    from facts f
    join line_map m using (statement, concept)
    where (f.currency in ('USD', 'KRW') or (f.currency in ('JPY', 'TWD', 'EUR') and f.assurance = '監査済み'))
      and (f.source_unit = 'million' or (f.currency in ('USD', 'TWD') and f.source_unit = 'thousand'))
      and f.end in (f.current_end, case when m.statement = 'BS' then f.prior_fiscal_end else f.prior_year_end end)
    group by all
), presentation_amounts as (
    select * replace (
      (current_value * unit_scale * case when currency = 'JPY' then 0.00000001 else 0.000001 end)::decimal(23, 3) as current_value,
      (prior_value * unit_scale * case when currency = 'JPY' then 0.00000001 else 0.000001 end)::decimal(23, 3) as prior_value)
    from paired
), presentation as (
    select * exclude (label),
        label || case
            when statement = 'CF' and role in ('opening','closing') and cash_scope = 'cash_equivalents_restricted'
                then '（制限付き現金を含む）'
            when is_derived then '（算定値）'
            else '' end as label,
        current_value - prior_value as delta,
        case when statement = 'CF' and role not in ('opening', 'closing') and current_value > 0 then '+' else '' end
          || coalesce(case when currency = 'JPY' then format('{:,.2f}', current_value)
            when currency = 'EUR' then format('{:,.{}f}', current_value, coalesce(source_decimal_places, 1)::integer)
            when source_unit = 'thousand' then format('{:,.3f}', current_value)
            else format('{:,}', current_value::bigint) end, '—') as current_text,
        case when statement = 'CF' and role not in ('opening', 'closing') and prior_value > 0 then '+' else '' end
          || coalesce(case when currency = 'JPY' then format('{:,.2f}', prior_value)
            when currency = 'EUR' then format('{:,.{}f}', prior_value, coalesce(source_decimal_places, 1)::integer)
            when source_unit = 'thousand' then format('{:,.3f}', prior_value)
            else format('{:,}', prior_value::bigint) end, '—') as prior_text
    from presentation_amounts
), chart_offsets as (
    select *,
        coalesce(sum(current_value) filter (
            where role in ('revenue','component','opening','operating','investing','financing','other')
        ) over chart_previous, 0) as waterfall_start,
        coalesce(sum(current_value) filter (
            where role in ('liabilities','equity','mezzanine') and current_value >= 0
        ) over chart_previous, 0) as current_positive_start,
        coalesce(sum(current_value) filter (
            where role in ('liabilities','equity','mezzanine') and current_value < 0
        ) over chart_previous, 0) as current_negative_start,
        coalesce(sum(prior_value) filter (
            where role in ('liabilities','equity','mezzanine') and prior_value >= 0
        ) over chart_previous, 0) as prior_positive_start,
        coalesce(sum(prior_value) filter (
            where role in ('liabilities','equity','mezzanine') and prior_value < 0
        ) over chart_previous, 0) as prior_negative_start
    from presentation
    window chart_previous as (
        partition by company_id, company_name, fiscal_period, current_end, currency,
            accounting_standard, scope, source_form, assurance, source_id, source_date,
            source_url, update_url, update_note, statement
        order by ord rows between unbounded preceding and 1 preceding
    )
), chart_positions as (
    select *,
        case
            when role in ('revenue','profit','opening','closing','assets') then 0
            when role in ('liabilities','equity','mezzanine') then
                case when current_value >= 0 then current_positive_start else current_negative_start end
            else waterfall_start
        end as chart_current_start,
        case
            when role = 'assets' then 0
            when role in ('liabilities','equity','mezzanine') then
                case when prior_value >= 0 then prior_positive_start else prior_negative_start end
        end as chart_prior_start,
        case
            when role in ('revenue', 'opening') then 'opening'
            when role in ('component', 'operating', 'investing', 'financing', 'other') then 'movement'
            when role in ('profit', 'closing') then 'closing'
            when role = 'assets' then 'assets'
            when role in ('liabilities', 'equity', 'mezzanine') then 'liabilities_equity'
        end as chart_group
    from chart_offsets
), statements as (
select company_id, company_name, fiscal_period, current_end, currency,
    case currency when 'JPY' then '億円' when 'KRW' then '100万ウォン' when 'TWD' then '100万台湾ドル' when 'EUR' then '100万ユーロ' else '100万米ドル' end as unit,
    accounting_standard, scope, source_form, assurance, source_id, source_date, source_url, update_url, update_note, statement,
    '| 項目 | ' || max(current_label) || ' | ' || max(prior_label) || ' |' || chr(10)
    || '| :--- | ---: | ---: |' || chr(10)
    || string_agg('| ' || label || ' <!-- fin:role=' || role || ' --> | '
        || current_text || ' | ' || prior_text || ' |', chr(10) order by ord) as markdown,
    [max(current_label), max(prior_label)] as dates,
    list(struct_pack(label := label, role := role, display := [current_text, prior_text],
        numbers := [current_value, prior_value]) order by ord) as rows,
    list(struct_pack(concept := concept, label := label, delta := delta) order by ord)
      filter (where concept in ('revenue','net_income','receivables','long_term_debt','net_property_equipment','customer_contract_liabilities_noncurrent','operating_cf','stock_repurchases','property_equipment_purchases')) as changes,
    list(struct_pack(label := label, role := role, chart_group := chart_group,
        is_increase := case when chart_group = 'movement' then current_value >= 0 end,
        starts := [chart_current_start, chart_prior_start],
        ends := [chart_current_start + current_value, chart_prior_start + prior_value]) order by ord)
        filter (where chart_group is not null) as chart_rows,
    case when max(statement) in ('PL','CF') then struct_pack(
        start_value := sum(current_value) filter (where role in ('revenue','component','opening','operating','investing','financing','other')),
        end_value := max(current_value) filter (where role in ('profit','closing'))
    ) end as chart_difference
from chart_positions
group by all
), ranked as (
    select *, current_end = max(current_end) over (partition by company_id) as is_latest
    from statements
)
select * from ranked
