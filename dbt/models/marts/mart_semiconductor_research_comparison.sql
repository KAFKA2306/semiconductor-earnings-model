-- depends_on: {{ ref('mart_semiconductor_product_demand_inputs') }}
-- depends_on: {{ ref('mart_semiconductor_2031_scenarios') }}
-- depends_on: {{ ref('mart_semiconductor_value_chain_stage_coverage') }}
{% set resilience_path = var('semiconductor_research_resilience', '') %}
{% set profit_path = var('semiconductor_research_profit', '') %}
{% set benchmark_path = var('semiconductor_research_benchmark', '') %}
{% set export_path = var('semiconductor_research_export', '') %}
{% set export_query %}
copy (
    with rows as (select * from {% raw %}{{ this }}{% endraw %}),
    benchmark as (
        select content::json as data from read_text('{{ benchmark_path | replace("'", "''") }}')
    ), benchmark_counts as (
        select data as document,
            case when json_type(data->'platforms') = 'ARRAY' then json_array_length(data->'platforms')
                 else error('benchmark platforms must be an array') end as platforms,
            case when json_type(data->'implementation_target'->'implemented') = 'ARRAY'
                 then json_array_length(data->'implementation_target'->'implemented')
                 else error('benchmark implemented capabilities must be an array') end as implemented,
            case when json_type(data->'implementation_target'->'remaining') = 'ARRAY'
                 then json_array_length(data->'implementation_target'->'remaining')
                 else error('benchmark remaining capabilities must be an array') end as remaining
        from benchmark
    ),
    companies as (
        select entity_id, min(ordinal) as first_ordinal, last(record order by ordinal) as record
        from rows where kind = 'company' group by entity_id
    ), classifications as (
        select entity_id, last(record order by ordinal) as record
        from rows where kind = 'classification' group by entity_id
    ), issue_336 as (
        select struct_pack(
            company_research_coverage := (
                select coalesce(list(to_json(r) order by r.scope_ordinal), []::json[])
                from {% raw %}{{ ref('mart_semiconductor_company_research_coverage') }}{% endraw %} r
            ),
            product_demand_inputs := (
                select coalesce(list(to_json(r) order by r.scope_ordinal, r.entity_id,
                    r.demand_type, r.metric_id, r.product_or_segment), []::json[])
                from {% raw %}{{ ref('mart_semiconductor_product_demand_inputs') }}{% endraw %} r
            ),
            scenarios_2031 := (
                select coalesce(list(to_json(r) order by r.scope_ordinal, r.entity_id, r.scenario), []::json[])
                from {% raw %}{{ ref('mart_semiconductor_2031_scenarios') }}{% endraw %} r
            ),
            value_chain_stage_coverage := (
                select coalesce(list(to_json(r) order by r.value_chain_stage), []::json[])
                from {% raw %}{{ ref('mart_semiconductor_value_chain_stage_coverage') }}{% endraw %} r
            )
        ) as detail
    )
    select (
        select coalesce(list(
            case when r.record is null then c.record else to_json(map_concat(
                c.record::map(varchar, json), (r.record->'fields')::map(varchar, json))) end
            order by c.first_ordinal), [])
        from companies c left join classifications r using (entity_id)
    ) as companies,
        coalesce(list(record order by entity_id, ordinal) filter (where kind = 'group'), []) as peer_groups,
        any_value(record) filter (where kind = 'source_api_hashes') as source_api_hashes,
        (select document from benchmark_counts) as benchmark,
        struct_pack(
            company_count := (select count(*) from companies),
            reported_fact_count := count(*) filter (where kind = 'db_reported_facts'),
            derived_metric_count := count(*) filter (where kind = 'db_derived_metrics'),
            evaluation_count := count(*) filter (where kind = 'db_evaluations'),
            evidence_edge_count := count(*) filter (where kind = 'db_evidence_edges'),
            benchmark_platform_count := (select platforms from benchmark_counts),
            implemented_capability_count := (select implemented from benchmark_counts),
            remaining_capability_count := (select remaining from benchmark_counts),
            classification_counts := map(list(entity_id order by entity_id) filter (where kind = 'count'),
            list(record order by entity_id) filter (where kind = 'count')),
            issue_336_company_coverage_count := (select len(detail.company_research_coverage) from issue_336),
            issue_336_product_demand_input_count := (select len(detail.product_demand_inputs) from issue_336),
            issue_336_2031_scenario_count := (select len(detail.scenarios_2031) from issue_336),
            issue_336_value_chain_stage_count := (select len(detail.value_chain_stage_coverage) from issue_336)
        ) as summary,
        struct_pack(
            entities := coalesce(list(record order by ordinal) filter (where kind = 'db_entities'), []),
            reported_facts := coalesce(list(record order by ordinal) filter (where kind = 'db_reported_facts'), []),
            derived_metrics := coalesce(list(record order by ordinal) filter (where kind = 'db_derived_metrics'), []),
            evaluations := coalesce(list(record order by ordinal) filter (where kind = 'db_evaluations'), []),
            evidence_edges := coalesce(list(record order by ordinal) filter (where kind = 'db_evidence_edges'), [])
        ) as database,
        (select detail from issue_336) as issue_336
    from rows
) to '{{ export_path | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(post_hook=[export_query] if export_path else []) }}

with source as materialized (
    {% if resilience_path and profit_path %}
    select
        case when json_type(resilience->'companies') = 'ARRAY'
             then resilience->'companies' else error('resilience companies must be an array') end as annual,
        case when json_type(profit->'companies') = 'ARRAY'
             then profit->'companies' else error('profit companies must be an array') end as quarterly,
        case when json_exists(resilience, '$.content_hash') and json_exists(profit, '$.content_hash')
            then json_object('resilience', resilience->'content_hash', 'profit', profit->'content_hash')
            else error('research input is missing a content_hash') end as hashes
    from (
        select r.content::json as resilience, p.content::json as profit
        from read_text('{{ resilience_path | replace("'", "''") }}') r
        cross join read_text('{{ profit_path | replace("'", "''") }}') p
    )
    {% else %}
    select null::json as annual, null::json as quarterly, null::json as hashes where false
    {% endif %}
), profit as (
    select coalesce(p.value->>'research_entity_id', p.value->>'id') as id,
        case when p.value->>'research_entity_id' is null then p.value->'quarters'
        else (select coalesce(list(json_merge_patch(q.value, json_object(
            'revenue', json_merge_patch(q.value->'revenue', json_object('entity_id', p.value->'research_entity_id')),
            'operating_income', json_merge_patch(q.value->'operating_income', json_object('entity_id', p.value->'research_entity_id'))
        )) order by q.key::integer), []::json[])::json
        from json_each(p.value->'quarters') q) end as quarters
    from source, lateral json_each(quarterly) p
    qualify row_number() over (partition by id order by p.key::integer desc) = 1
), resilience_entities as (
    select r.key::integer as ordinal,
        coalesce(r.value->>'research_entity_id', r.value->>'id') as id,
        r.value->>'name' as name,
        r.value->>'ticker' as ticker,
        coalesce(r.value->>'cik', 'None') as cik,
        r.value->>'role' as role,
        r.value as raw_company
    from source cross join lateral json_each(annual) r
    where json_array_length(coalesce(r.value->'years', '[]'::json)) > 0
), registry_entities_meta as (
    select company.value->>'entity_id' as entity_id, company.value->>'cik' as cik
    from read_text('{{ var("repo_root") | replace("'", "''") }}/data/earnings_ledger/verified_research_sec_backfill_manifest.json') manifest,
        lateral json_each(manifest.content::json, '$.companies') company
    where (company.value->>'identity_verified')::boolean = true
    qualify row_number() over (partition by entity_id order by company.key::integer desc) = 1
), additional_scope as (
    select cov.entity_id,
        cov.scope_ordinal,
        cov.company_name as name,
        coalesce(nullif(cov.primary_ticker, ''), split_part(cov.entity_id, ':', 2)) as ticker,
        meta.cik,
        case when cov.value_chain_stage = 'equipment' then 'semiconductor-equipment'
            else 'semiconductor' end as role
    from {{ ref('mart_semiconductor_company_research_coverage') }} cov
    left join registry_entities_meta meta using (entity_id)
    where exists (select 1 from source)
      and cov.annual_revenue_status = 'covered'
      and cov.entity_id not in (select id from resilience_entities)
      and cov.entity_id not in (select 'US:' || upper(ticker) from resilience_entities where ticker is not null)
), sec_rev_annual as (
    select entity_id, period_end, period_start, value, unit, concept, document_type, accession_number, source_url,
        filed_date, source_payload_sha256, taxonomy
    from {{ ref('mart_verified_revenue_actuals') }}
    where entity_id in (select entity_id from additional_scope)
      and document_type in ('10-K', '20-F', '40-F')
      and fiscal_period = 'FY'
      and duration_days between 330 and 380
      and value is not null
    qualify row_number() over (
        partition by entity_id, period_end
        order by filed_date desc, accession_number desc, evidence_id desc
    ) = 1
), sec_fin_annual as (
    select entity_id, period_end, metric, value, unit, concept, document_type, accession_number,
        coalesce(nullif(filing_url, ''), source_url) as source_url, period_start, formula
    from {{ ref('int_verified_sec_financial_actuals') }}
    where entity_id in (select entity_id from additional_scope)
      and document_type in ('10-K', '20-F', '40-F')
      and fiscal_period = 'FY'
      and duration_days between 330 and 380
      and value is not null
    qualify row_number() over (
        partition by entity_id, period_end, metric
        order by filed_date desc, accession_number desc, evidence_id desc
    ) = 1
), sec_fin_pivoted as (
    select entity_id, period_end,
        max(case when metric = 'operating_income' then json_object(
            'reported_value', value, 'unit', unit, 'fact_tag', concept,
            'period_start', period_start, 'period_end', period_end,
            'form', document_type, 'accession', accession_number, 'source_url', source_url) end) as operating_income,
        max(case when metric = 'operating_cash_flow' then json_object(
            'reported_value', value, 'unit', unit, 'fact_tag', concept,
            'period_start', period_start, 'period_end', period_end,
            'form', document_type, 'accession', accession_number, 'source_url', source_url) end) as operating_cash_flow,
        max(case when metric = 'capital_expenditures' then json_object(
            'reported_value', value, 'unit', unit, 'fact_tag', concept,
            'period_start', period_start, 'period_end', period_end,
            'form', document_type, 'accession', accession_number, 'source_url', source_url) end) as capital_expenditures,
        max(case when metric = 'free_cash_flow' then json_object(
            'reported_value', value, 'unit', unit, 'period_start', period_start, 'period_end', period_end,
            'derivation', coalesce(formula, 'operating cash flow - absolute capital expenditures')) end) as free_cash_flow
    from sec_fin_annual
    group by entity_id, period_end
), jp_ir_entity_map as (
    select * from (values
        ('tokyo-electron', 'JP:8035'),
        ('advantest', 'JP:6857'),
        ('disco', 'JP:6146'),
        ('kioxia-holdings', 'JP:285A'),
        ('tsmc', 'US:TSM')
    ) m(company_id, entity_id)
), jp_ir_raw as (
    select m.entity_id,
        f."end" as period_end,
        f.start as period_start,
        f.concept, f.source_tag, f.source_locator,
        f.currency as unit,
        f.source_form as form,
        f.source_id as accession,
        f.source_url,
        f.source_sha256,
        (f.value * f.unit_scale)::decimal(38, 4) as scaled_value,
        f.source_date
    from {{ ref('stg_earnings_ledger__statement_facts') }} f
    join jp_ir_entity_map m using (company_id)
    where m.entity_id in (select entity_id from additional_scope)
      and f."end" in (f.current_end, f.prior_year_end)
      and ((f.statement in ('PL', 'CF') and date_diff('day', f.start::date, f."end"::date) between 330 and 400)
        or (f.statement = 'BS' and f.start is null))
      and f.concept in ('revenue', 'operating_income', 'operating_cf', 'property_equipment_purchases',
          'cash_and_cash_equivalents', 'liabilities', 'current_portion_long_term_borrowings',
          'noncurrent_bonds', 'long_term_borrowings', 'retained_earnings')
      and f.value is not null
      and f.disclosure_status is distinct from 'not_disclosed'
      and nullif(trim(f.source_id), '') is not null and f.source_url like 'https://%'
      and length(f.source_sha256) = 64 and nullif(trim(f.currency), '') is not null
    qualify row_number() over (
        partition by m.entity_id, f."end", f.concept
        order by f.source_date desc, f.source_url desc
    ) = 1
), jp_ir_years as (
    select entity_id, period_end,
        max(case when concept = 'revenue' then json_object(
            'reported_value', scaled_value, 'unit', unit, 'fact_tag', coalesce(source_tag, 'ir:' || concept),
            'taxonomy', case when starts_with(source_tag, 'ifrs-full:') then 'ifrs-full' end, 'source_locator', source_locator,
            'period_start', period_start, 'period_end', period_end,
            'form', form, 'accession', accession, 'source_url', source_url,
            'filed', source_date, 'source_payload_sha256', source_sha256) end) as revenue,
        max(case when concept = 'operating_income' then json_object(
            'reported_value', scaled_value, 'unit', unit, 'fact_tag', coalesce(source_tag, 'ir:' || concept),
            'taxonomy', case when starts_with(source_tag, 'ifrs-full:') then 'ifrs-full' end, 'source_locator', source_locator,
            'period_start', period_start, 'period_end', period_end,
            'form', form, 'accession', accession, 'source_url', source_url,
            'filed', source_date, 'source_payload_sha256', source_sha256) end) as operating_income,
        max(case when concept = 'operating_cf' then json_object(
            'reported_value', scaled_value, 'unit', unit, 'fact_tag', coalesce(source_tag, 'ir:' || concept),
            'taxonomy', case when starts_with(source_tag, 'ifrs-full:') then 'ifrs-full' end, 'source_locator', source_locator,
            'period_start', period_start, 'period_end', period_end,
            'form', form, 'accession', accession, 'source_url', source_url,
            'filed', source_date, 'source_payload_sha256', source_sha256) end) as operating_cash_flow,
        max(case when concept = 'property_equipment_purchases' then json_object(
            'reported_value', scaled_value, 'unit', unit, 'fact_tag', coalesce(source_tag, 'ir:' || concept),
            'taxonomy', case when starts_with(source_tag, 'ifrs-full:') then 'ifrs-full' end, 'source_locator', source_locator,
            'period_start', period_start, 'period_end', period_end,
            'form', form, 'accession', accession, 'source_url', source_url,
            'filed', source_date, 'source_payload_sha256', source_sha256) end) as capital_expenditures,
        {% for concept in ['cash_and_cash_equivalents', 'liabilities', 'current_portion_long_term_borrowings',
                           'noncurrent_bonds', 'long_term_borrowings', 'retained_earnings'] %}
        max(case when concept = '{{ concept }}' then json_object(
            'reported_value', scaled_value, 'unit', unit, 'fact_tag', source_tag,
            'taxonomy', case when starts_with(source_tag, 'ifrs-full:') then 'ifrs-full' end,
            'period_end', period_end, 'form', form, 'accession', accession, 'source_url', source_url,
            'filed', source_date, 'source_payload_sha256', source_sha256, 'source_locator', source_locator) end) as {{ concept }},
        {% endfor %}
        max(case when concept = 'operating_cf' then scaled_value end) as ocf_val,
        max(case when concept = 'property_equipment_purchases' then scaled_value end) as capex_val
    from jp_ir_raw
    group by entity_id, period_end
    having max(case when concept = 'revenue' then scaled_value end) is not null
), additional_annual_years as (
    select rev.entity_id, rev.period_end,
        json_strip_nulls(json_object(
            'period_end', rev.period_end,
            'revenue', json_object(
                'reported_value', rev.value, 'unit', rev.unit, 'fact_tag', rev.concept,
                'period_start', rev.period_start, 'period_end', rev.period_end,
                'form', rev.document_type, 'accession', rev.accession_number, 'source_url', rev.source_url,
                'filed', rev.filed_date, 'source_payload_sha256', rev.source_payload_sha256, 'taxonomy', rev.taxonomy),
            'operating_income', fin.operating_income,
            'operating_cash_flow', fin.operating_cash_flow,
            'capital_expenditures', fin.capital_expenditures,
            'free_cash_flow', fin.free_cash_flow
        )) as year_obj
    from sec_rev_annual rev
    left join sec_fin_pivoted fin using (entity_id, period_end)
    union all
    select jp.entity_id, jp.period_end,
        json_strip_nulls(json_object(
            'period_end', jp.period_end,
            'revenue', jp.revenue,
            'operating_income', jp.operating_income,
            'operating_cash_flow', jp.operating_cash_flow,
            'capital_expenditures', jp.capital_expenditures,
            'cash', jp.cash_and_cash_equivalents,
            'liabilities', jp.liabilities,
            'debt_current', jp.current_portion_long_term_borrowings,
            'debt_noncurrent_bonds', jp.noncurrent_bonds,
            'debt_noncurrent_borrowings', jp.long_term_borrowings,
            'retained_earnings', jp.retained_earnings,
            'total_debt', case when jp.current_portion_long_term_borrowings is not null
                and jp.noncurrent_bonds is not null and jp.long_term_borrowings is not null
                and (jp.current_portion_long_term_borrowings->>'accession') = (jp.noncurrent_bonds->>'accession')
                and (jp.noncurrent_bonds->>'accession') = (jp.long_term_borrowings->>'accession')
                and (jp.current_portion_long_term_borrowings->>'source_url') = (jp.noncurrent_bonds->>'source_url')
                and (jp.noncurrent_bonds->>'source_url') = (jp.long_term_borrowings->>'source_url')
                and (jp.current_portion_long_term_borrowings->>'source_payload_sha256') = (jp.noncurrent_bonds->>'source_payload_sha256')
                and (jp.noncurrent_bonds->>'source_payload_sha256') = (jp.long_term_borrowings->>'source_payload_sha256')
                and (jp.current_portion_long_term_borrowings->>'unit') = (jp.noncurrent_bonds->>'unit')
                and (jp.noncurrent_bonds->>'unit') = (jp.long_term_borrowings->>'unit') then json_object(
                'reported_value', (jp.current_portion_long_term_borrowings->>'reported_value')::decimal(38, 4)
                    + (jp.noncurrent_bonds->>'reported_value')::decimal(38, 4)
                    + (jp.long_term_borrowings->>'reported_value')::decimal(38, 4),
                'unit', jp.current_portion_long_term_borrowings->'unit', 'period_end', jp.period_end,
                'source_kind', 'derived_from_reported_facts',
                'definition', 'Bonds and bank borrowings; lease liabilities excluded.',
                'derivation', 'current_borrowings_plus_noncurrent_bonds_plus_noncurrent_borrowings') end,
            'free_cash_flow', case when jp.ocf_val is not null and jp.capex_val is not null
                and (jp.operating_cash_flow->>'accession') = (jp.capital_expenditures->>'accession')
                and (jp.operating_cash_flow->>'source_url') = (jp.capital_expenditures->>'source_url')
                and (jp.operating_cash_flow->>'source_payload_sha256') = (jp.capital_expenditures->>'source_payload_sha256')
                and (jp.operating_cash_flow->>'period_start') = (jp.capital_expenditures->>'period_start')
                and (jp.operating_cash_flow->>'unit') = (jp.capital_expenditures->>'unit') then json_object(
                'reported_value', jp.ocf_val - abs(jp.capex_val),
                'unit', jp.operating_cash_flow->'unit',
                'period_start', jp.operating_cash_flow->'period_start',
                'period_end', jp.period_end,
                'derivation', 'operating cash flow - absolute capital expenditures') end
        )) as year_obj
    from jp_ir_years jp
), additional_annual_histories as (
    select entity_id,
        list(year_obj order by period_end desc)::json as years,
        count(*)::integer as history_years,
        max(period_end)::varchar as latest_annual_period
    from (select * from additional_annual_years
        qualify row_number() over (partition by entity_id, period_end
            order by try_cast(year_obj->'revenue'->>'filed' as date) desc nulls last,
                (year_obj->>'cash') is not null desc, year_obj->>'revenue' desc) = 1)
    group by entity_id
), registered_entities as (
    select ordinal, id, name, ticker, cik, role from resilience_entities
    union all
    select (select coalesce(max(ordinal), -1) + 1 from resilience_entities)
        + row_number() over (order by s.scope_ordinal) - 1 as ordinal,
        s.entity_id as id, s.name, s.ticker, s.cik, s.role
    from additional_scope s
    join additional_annual_histories h using (entity_id)
), input as (
    select r.ordinal,
        json_object('id', r.id, 'name', r.name, 'ticker', r.ticker,
            'cik', r.cik, 'role', r.role, 'peer_group_id', r.role,
            'latest_annual_period', r.raw_company->'years'->0->'period_end', 'history_years', json_array_length(r.raw_company->'years'),
            'quarter_history', json_array_length(coalesce(p.quarters, '[]'::json)),
            'quality', json_object('selected_tags', r.raw_company->'selected_tags'),
            'annual_history', r.raw_company->'years', 'quarterly_history', coalesce(p.quarters, '[]'::json),
            'scenarios', r.raw_company->'scenarios', 'evaluations', '[]'::json, 'peer_context', '{}'::json) as company
    from resilience_entities r
    left join profit p on p.id = r.id
    where json_array_length(r.raw_company->'years') > 0
    union all
    select (select coalesce(max(ordinal), -1) + 1 from resilience_entities)
        + row_number() over (order by s.scope_ordinal) - 1 as ordinal,
        json_object('id', s.entity_id, 'name', s.name, 'ticker', s.ticker,
            'cik', s.cik, 'role', s.role, 'peer_group_id', s.role,
            'latest_annual_period', h.latest_annual_period, 'history_years', h.history_years,
            'quarter_history', 0,
            'quality', json_object('selected_tags', '{}'::json),
            'annual_history', h.years, 'quarterly_history', '[]'::json,
            'scenarios', '[]'::json, 'evaluations', '[]'::json, 'peer_context', '{}'::json) as company
    from additional_scope s
    join additional_annual_histories h using (entity_id)
), history as (
    select company->>'id' as id, count(*) as years,
        count(*) filter (where (year.value->'free_cash_flow'->>'reported_value')::double >= 0) as positive_years,
        case when count(margin.fcf) >= 2 then stddev_pop(margin.fcf order by year.key::integer) end as fcf_margin_volatility
    from input, lateral json_each(company->'annual_history') year,
        lateral (select (year.value->'free_cash_flow'->>'reported_value')::double
            / nullif((year.value->'revenue'->>'reported_value')::double, 0) as fcf) margin
    group by 1
), source_periods as (
    select i.ordinal, i.company, i.company->>'id' as id, i.company->>'peer_group_id' as peer_group_id,
        i.company->'annual_history'->0 as latest,
        i.company->'annual_history'->(h.years - 1)::integer as oldest,
        i.company->'quarterly_history'->0 as quarter,
        h.years, h.positive_years, h.fcf_margin_volatility, s.severe
    from input i
    join history h on h.id = (i.company->>'id')
    left join lateral (
        select value as severe from json_each(i.company->'scenarios')
        where (value->>'scenario_id') = 'severe'
        order by key::integer limit 1
    ) s on true
), compared_periods as (
    select *, p.prior
    from source_periods i
    left join lateral (
        select value as prior from json_each(i.company->'quarterly_history')
        where (value->>'fiscal_year')::integer = (i.quarter->>'fiscal_year')::integer - 1
            and (value->>'fiscal_period') = (i.quarter->>'fiscal_period')
        order by key::integer limit 1
    ) p on true
), values_by_period as (
    select *,
        (latest->'revenue'->>'reported_value')::double as annual_revenue,
        (oldest->'revenue'->>'reported_value')::double as oldest_revenue,
        (oldest->'liquid_reserve'->>'reported_value')::double as oldest_liquidity,
        (latest->'free_cash_flow'->'reported_value') as latest_fcf,
        (latest->'liquid_reserve'->'reported_value') as liquid_reserve,
        (latest->'total_debt'->'reported_value') as total_debt,
        (latest->'net_liquidity_usd') as net_liquidity,
        (latest->'retained_earnings'->'reported_value') as retained_earnings,
        abs((latest->'capital_expenditures'->>'reported_value')::double) as capex,
        (quarter->'revenue'->>'reported_value')::double as latest_q_revenue,
        (quarter->'operating_income'->>'reported_value')::double as latest_q_operating_income,
        (prior->'revenue'->>'reported_value')::double as prior_q_revenue,
        (prior->'operating_income'->>'reported_value')::double as prior_q_operating_income,
        coalesce(
            latest_q_operating_income / nullif(latest_q_revenue, 0),
            case when (latest->'operating_income'->>'period_end') = (latest->'revenue'->>'period_end')
                then (latest->'operating_income'->>'reported_value')::double / nullif((latest->'revenue'->>'reported_value')::double, 0) end
        ) as operating_margin,
        prior_q_operating_income / nullif(prior_q_revenue, 0) as prior_operating_margin,
        coalesce(latest->'revenue'->>'unit', 'USD') as annual_currency,
        struct_pack(
            annual_revenue := (latest->>'revenue') is not null,
            annual_ocf := (latest->>'operating_cash_flow') is not null,
            annual_capex := (latest->>'capital_expenditures') is not null,
            cash := (latest->>'cash') is not null,
            retained_earnings := (latest->>'retained_earnings') is not null,
            total_debt := (latest->>'total_debt') is not null,
            quarterly_profit := quarter is not null,
            minimum_four_annual_periods := years >= 4
        ) as checks
    from compared_periods
), computed_metrics as (
    select ordinal, id, peer_group_id, company, latest, quarter, prior, years, positive_years, severe, checks,
        json_object(
            'reporting_currency', annual_currency,
            'free_cash_flow_usd', case when annual_currency = 'USD' then latest_fcf else null end,
            'free_cash_flow_reporting_currency', latest_fcf,
            'free_cash_flow_margin', latest_fcf::double / nullif(annual_revenue, 0),
            'operating_margin', operating_margin,
            'revenue_yoy', latest_q_revenue / nullif(prior_q_revenue, 0) - 1,
            'operating_income_yoy', latest_q_operating_income / nullif(prior_q_operating_income, 0) - 1,
            'operating_margin_delta_bps', round_even((operating_margin - prior_operating_margin) * 10000, 0)::bigint,
            'liquid_reserve_usd', case when annual_currency = 'USD' then liquid_reserve end,
            'retained_earnings_usd', case when annual_currency = 'USD' then retained_earnings end,
            'total_debt_usd', case when annual_currency = 'USD' then total_debt end,
            'net_liquidity_usd', case when annual_currency = 'USD' then net_liquidity end,
            'liquidity_to_revenue', liquid_reserve::double / nullif(annual_revenue, 0),
            'capex_intensity', capex / nullif(annual_revenue, 0),
            'positive_fcf_ratio', positive_years::double / years,
            'revenue_cagr', case when annual_revenue > 0 and oldest_revenue > 0 and years > 1
                then pow(annual_revenue / oldest_revenue, 1.0 / (years - 1)) - 1 end,
            'liquidity_cagr', case when liquid_reserve::double > 0 and oldest_liquidity > 0 and years > 1
                then pow(liquid_reserve::double / oldest_liquidity, 1.0 / (years - 1)) - 1 end,
            'fcf_margin_volatility', fcf_margin_volatility,
            'severe_stressed_fcf_usd', severe->'stressed_free_cash_flow_usd',
            'severe_runway_years', severe->'liquid_reserve_runway_years',
            'severe_runway_band', severe->'runway_band',
            'data_completeness', (
                checks.annual_revenue::int + checks.annual_ocf::int + checks.annual_capex::int
                + checks.cash::int + checks.retained_earnings::int + checks.total_debt::int
                + checks.quarterly_profit::int + checks.minimum_four_annual_periods::int
            ) / 8.0
        ) as metrics
    from values_by_period
), companies as (
    select *, metrics->>'severe_runway_band' as band,
        (severe->'annual_cash_burn_usd')::double = 0 as self_funding,
        case when not checks.cash or not checks.total_debt or band is null then 'incomplete'
            when band = 'under_two_years' then 'vulnerable'
            when band in ('two_to_five_years', 'five_years_plus')
                or coalesce((metrics->'free_cash_flow_usd')::double, (metrics->'free_cash_flow_reporting_currency')::double) < 0 then 'watch'
            when (metrics->'data_completeness')::double < 0.8 then 'incomplete'
            else 'resilient' end as classification
    from computed_metrics
), selected_metrics as (
    select c.id, c.peer_group_id, m.ordinal, m.metric, (c.metrics->m.metric)::double as value
    from companies c, (values
        (0, 'free_cash_flow_margin'), (1, 'operating_margin'), (2, 'revenue_yoy'),
        (3, 'liquidity_to_revenue'), (4, 'capex_intensity'), (5, 'positive_fcf_ratio'),
        (6, 'revenue_cagr'), (7, 'liquidity_cagr'), (8, 'fcf_margin_volatility'), (9, 'data_completeness')
    ) m(ordinal, metric)
), peers as (
    select m.id, m.metric, m.ordinal,
        median(p.value) as peer_median, count(p.value) as peer_count,
        case when m.value is not null then ((count(*) filter (where p.value < m.value))
            + 0.5 * (count(*) filter (where p.value = m.value))) / nullif(count(p.value), 0) end as peer_percentile
    from selected_metrics m
    join selected_metrics p on p.peer_group_id = m.peer_group_id and p.metric = m.metric
    group by m.id, m.metric, m.ordinal, m.value
), peer_contexts as (
    select id, json_group_object(metric, json_object('peer_median', peer_median, 'peer_count', peer_count,
        'peer_percentile', printf('%.4f', peer_percentile)::double)) as peer_context
    from peers group by id
), peer_medians as (
    select peer_group_id, metric, median(value) as value
    from selected_metrics where ordinal <= 5 group by peer_group_id, metric
), group_metrics as (
    select peer_group_id, to_json(map(list(metric order by metric), list(value order by metric))) as medians
    from peer_medians group by peer_group_id
), members as (
    select peer_group_id, list(id order by ordinal) as member_ids from companies group by peer_group_id
), evaluations as (
    select c.id, c.ordinal as company_ordinal, r.ordinal, r.rule_id, r.metric, c.metrics->r.metric as original,
        original::double as value,
        case when rule_id = 'minimum_two_year_runway' and c.self_funding then 'pass'
            when value is null then 'unknown'
            when rule_id = 'operating_profitability' and value > 0 then 'pass'
            when rule_id <> 'operating_profitability' and value >= cutoff then 'pass'
            else 'fail' end as result
    from companies c, (values
        (0, 'severe_self_funding', 'severe_stressed_fcf_usd', 0),
        (1, 'minimum_two_year_runway', 'severe_runway_years', 2),
        (2, 'fcf_consistency', 'positive_fcf_ratio', 0.6),
        (3, 'net_liquidity_nonnegative', 'net_liquidity_usd', 0),
        (4, 'operating_profitability', 'operating_margin', 0),
        (5, 'minimum_data_quality', 'data_completeness', 0.8)
    ) r(ordinal, rule_id, metric, cutoff)
), company_evaluations as (
    select id, list(json_object('rule_id', rule_id, 'value', original, 'result', result)
        order by ordinal) as evaluations
    from evaluations group by id
), annual_records as (
    select c.id as entity_id, c.ordinal::bigint * 1000000 + y.key::integer * 100 as ord,
        y.value->>'period_end' as period_end, y.value as year
    from companies c, lateral json_each(c.company->'annual_history') y
), reported_facts as (
    select entity_id, ord + f.position as ordinal, f.concept, year->f.concept as fact, period_end
    from annual_records cross join (values
        (0, 'revenue'), (1, 'operating_cash_flow'), (2, 'capital_expenditures'),
        (3, 'cash'), (4, 'short_term_investments'), (5, 'retained_earnings'),
        (6, 'debt_current'), (7, 'debt_noncurrent'), (8, 'debt_total_reported'),
        (9, 'depreciation_amortization'), (10, 'depreciation'),
        (11, 'asset_impairment_charges'), (12, 'remaining_performance_obligations'),
        (13, 'liabilities'), (14, 'debt_noncurrent_bonds'), (15, 'debt_noncurrent_borrowings')
    ) f(position, concept)
    where (year->>f.concept) is not null
), annual_metrics as (
    select entity_id, ord + m.position as ordinal, m.metric, year->m.metric as fact, period_end,
        'metric:' || entity_id || ':' || period_end || ':' || m.metric as metric_id
    from annual_records cross join (values
        (0, 'total_debt'), (1, 'free_cash_flow'), (2, 'liquid_reserve')
    ) m(position, metric)
    where (year->>m.metric) is not null
), annual_edges as (
    select am.entity_id, am.ordinal + m.position * 10 as ordinal, am.metric_id as from_id,
        'fact:' || am.entity_id || ':' || am.period_end || ':' || rf.concept as to_id
    from annual_metrics am
    join (values ('free_cash_flow', 'operating_cash_flow', 0), ('free_cash_flow','capital_expenditures', 1),
        ('liquid_reserve', 'cash', 2), ('liquid_reserve', 'short_term_investments', 3),
        ('total_debt', 'debt_current', 4), ('total_debt', 'debt_noncurrent', 5),
        ('total_debt', 'debt_total_reported', 6),
        ('total_debt', 'debt_noncurrent_bonds', 7), ('total_debt', 'debt_noncurrent_borrowings', 8)
    ) m(metric, concept, position) on m.metric = am.metric
    join reported_facts rf on rf.entity_id = am.entity_id and rf.period_end = am.period_end
        and rf.concept = m.concept and rf.ordinal // 100 = am.ordinal // 100
    where (am.metric <> 'total_debt'
        or ((am.fact->>'derivation') = 'current_plus_noncurrent' and rf.concept in ('debt_current', 'debt_noncurrent'))
        or ((am.fact->>'derivation') = 'single_reported_total' and rf.concept = 'debt_total_reported')
        or ((am.fact->>'derivation') = 'current_borrowings_plus_noncurrent_bonds_plus_noncurrent_borrowings'
            and rf.concept in ('debt_current', 'debt_noncurrent_bonds', 'debt_noncurrent_borrowings')))
      and (am.metric <> 'liquid_reserve' or rf.concept <> 'short_term_investments'
        or (am.fact->>'derivation') = 'cash + same-filing short-term investments')
), metric_records as (
    select c.id as entity_id, c.ordinal::bigint * 1000000 + 10000 + m.id as ordinal,
        m.key as metric, m.value as value, c.latest->'period_end' as period_end,
        coalesce(c.metrics->>'reporting_currency', 'USD') as reporting_currency
    from companies c, lateral json_each(c.metrics) m
    where json_type(m.value) in ('NULL', 'BIGINT', 'UBIGINT', 'DOUBLE')
)
select 'group' as kind, peer_group_id as entity_id, 0 as ordinal, json_object('id', peer_group_id,
    'label_ja', case when peer_group_id = 'semiconductor-equipment' then '半導体製造装置' else '半導体' end,
    'member_ids', member_ids, 'medians', medians) as record
from members join group_metrics using (peer_group_id)
union all
select 'classification', id, ordinal,
    json_object(
        'fields', json_object(
            'classification', classification, 'metrics', metrics, 'evaluations', coalesce(evaluations, []),
            'peer_context', coalesce(peer_context, '{}'::json), 'latest_quarter_period', quarter->'period_end',
            'classification_reasons', list_filter([
                case when severe is null then '流動性・負債fact未接続（ストレス耐久未算定）'
                    when self_funding then '深い下振れ後もFCF黒字'
                    else '深い下振れ耐久 ' || coalesce(metrics->>'severe_runway_years', 'None') || '年' end,
                'FCF黒字 ' || positive_years || '/' || years || '年',
                case when metrics->>'net_liquidity_usd' is null then '純流動性は負債fact不足'
                    when (metrics->>'net_liquidity_usd')::double >= 0 then '純流動性は非負' else '純流動性は負' end,
                case when metrics->>'operating_margin' is not null
                    then printf('直近営業利益率 %.1f%%', (metrics->>'operating_margin')::double * 100) end,
                case when quarter->>'period_end' < latest->>'period_end'
                    then '収録済み最新四半期は最新通期より古い' end,
                printf('データ充足率 %.0f%%', (metrics->>'data_completeness')::double * 100)
            ], lambda reason: reason is not null),
            'quality', json_object('selected_tags', company->'quality'->'selected_tags', 'required_checks', checks,
                'flags', list_filter([
                    case when years < 5 then 'annual_history_under_five_years' end,
                    case when latest->>'short_term_investments' is null then 'short_term_investments_not_separately_reported' end,
                    case when metrics->>'total_debt_usd' is null then 'debt_unavailable' end,
                    case when company->'quality'->'selected_tags'->>'capital_expenditures' = 'PaymentsToAcquireProductiveAssets' then 'alternative_capex_concept' end,
                    case when not checks.quarterly_profit then 'quarterly_profit_unavailable' end,
                    case when quarter->>'period_end' < latest->>'period_end' then 'quarter_precedes_latest_annual' end,
                    case when prior is null then 'prior_year_comparable_quarter_unavailable' end
                ], lambda flag: flag is not null))))
from companies
left join company_evaluations using (id)
left join peer_contexts using (id)
union all
select 'count', category, 0, to_json(count(id))
from (values ('resilient'), ('watch'), ('vulnerable'), ('incomplete')) s(category)
left join companies on classification = category
group by category

union all
select 'db_reported_facts', entity_id, ordinal, json_object(
    'id', 'fact:' || entity_id || ':' || period_end || ':' || concept,
    'issuer_id', entity_id, 'concept_id', concept, 'xbrl_tag', fact->'fact_tag', 'taxonomy', fact->'taxonomy',
    'value', fact->'reported_value',
    'unit', case when json_exists(fact, '$.unit') then fact->'unit' else '"USD"'::json end,
    'period_start', fact->'period_start', 'period_end', fact->'period_end',
    'period_type', case when (fact->>'period_start') is null then 'instant' else 'duration' end,
    'form', fact->'form', 'accession', fact->'accession', 'source_url', fact->'source_url',
    'source_api_url', fact->'source_api_url', 'source_payload_sha256', fact->'source_payload_sha256',
    'filed', fact->'filed', 'retrieved_at', fact->'retrieved_at', 'source_locator', fact->'source_locator')
from reported_facts
union all
select 'db_derived_metrics', entity_id, ordinal, json_object(
    'id', metric_id, 'issuer_id', entity_id, 'metric_id', metric, 'value', fact->'reported_value',
    'unit', coalesce(fact->>'unit', 'USD'), 'period_end', period_end, 'formula', fact->'derivation',
    'definition', fact->'definition')
from annual_metrics
union all
select 'db_derived_metrics', entity_id, ordinal, json_object(
    'id', 'metric:' || entity_id || ':' || metric, 'issuer_id', entity_id, 'metric_id', metric, 'value', value,
    'unit', case when ends_with(metric, '_usd') then 'USD' when metric = 'free_cash_flow_reporting_currency' then reporting_currency when ends_with(metric, '_bps') then 'basis_points' else 'ratio' end,
    'period_end', period_end)
from metric_records
union all
select 'db_evaluations', id, company_ordinal::bigint * 1000000 + ordinal, json_object(
    'id', 'evaluation:' || id || ':' || rule_id, 'issuer_id', id, 'rule_id', rule_id, 'value', original, 'result', result)
from evaluations
union all
select 'db_evidence_edges', entity_id, ordinal,
    json_object('from_id', from_id, 'relationship', 'derived_from', 'to_id', to_id)
from annual_edges
union all
select 'db_evidence_edges', id, company_ordinal::bigint * 1000000 + 10000 + ordinal,
    json_object('from_id', 'evaluation:' || id || ':' || rule_id,
        'relationship', 'uses_metric', 'to_id', 'metric:' || id || ':' || metric)
from evaluations
union all
select 'company', company->>'id', ordinal, company from input
union all
select 'db_entities', id, ordinal::bigint,
    json_object('id', id, 'type', 'issuer', 'name', name,
        'ticker', ticker, 'cik', cik, 'role', role,
        'peer_group_id', role)
from registered_entities
union all
select 'source_api_hashes', '', 0, hashes from source
