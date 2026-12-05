from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from src.infrastructure_ledger import load_json, load_jsonl, write_json

ROOT = Path(__file__).resolve().parents[1]

def verified_rows(datasets: dict[str, list[dict]]) -> dict[str, list[dict]]:
    selected: dict[str, list[dict]] = {name: [] for name in datasets}
    with TemporaryDirectory(prefix="canonical-api-") as temp:
        work = Path(temp)
        source, output = work / "quality.ndjson", work / "verified.json"
        with source.open("w", encoding="utf-8") as sink:
            for name, rows in datasets.items():
                for ordinal, row in enumerate(rows):
                    sink.write(json.dumps({"dataset": name, "ordinal": ordinal,
                                           "quality_flag": row.get("quality_flag")}) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "int_canonical_verified_rows", "--vars", json.dumps({
                 "canonical_quality_input": str(source), "canonical_verified_export": str(output),
             })],
            cwd=ROOT / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "verified.duckdb")},
        )
        for item in json.loads(output.read_text(encoding="utf-8")):
            name = item["dataset"]
            selected[name].append(datasets[name][item["ordinal"]])
    return selected


def build(root: Path = ROOT) -> dict[str, int]:
    output = root / "site/public/api/v2"
    facts = load_jsonl(root / "data/canonical/facts.jsonl")
    events = load_jsonl(root / "data/canonical/events.jsonl")
    projects = load_jsonl(root / "data/canonical/capex_projects.jsonl")
    facilities = load_jsonl(root / "data/canonical/facilities.jsonl")
    commitments = load_jsonl(root / "data/canonical/customer_commitments.jsonl")
    backlog = load_jsonl(root / "data/canonical/orders_backlog.jsonl")
    gold = verified_rows({"facts": facts, "events": events, "projects": projects,
                          "facilities": facilities, "commitments": commitments, "backlog": backlog})
    # API v2 remains the research/Silver surface so imported rows stay queryable.
    datasets = {
        "entities/index.json": load_json(root / "data/registry/entities.json", {"entities": []}),
        "facts/index.json": {"schema_version": "canonical-facts.v1", "publication_tier": "silver", "facts": facts},
        "events/index.json": {"schema_version": "canonical-events.v1", "publication_tier": "silver", "events": events},
        "capex/index.json": {"schema_version": "canonical-capex-projects.v1", "publication_tier": "silver", "projects": projects},
        "facilities/index.json": {"schema_version": "canonical-facilities.v1", "publication_tier": "silver", "facilities": facilities},
        "customer-commitments/index.json": {"schema_version": "canonical-customer-commitments.v1", "publication_tier": "silver", "commitments": commitments},
        "orders-backlog/index.json": {"schema_version": "canonical-orders-backlog.v1", "publication_tier": "silver", "backlog": backlog},
        "projects/index.json": {
            "schema_version": "semiconductor-project-view.v1",
            "publication_tier": "silver",
            "projects": projects,
            "economics": load_json(root / "data/derived/project_economics.json", {"projects": []}),
            "earnings_inputs": load_json(root / "data/derived/earnings_inputs.json", {"inputs": []}),
        },
        # Gold is a separate fail-closed namespace; absence/unknown quality never publishes.
        "gold/facts/index.json": {"schema_version": "canonical-facts.v1", "publication_tier": "gold", "facts": gold["facts"]},
        "gold/facilities/index.json": {"schema_version": "canonical-facilities.v1", "publication_tier": "gold", "facilities": gold["facilities"]},
        "gold/customer-commitments/index.json": {"schema_version": "canonical-customer-commitments.v1", "publication_tier": "gold", "commitments": gold["commitments"]},
        "gold/orders-backlog/index.json": {"schema_version": "canonical-orders-backlog.v1", "publication_tier": "gold", "backlog": gold["backlog"]},
        "gold/events/index.json": {"schema_version": "canonical-events.v1", "publication_tier": "gold", "events": gold["events"]},
        "gold/capex/index.json": {"schema_version": "canonical-capex-projects.v1", "publication_tier": "gold", "projects": gold["projects"]},
        "gold/projects/index.json": {"schema_version": "semiconductor-project-view.v1", "publication_tier": "gold", "projects": gold["projects"]},
    }
    for rel, payload in datasets.items():
        write_json(output / rel, payload)
    return {
        key: len(value.get(next((k for k in ("entities", "facts", "events", "projects", "facilities", "commitments", "backlog") if k in value), "_"), []))
        if isinstance(value, dict) else 0
        for key, value in datasets.items()
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    print(build(args.root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
