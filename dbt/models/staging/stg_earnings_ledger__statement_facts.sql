select d.* exclude (facts),
    case lower(coalesce(d.source_unit, 'unit')) when 'million' then 1000000 when 'thousand' then 1000 else 1 end as unit_scale,
    f.* replace (f.value::decimal(23, 3) as value)
from read_ndjson(
    '{{ var("repo_root") | replace("'", "''") }}/data/earnings_ledger/financial_statements.jsonl',
    sample_size = -1
) d
cross join unnest(d.facts) as t(f)
