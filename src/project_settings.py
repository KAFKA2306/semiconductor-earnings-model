"""Read a canonical settings section or an explicitly supplied standalone input."""

import json
from pathlib import Path

PROJECT_SCHEMA = "semiconductor-project-config.v1"

def section(path: Path, key: str) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and payload.get("schema_version") == PROJECT_SCHEMA:
        payload = payload[key]
    if not isinstance(payload, dict):
        raise ValueError(f"expected object for {key}: {path}")
    return payload
