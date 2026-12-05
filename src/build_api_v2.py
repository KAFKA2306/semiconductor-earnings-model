from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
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


DBT_PROJECT = ROOT / "dbt"


def build_project_analysis(root: Path = ROOT) -> dict[str, int]:
    with TemporaryDirectory(prefix="capex-analysis-") as work:
        export = Path(work) / "capex-project-analysis.json"
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", work, "--log-path", work,
             "--select", "+mart_capex_project_analysis", "--vars", json.dumps({
                 "repo_root": str(root.resolve()), "capex_project_analysis_export": str(export),
             })],
            cwd=DBT_PROJECT, check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(Path(work) / "capex.duckdb")},
        )
        rows = json.loads(export.read_text(encoding="utf-8"))

    outputs = {
        "project_economics": ("project-economics.v1", "projects"),
        "plan_vs_actual": ("plan-vs-actual.v1", "rows"),
        "earnings_inputs": ("earnings-inputs.v1", "inputs"),
        "decision_evidence": ("decision-evidence.v1", "rows"),
    }
    for name, (version, key) in outputs.items():
        records = [r[name] for r in rows if r[name] is not None]
        payload = {"schema_version": version, key: records}
        if name == "project_economics" and records:
            payload["assumptions"] = records[0]["assumptions"]
        write_json(root / "data/derived" / f"{name}.json", payload)
    return {
        "projects": len(rows), "economics": len(rows), "earnings_inputs": len(rows),
        "facts": len(load_jsonl(root / "data/canonical/facts.jsonl")),
    }


WATCH = [
    "data/raw/google_sheets_import",
    "data/raw/company_ir",
    "data/canonical",
    "data/derived",
    "data/conflicts",
]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_file_status(root: Path) -> dict:
    files = []
    for rel in WATCH:
        base = root / rel
        if not base.exists():
            continue
        for path in sorted(p for p in base.rglob("*") if p.is_file()):
            stat = path.stat()
            files.append({
                "path": path.relative_to(root).as_posix(),
                "sha256": sha256(path),
                "bytes": stat.st_size,
                "mtime_utc": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            })
    digest = hashlib.sha256(
        "\n".join(f"{f['path']}\t{f['sha256']}" for f in files).encode()
    ).hexdigest()
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tree_sha256": digest,
        "file_count": len(files),
        "files": files,
    }


def nonempty_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def line_count(path: Path) -> int:
    if not path.exists():
        return 0
    return len(nonempty_lines(path.read_text(encoding="utf-8")))


def semantic_sha256(text: str) -> str:
    """Hash JSONL records by parsed value, ignoring whitespace-only formatting changes."""
    records = []
    for line in nonempty_lines(text):
        value = json.loads(line)
        records.append(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    payload = "\n".join(records).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def baseline_text(root: Path, rel: str) -> str | None:
    result = subprocess.run(
        ["git", "show", f"HEAD:{rel}"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def collect_semantic_diff(root: Path) -> dict:
    tables = {}
    changed = False
    for path in sorted((root / "data/canonical").glob("*.jsonl")):
        rel = path.relative_to(root).as_posix()
        current_text = path.read_text(encoding="utf-8")
        current = line_count(path)
        baseline = baseline_text(root, rel)
        baseline_rows = None if baseline is None else len(nonempty_lines(baseline))
        delta = None if baseline_rows is None else current - baseline_rows
        current_hash = semantic_sha256(current_text)
        baseline_hash = None if baseline is None else semantic_sha256(baseline)
        table_changed = baseline_hash is None or current_hash != baseline_hash
        changed = changed or table_changed
        tables[path.stem] = {
            "baseline_rows": baseline_rows,
            "current_rows": current,
            "delta_rows": delta,
            "baseline_semantic_sha256": baseline_hash,
            "current_semantic_sha256": current_hash,
            "semantic_change": table_changed,
        }
    return {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "semantic_change": changed,
        "tables": tables,
    }


def write_publication_metadata(root: Path) -> None:
    for filename, payload in (
        ("canonical-ledger-status.json", collect_file_status(root)),
        ("canonical-semantic-diff.json", collect_semantic_diff(root)),
    ):
        out = root / "data" / "audit" / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(out.relative_to(root))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--analysis-only", action="store_true")
    modes.add_argument("--with-metadata", action="store_true")
    modes.add_argument("--metadata-only", action="store_true")
    args = parser.parse_args()
    if args.analysis_only:
        print(build_project_analysis(args.root))
        return 0
    if not args.metadata_only:
        print(build(args.root))
    if args.with_metadata or args.metadata_only:
        write_publication_metadata(args.root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
