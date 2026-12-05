select d.* exclude (facts), f.*
from read_ndjson(
    '{{ var("repo_root") | replace("'", "''") }}/data/earnings_ledger/financial_statements.jsonl',
    sample_size = -1
) d
cross join unnest(d.facts) as t(f)
