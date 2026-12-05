select
    *,
    'silver' as data_layer
from read_ndjson('{{ var("repo_root") | replace("'", "''") }}/data/canonical/capex_projects.jsonl')
