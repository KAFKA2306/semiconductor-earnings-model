select d.* exclude (facts), f.*
from read_ndjson(
    '{{ var("repo_root") | replace("'", "''") }}/data/earnings_ledger/financial_statements.jsonl'
) d
cross join unnest(d.facts) as t(f)
