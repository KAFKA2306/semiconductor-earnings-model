select
    *,
    'silver' as data_layer
from read_ndjson('{{ var("repo_root") | replace("'", "''") }}/data/canonical/customer_commitments.jsonl')
