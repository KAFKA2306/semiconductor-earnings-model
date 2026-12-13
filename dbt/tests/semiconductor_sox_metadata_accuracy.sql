with index_data as (
    select * from {{ ref('mart_semiconductor_index_metadata') }}
)
select 'SOX metadata must show 30 official components and zero independently verified member names or weights' as issue
where (select count(*) from index_data) <> 1
   or (select official_component_count from index_data) <> 30
   or (select verified_member_names from index_data) <> 0
   or (select verified_member_weights from index_data) <> 0
   or (select official_overview_url from index_data) <> 'https://indexes.nasdaq.com/Index/Overview/SOX'
   or (select official_methodology_url from index_data) <> 'https://indexes.nasdaq.com/docs/Methodology_SOX.pdf'
   or (select weighting_method from index_data) <> 'modified_market_cap'
   or (select largest_component_max_weight_percent from index_data) <> 12
   or (select second_component_max_weight_percent from index_data) <> 10
   or (select third_component_max_weight_percent from index_data) <> 8
   or (select other_components_max_weight_percent from index_data) <> 4
   or (select rebalance_months from index_data) <> '[3,6,9,12]'::json
   or (select reconstitution_months from index_data) <> '[9]'::json
