{% set export_path = var('capex_project_analysis_export', none) %}
{% set export_query %}
    copy (
        with payloads as (
            select count(*) as project_count,
                first(project_economics.assumptions order by project_id) as assumptions,
                coalesce(to_json(list(project_economics order by project_id)), '[]'::json) as economics,
                coalesce(to_json(list(plan_vs_actual order by project_id)
                    filter (where plan_vs_actual is not null)), '[]'::json) as actuals,
                coalesce(to_json(list(earnings_inputs order by project_id)), '[]'::json) as earnings,
                coalesce(to_json(list(decision_evidence order by project_id)), '[]'::json) as evidence
            from {% raw %}{{ this }}{% endraw %}
        )
        select project_count,
            case when project_count > 0 then json_object(
                'schema_version', 'project-economics.v1', 'projects', economics, 'assumptions', assumptions)
            else json_object('schema_version', 'project-economics.v1', 'projects', economics)
            end as project_economics,
            json_object('schema_version', 'plan-vs-actual.v1', 'rows', actuals) as plan_vs_actual,
            json_object('schema_version', 'earnings-inputs.v1', 'inputs', earnings) as earnings_inputs,
            json_object('schema_version', 'decision-evidence.v1', 'rows', evidence) as decision_evidence
        from payloads
    ) to '{{ (export_path or '') | replace("'", "''") }}' (format json, array true)
{% endset %}
{{ config(materialized='table', post_hook=[export_query] if export_path else []) }}

with assumptions as (
    select struct_pack(
        simple_payback_years := 5.0::double,
        incremental_ebit_margin := 0.25::double,
        tax_rate := 0.30::double,
        provenance := 'analytical assumption migrated from CapEx DB v0.4 handoff; not company guidance'
    ) as assumptions
),
inputs as (
    select p.*,
        a.assumptions,
        a.assumptions.incremental_ebit_margin * (1 - a.assumptions.tax_rate) as after_tax_margin,
        coalesce((p.capex_plan_low + p.capex_plan_high) / 2, p.capex_plan_low, p.capex_plan_high) as plan_midpoint
    from {{ ref('int_capex_projects_with_evidence') }} p
    cross join assumptions a
)
select
    project_id,
    entity_id,
    struct_pack(project_id := project_id, entity_id := entity_id, currency := currency,
        assumptions := assumptions,
        required_annual_revenue_low := capex_plan_low / assumptions.simple_payback_years / after_tax_margin,
        required_annual_revenue_high := capex_plan_high / assumptions.simple_payback_years / after_tax_margin,
        model_status := 'derived_not_company_guidance'
    ) as project_economics,
    case when actual is not null and plan_midpoint is not null then
        struct_pack(project_id := project_id, entity_id := entity_id, plan_midpoint := plan_midpoint,
            actual := actual, variance := actual - plan_midpoint, currency := currency)
    end as plan_vs_actual,
    struct_pack(entity_id := entity_id, project_id := project_id,
        capacity_growth := case
            when not starts_with(trim(coalesce(capacity_unit, '')), '%')
                and not contains(lower(coalesce(capacity_unit, '')), 'allocation')
                and not contains(lower(coalesce(capacity_metric, '')), 'allocation')
            then capacity_after_value / nullif(capacity_before_value, 0) - 1
            end,
        production_start := production_start, incremental_units := null,
        incremental_revenue := null, incremental_margin := null, depreciation_increment := null,
        working_capital_increment := null, scenario := 'unmodeled_until_explicit_driver_inputs',
        confidence := 'insufficient_for_earnings_projection'
    ) as earnings_inputs,
    struct_pack(entity_id := entity_id, project_id := project_id,
        demand_evidence_present := coalesce(cast(demand_evidence as varchar), '') <> '',
        customer_commitment_count := customer_commitment_count, orders_backlog_rows := orders_backlog_rows,
        funding_source_present := coalesce(cast(funding_source as varchar), '') <> '',
        execution_start_present := coalesce(cast(production_start as varchar), '') <> ''
            or coalesce(cast(planned_start as varchar), '') <> '',
        status := 'derived_evidence_presence_only'
    ) as decision_evidence
from inputs
order by project_id
