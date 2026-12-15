{% set input_path = var('demand_cash_flow_input', '') %}
{% set sec_paths = var('demand_cash_flow_companyfacts', []) %}
{% set export_path = var('demand_cash_flow_export', '') %}
{% set context_sql %}
    {% if input_path %}
    select * from read_ndjson('{{ input_path | replace("'", "''") }}',
        columns = {company_ordinal: 'BIGINT', entity_id: 'VARCHAR', cik: 'BIGINT', source_api_url: 'VARCHAR',
            retrieved_at: 'VARCHAR', path: 'VARCHAR', fact_tags: 'JSON', registry_entity: 'JSON'})
    {% else %}
    select null::bigint as company_ordinal, null::varchar as entity_id, null::bigint as cik,
        null::varchar as source_api_url, null::varchar as retrieved_at, null::varchar as path,
        null::json as fact_tags, null::json as registry_entity where false
    {% endif %}
{% endset %}
{% set gaap_sql %}{{ sec_companyfacts_us_gaap(sec_paths, allow_missing=true) }}{% endset %}
{% if export_path %}
    {% set export_sql %}
    copy (
        with quarters as (
            select entity_id, any_value(scale_usd) as scale_usd,
                list(record order by period_end desc, period_start desc) as records
            from {{ '{{ this }}' }}
            group by entity_id
        )
        select json_merge_patch(c.registry_entity, case
            when c.path is null then json_object('availability', 'no_public_sec_10q_10k',
                'quantitative_status', 'excluded_without_estimate', 'quarters', '[]'::json)
            else json_merge_patch(json_object(
                'availability', case when has_us_gaap then 'sec_companyfacts'
                    else 'sec_companyfacts_without_us_gaap' end,
                'quantitative_status', case when q.entity_id is not null then 'reported_or_derived_quarterly_facts'
                    else 'public_no_quarterly_demand_facts' end,
                'quarters', coalesce(q.records, [])),
                case when has_us_gaap then json_object('normalization', json_object(
                    'method', 'within_company_shared_absolute_max',
                    'scale_usd', coalesce(q.scale_usd, '0'::json), 'display_range', '-100 to +100'))
                else '{}'::json end)
            end) as record
        from ({{ context_sql }}) c left join ({{ gaap_sql }}) g using (path)
        left join quarters q on q.entity_id = c.entity_id,
        lateral (select coalesce(len(json_keys(g.facts)) > 0, false) as has_us_gaap)
        order by c.company_ordinal
    ) to '{{ export_path | replace("'", "''") }}' (format json, array true)
    {% endset %}
    {{ config(post_hook=[export_sql]) }}
{% endif %}

