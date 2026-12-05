with records as (
    {{ distinct_financial_observations(ref('stg_financial_database__view_inputs')) }}
)
select kind, ordinal, case
    when not json_exists(record, '$.id') then error('Observation requires an ID')
    when count(*) over (partition by record->'id') > 1 then error('Observation IDs are not unique')
    else record end as record
from records
