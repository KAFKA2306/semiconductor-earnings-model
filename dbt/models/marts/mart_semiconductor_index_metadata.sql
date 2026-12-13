{% set indexes_path = var('repo_root') ~ '/data/registry/indexes.json' %}

select
    idx.value->>'id' as index_id,
    idx.value->>'name' as index_name,
    idx.value->>'official_overview_url' as official_overview_url,
    idx.value->>'official_methodology_url' as official_methodology_url,
    try_cast(idx.value->>'as_of_date' as date) as as_of_date,
    try_cast(idx.value->>'component_count' as integer) as official_component_count,
    try_cast(idx.value->>'verified_member_names' as integer) as verified_member_names,
    try_cast(idx.value->>'verified_member_weights' as integer) as verified_member_weights,
    idx.value->>'membership_status' as membership_status,
    idx.value->>'weighting_method' as weighting_method,
    try_cast(idx.value->'weight_caps_percent'->>'largest_component' as decimal(8, 4)) as largest_component_max_weight_percent,
    try_cast(idx.value->'weight_caps_percent'->>'second_largest_component' as decimal(8, 4)) as second_component_max_weight_percent,
    try_cast(idx.value->'weight_caps_percent'->>'third_largest_component' as decimal(8, 4)) as third_component_max_weight_percent,
    try_cast(idx.value->'weight_caps_percent'->>'remaining_components_max' as decimal(8, 4)) as other_components_max_weight_percent,
    idx.value->'rebalance_months' as rebalance_months,
    idx.value->'reconstitution_months' as reconstitution_months,
    idx.value->>'aggregation_status' as aggregation_status,
    idx.value->>'research_universe_aggregation' as research_universe_aggregation,
    idx.value->>'verification_note' as verification_note
from read_text('{{ indexes_path | replace("'", "''") }}') source,
    lateral json_each(source.content::json, '$.indexes') idx
