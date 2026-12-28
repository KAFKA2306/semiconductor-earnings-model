select
    *,
    'silver' as data_layer
from {{ source('canonical', 'capex_projects') }}
