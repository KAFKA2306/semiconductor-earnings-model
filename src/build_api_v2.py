from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from src.infrastructure_ledger import load_jsonl, write_json

ROOT = Path(__file__).resolve().parents[1]

def build(root: Path = ROOT, *, orders_only: bool = False, site: bool = False) -> dict[str, int]:
    output = root / "site/public/api/v2"
    canonical = root / "data/canonical"
    source_files = {path.stem: str(path.resolve()) for path in canonical.glob("*.jsonl")}
    entity_registry = root / "data/registry/entities.json"
    with TemporaryDirectory(prefix="canonical-api-") as temp:
        work = Path(temp)
        export = work / "datasets.json"
        market_input = root / "data/market_positioning/observations.json"
        market_output = work / "market-positioning.json"
        selectors = ["+mart_canonical_api_publication"]
        market_vars = {}
        if site:
            selectors.append("int_market_positioning_publication")
            market_vars = {
                "market_publication_snapshot": True,
                "market_publication_input": str(market_input.resolve(strict=True)),
                "market_publication_export": str(market_output),
            }
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", *selectors, "--vars", json.dumps({
                 "canonical_source_files": source_files,
                 "canonical_entity_registry": str(entity_registry.resolve()) if entity_registry.exists() else "",
                 "canonical_verified_export": str(export), "canonical_site_export": site,
                 "canonical_orders_only": orders_only, "repo_root": str(root.resolve()), **market_vars,
             })],
            cwd=ROOT / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "verified.duckdb")},
        )
        publications = json.loads(export.read_text(encoding="utf-8"))
        if site:
            market, = json.loads(market_output.read_text(encoding="utf-8"))
            snapshot = json.loads(market_input.read_text(encoding="utf-8"))
            write_json(root / "site/public/api/v1/market-positioning/index.json", {
                "schema_version": snapshot["schema_version"],
                "generated_at": snapshot["generated_at"],
                **market,
                "comparison_coverage": json.loads((market_input.parent / "source_registry.json").read_text(encoding="utf-8")).get("comparison_coverage", []),
                "methodology_url": "https://github.com/KAFKA2306/semiconductor-earnings-model/blob/main/docs/market-positioning-pipeline.md",
            })

    counts: dict[str, int] = {}
    for row in publications:
        write_json(output / row["path"], row["payload"])
        counts[row["path"]] = row["record_count"]
    return counts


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
        payloads, = json.loads(export.read_text(encoding="utf-8"))

    project_count = payloads.pop("project_count")
    for name, payload in payloads.items():
        write_json(root / "data/derived" / f"{name}.json", payload)
    return {
        "projects": project_count, "economics": project_count, "earnings_inputs": project_count,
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
    modes.add_argument("--orders-only", action="store_true")
    modes.add_argument("--site", action="store_true")
    modes.add_argument("--with-metadata", action="store_true")
    modes.add_argument("--metadata-only", action="store_true")
    args = parser.parse_args()
    if args.analysis_only:
        print(build_project_analysis(args.root))
        return 0
    if not args.metadata_only:
        print(build(args.root, orders_only=args.orders_only, site=args.site))
    if args.with_metadata or args.metadata_only:
        write_publication_metadata(args.root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
