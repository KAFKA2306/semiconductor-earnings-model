select record_id, entity_id
from read_ndjson(
    '{{ var("repo_root") | replace("'", "''") }}/data/canonical/orders_backlog.jsonl',
    columns = {record_id: 'VARCHAR', entity_id: 'VARCHAR'}
)