with source_context as (
    {{ context_sql }}
), source_facts as (
    {{ gaap_sql }}
), tagged as materialized (
    select entity_id, metric, tag, json_extract(facts, tag) as metric_facts
    from source_context join source_facts using (path),
        lateral (values ('ocf', fact_tags->>'operating_cash_flow'),
            ('capex', fact_tags->>'capital_expenditures')) m(metric, tag)
), input as (
    select entity_id, metric, f.key::bigint as ordinal,
        json_merge_patch(f.value, json_object('tag', tag, 'unit', 'USD')) as record
    from tagged, lateral json_each(metric_facts, '$.units.USD') f
), raw as (
    select *, (record->>'start')::date as period_start,
        (record->>'end')::date as period_end, (record->>'fy')::integer as fiscal_year,
        record->>'fp' as fiscal_period
    from input
    where (record->>'form') in ('10-Q', '10-K')
        and nullif(record->>'start', '') is not null
        and nullif(record->>'end', '') is not null
        and (record->>'fy') is not null
), periods as (
    select *, date_diff('day', period_start, period_end) as days,
        case
            when days between 70 and 110 then fiscal_period
            when fiscal_period = 'Q2' and days between 150 and 220 then 'Q2_YTD'
            when fiscal_period = 'Q3' and days between 240 and 300 then 'Q3_YTD'
            when fiscal_period = 'FY' and days between 300 and 380 then 'ANNUAL'
        end as period_kind
    from raw
    where fiscal_period in ('Q1', 'Q2', 'Q3', 'FY')
), selected as (
    select * replace (json_merge_patch(record, json_object('duration_days', days)) as record)
    from periods
    where period_kind is not null
    qualify row_number() over (
        partition by entity_id, metric, fiscal_year, period_kind
        order by period_end desc, coalesce(record->>'filed', '') desc,
            coalesce(record->>'accn', '') desc, ordinal
    ) = 1
), by_year as (
    select entity_id, metric, fiscal_year,
        any_value(record) filter (where period_kind = 'Q1') as q1,
        any_value(record) filter (where period_kind = 'Q2') as q2,
        any_value(record) filter (where period_kind = 'Q3') as q3,
        any_value(record) filter (where period_kind = 'FY') as q4,
        any_value(record) filter (where period_kind = 'Q2_YTD') as ytd2,
        any_value(record) filter (where period_kind = 'Q3_YTD') as ytd3,
        any_value(record) filter (where period_kind = 'ANNUAL') as annual
    from selected
    group by entity_id, metric, fiscal_year
), options as (
    select y.entity_id, y.metric, y.fiscal_year, q.*
    from by_year y
    left join lateral (
        select json_merge_patch(p.record, json_object('duration_days', p.days)) as record
        from periods p
        where p.entity_id = y.entity_id and p.metric = y.metric and p.period_kind = 'Q1'
            and p.period_start = (y.ytd2->>'start')::date
            and date_diff('day', p.period_end, (y.ytd2->>'end')::date) between 70 and 110
        order by p.record->>'filed' desc, p.record->>'accn' desc, p.ordinal
        limit 1
    ) q2_base on true,
    lateral (values
        (1, q1, null, null), (2, q2, ytd2, case when q1->>'start' = ytd2->>'start'
            and date_diff('day', (q1->>'end')::date, (ytd2->>'end')::date) between 70 and 110
            then q1 else q2_base.record end), (3, q3, ytd3, ytd2), (4, q4, annual, ytd3)
    ) q(quarter, direct, later, earlier)
    where direct is not null or (later is not null and earlier is not null)
), quarter_values as (
    select entity_id, metric, fiscal_year, quarter,
        case when direct is not null then direct->>'start'
            else ((earlier->>'end')::date + 1)::varchar end as period_start,
        coalesce(direct, later)->>'end' as period_end,
        case when direct is not null then direct->'val'
            when json_type(later->'val') in ('BIGINT', 'UBIGINT')
                and json_type(earlier->'val') in ('BIGINT', 'UBIGINT')
            then to_json((later->'val')::hugeint - (earlier->'val')::hugeint)
            else to_json((later->'val')::double - (earlier->'val')::double)
        end as value_usd,
        case when direct is null and quarter = 4 then 'Q4'
            else coalesce(direct, later)->>'fp' end as fiscal_period,
        case when direct is not null then [direct] else [later, earlier] end as source_facts
    from options
    qualify row_number() over (
        partition by entity_id, metric, period_start, period_end
        order by fiscal_year asc, quarter desc
    ) = 1
), paired as (
    select o.entity_id, o.period_start, o.period_end, o.fiscal_year,
        o.fiscal_period, o.value_usd as ocf_value, c.value_usd as capex_value,
        o.fiscal_year as ocf_fiscal_year, c.fiscal_year as capex_fiscal_year,
        c.fiscal_period as capex_fiscal_period, o.source_facts as ocf_facts, c.source_facts as capex_facts
    from quarter_values o
    join quarter_values c using (entity_id, period_start, period_end)
    where o.metric = 'ocf' and c.metric = 'capex'
    qualify row_number() over (partition by o.entity_id order by o.period_end desc, o.period_start desc) <= 20
), period_scale as (
    select *,
        case when abs(ocf_value::double) >= abs(capex_value::double) then ocf_value
            else capex_value end as scale_input
    from paired
), scales as (
    select entity_id,
        arg_max(
            case when json_type(scale_input) in ('BIGINT', 'UBIGINT')
                then to_json(abs(scale_input::hugeint))
                else to_json(abs(scale_input::double)) end,
            abs(scale_input::double) order by period_end desc, period_start desc
        ) as scale_usd
    from period_scale
    group by entity_id
), disclosures as (
    select paired.*, c.source_api_url, c.retrieved_at,
        {% for metric in ['ocf', 'capex'] %}
        list_transform({{ metric }}_facts, lambda f:
            {{ sec_quarter_fact('f', 'paired.entity_id', 'c', 'SEC EDGAR Companyfacts / 10-Q or 10-K') }}) as {{ metric }}_sources{% if not loop.last %},{% endif %}
        {% endfor %}
    from paired join source_context c using (entity_id)
)
select entity_id, period_end, period_start, scale_usd,
    json_object(
        'period_start', period_start, 'period_end', period_end,
        'fiscal_year', fiscal_year, 'fiscal_period', fiscal_period,
        'capital_expenditure_to_operating_cash_flow', printf('%.4f', capex_to_ocf)::double,
        {% for metric, label in [('ocf', 'operating_cash_flow'), ('capex', 'capital_expenditures')] %}
        '{{ label }}', json_object(
            'value_usd', {{ metric }}_value, 'unit', {{ metric }}_facts[1]->'unit',
            'value_type', case when len({{ metric }}_facts) = 1
                then 'reported_quarter' else 'derived_from_reported_periods' end,
            'period_start', period_start, 'period_end', period_end,
            'fiscal_year', {{ metric }}_fiscal_year,
            'fiscal_period', {{ 'fiscal_period' if metric == 'ocf' else 'capex_fiscal_period' }},
            'fact_tag', {{ metric }}_facts[1]->'tag',
            'source_url', {{ metric }}_sources[-1]->'source_url',
            'source_api_url', source_api_url, 'source_facts', {{ metric }}_sources,
            'retrieved_at', retrieved_at,
            'normalized_value', coalesce(to_json(printf('%.1f', {{ metric }}_normalized)::double), '0'::json)
        ){% if not loop.last %},{% endif %}
        {% endfor %}
    ) as record, ocf_normalized, capex_normalized, capex_to_ocf
from disclosures join scales using (entity_id)
cross join lateral (select
    ocf_value::double / nullif(scale_usd::double, 0) * 100 as ocf_normalized,
    capex_value::double / nullif(scale_usd::double, 0) * 100 as capex_normalized,
    capex_value::double / nullif(ocf_value::double, 0) as capex_to_ocf
) ratios
