from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from src.infrastructure_ledger import load_jsonl, write_json

ROOT = Path(__file__).resolve().parents[1]
DBT_PROJECT = ROOT / "dbt"


def build(root: Path = ROOT) -> dict[str, int]:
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    print(build(args.root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
