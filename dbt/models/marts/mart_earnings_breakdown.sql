{% set profit_input = var('profit_breakdown_input', '') %}
{% set export_path = var('profit_breakdown_export', '') %}
{% set export_query %}
    copy (
        with snapshot as (
            select content::json as doc
            from read_text('{{ profit_input | replace("'", "''") }}')
        ), companies as (
            select c.key::int as ord, c.value as company
            from snapshot, lateral json_each(case when json_type(doc, '$.companies') = 'ARRAY'
                then doc->'companies' else error('Missing SEC companies array') end) c
        ), by_issuer as (
            select company_id, list(record order by period_end desc) as breakdowns
            from {% raw %}{{ this }}{% endraw %}
            group by company_id
        ), augmented as (
            select list(json_merge_patch(company, json_object('earnings_breakdowns', breakdowns)) order by ord) as companies
            from companies left join by_issuer on (company->>'id') = company_id
        )
        select json_merge_patch(doc, json_object('companies', augmented.companies, 'content_hash', null)) as payload
        from snapshot cross join augmented
    ) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if profit_input and export_path else []) }}

-- One filed, recast quarterly comparison. Market revenue and segment profit are different axes.
with line_map(statement, ord, concept, label, fact_qname, fact_axes) as (
    values
    ('market_revenue', 1, 'data_center', 'Data Center', 'us-gaap:Revenues', 'srt:ProductOrServiceAxis=nvda:DataCenterMember'),
    ('market_revenue', 2, 'hyperscale', 'Hyperscale', 'us-gaap:Revenues', 'srt:ProductOrServiceAxis=nvda:HyperscaleMember'),
    ('market_revenue', 3, 'acie', 'AI Clouds, Industrial, & Enterprise', 'us-gaap:Revenues', 'srt:ProductOrServiceAxis=nvda:AICloudsIndustrialEnterpriseMember'),
    ('market_revenue', 4, 'edge_computing', 'Edge Computing', 'us-gaap:Revenues', 'srt:ProductOrServiceAxis=nvda:EdgeComputingMember'),
    ('market_revenue', 5, 'consolidated_revenue', '連結売上高', 'us-gaap:Revenues', ''),
    ('segment_operating_income', 1, 'compute_networking', 'Compute & Networking', 'us-gaap:OperatingIncomeLoss', 'srt:ConsolidationItemsAxis=us-gaap:OperatingSegmentsMember|us-gaap:StatementBusinessSegmentsAxis=nvda:ComputeAndNetworkingSegmentMember'),
    ('segment_operating_income', 2, 'graphics', 'Graphics', 'us-gaap:OperatingIncomeLoss', 'srt:ConsolidationItemsAxis=us-gaap:OperatingSegmentsMember|us-gaap:StatementBusinessSegmentsAxis=nvda:GraphicsSegmentMember'),
    ('segment_operating_income', 3, 'segment_total', 'セグメント営業利益 小計', 'us-gaap:OperatingIncomeLoss', 'srt:ConsolidationItemsAxis=us-gaap:OperatingSegmentsMember'),
    ('segment_operating_income', 4, 'stock_comp', '株式報酬費用', 'us-gaap:AllocatedShareBasedCompensationExpense', 'srt:ConsolidationItemsAxis=us-gaap:CorporateNonSegmentMember'),
    ('segment_operating_income', 5, 'unallocated', '未配賦営業費用', 'nvda:UnallocatedCorporateOperatingExpendituresAndOtherExpenses', 'srt:ConsolidationItemsAxis=us-gaap:CorporateNonSegmentMember'),
    ('segment_operating_income', 6, 'acquisition', '買収関連その他費用', 'nvda:AcquisitionRelatedAndOtherCosts', 'srt:ConsolidationItemsAxis=us-gaap:CorporateNonSegmentMember'),
    ('segment_operating_income', 7, 'consolidated_operating_income', '連結営業利益', 'us-gaap:OperatingIncomeLoss', '')
), inputs as (
    select f.*, m.ord, m.label,
        coalesce(f.fact_qname = m.fact_qname and f.fact_axes = m.fact_axes
            and regexp_full_match(f.fact_id, 'f-[0-9]+')
            and regexp_full_match(f.fact_context, 'c-[0-9]+')
            and f.value is not null and f.value = trunc(f.value)
            and date_diff('day', f.start::date, f.end::date) between 80 and 100
            and f.end in (f.current_end, f.prior_year_end), false) as valid
    from {{ ref('stg_earnings_ledger__statement_facts') }} f
    left join line_map m using (statement, concept)
    where f.comparison_basis is not null
), periods as (
    select company_id, fiscal_period, source_id, source_date, source_url, source_sha256,
        retrieved_at, comparison_basis, source_form, currency, source_unit, accounting_standard, scope,
        current_end, prior_year_end, "end" as period_end, min(start) as period_start,
        map(list(concept), list(value::bigint)) as v,
        list(struct_pack(
            statement := statement, ord := ord, concept := concept, label := label,
            value := value::bigint, url := source_url || '#' || fact_id, xbrl_context := fact_context
        ) order by statement, ord) as lines
    from inputs
    group by all
    having case when count(*) = (select count(*) from line_map)
        and count(distinct concept) = count(*) and count(distinct fact_id) = count(*)
        and count(distinct start) = 1 and bool_and(valid)
        then true else error('Invalid filing breakdown: duplicate, incomplete, or mismatched context') end
), checks as (
    select *,
        case when comparison_basis = 'same_filing_recast' and source_form = '10-Q'
            and currency = 'USD' and source_unit = 'million' and accounting_standard = 'US GAAP'
            and scope = '連結' and regexp_full_match(source_sha256, '[a-f0-9]{64}')
            and regexp_full_match(source_id, '[0-9]{10}-[0-9]{2}-[0-9]{6}')
            and contains(source_url, '/' || replace(source_id, '-', '') || '/')
            and source_date::date >= current_end::date and retrieved_at is not null
            and date_diff('day', prior_year_end::date, current_end::date) between 350 and 380
            and v['hyperscale'] + v['acie'] = v['data_center']
            and v['data_center'] + v['edge_computing'] = v['consolidated_revenue']
            and v['compute_networking'] + v['graphics'] = v['segment_total']
            and v['segment_total'] + v['stock_comp'] + v['unallocated'] + v['acquisition'] = v['consolidated_operating_income']
        then true else error('Filing breakdown does not reconcile to consolidated figures') end as reconciled
    from periods
), presence as (
    select *, case when count(*) over(partition by company_id, source_id, current_end) = 2
                   then period_end else error('Filing breakdown requires two exact quarters') end as required_period_end
    from checks
), matched as (
    select c.*, p.period_start as prior_start, p.v as prior_v, p.lines as prior_lines
    from presence c left join presence p on c.company_id = p.company_id and c.source_id = p.source_id
        and c.source_url = p.source_url and c.source_sha256 = p.source_sha256
        and c.current_end = p.current_end and c.prior_year_end = p.period_end
    where c.required_period_end = c.current_end
      and case when c.reconciled and p.reconciled then true
               else error('Filing breakdown needs two quarters from the same filed comparison') end
)
select company_id, current_end::date as period_end,
    json_object(
        'fiscal_period', fiscal_period, 'currency', currency, 'unit', 'USD M',
        'accounting_standard', accounting_standard, 'scope', scope, 'comparison_basis', comparison_basis,
        'current_period', json_object('start', period_start, 'end', current_end),
        'prior_period', json_object('start', prior_start, 'end', prior_year_end),
        'source', json_object('form', source_form, 'accession', source_id, 'filed', source_date,
            'url', source_url, 'sha256', source_sha256, 'retrieved_at', retrieved_at,
            'filing_index_url', regexp_replace(source_url, '[^/]+$', source_id || '-index.htm')),
        'market_revenue', rows.markets, 'segment_operating_income', rows.segments,
        'data_center_share_of_growth_pct', round(100.0 *
            (v['data_center'] - prior_v['data_center']) /
            nullif(v['consolidated_revenue'] - prior_v['consolidated_revenue'], 0), 1),
        'limits', json_object('data_center_operating_income', null, 'customer_capex_to_revenue', null,
            'data_center_operating_income_reason', 'not_disclosed_by_market_platform',
            'customer_capex_to_revenue_reason', 'no_direct_customer_capex_to_revenue_reconciliation')
    ) as record
from matched,
lateral (
    select
        list(line order by ord) filter (where statement = 'market_revenue') as markets,
        list(line order by ord) filter (where statement = 'segment_operating_income') as segments
    from (
        select a.statement, a.ord, struct_pack(
            concept := a.concept, label := a.label, current := a.value, prior := p.value, delta := a.value - p.value,
            current_source := a.url, prior_source := p.url,
            current_context := a.xbrl_context, prior_context := p.xbrl_context
        ) as line
        from unnest(lines) n(a) join unnest(prior_lines) q(p) on a.concept = p.concept
    )
) rows
