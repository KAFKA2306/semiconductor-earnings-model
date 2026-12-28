select
    *,
    'silver' as data_layer
from {{ source('canonical', 'customer_commitments') }}
