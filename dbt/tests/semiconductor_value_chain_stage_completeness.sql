with stages as (
    select * from {{ ref('mart_semiconductor_value_chain_stage_coverage') }}
), companies as (
    select * from {{ ref('mart_semiconductor_company_research_coverage') }}
), violations as (
    select 'value_chain_taxonomy_must_include_all_required_stages' as issue
    where (select count(distinct value_chain_stage) from stages) <> 8
       or exists (select 1 from stages where value_chain_stage not in (
           'ai_cloud_hyperscaler', 'gpu_asic', 'memory', 'foundry', 'equipment',
           'materials_substrates', 'optical_power_analog_eda', 'assembly_test'))
    union all
    select 'each_research_company_must_have_one_valid_value_chain_stage'
    where (select count(*) from companies where value_chain_stage is not null) <> 50
       or (select count(distinct entity_id) from companies) <> 50
    union all
    select 'stage_counts_must_reconcile_to_the_50_company_registry'
    where (select sum(research_company_count) from stages) <> 50
    union all
    select 'hyperscalers_must_be_labeled_as_demand_side_outside_the_50_company_scope'
    where (select research_company_count from stages where value_chain_stage = 'ai_cloud_hyperscaler') <> 0
)
select issue from violations
