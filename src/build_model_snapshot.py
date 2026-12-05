#!/usr/bin/env python3
"""Create a raw-facts snapshot from one unambiguous reported quarter."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


def select_facts(api: dict[str, Any]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    with TemporaryDirectory(prefix="primary-facts-snapshot-") as temp:
        work = Path(temp)
        source, output = work / "primary.json", work / "selection.json"
        source.write_text(json.dumps(api, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_primary_facts_snapshot",
             "--vars", json.dumps({"primary_snapshot_input": str(source),
                                   "primary_snapshot_export": str(output)})],
            cwd=Path(__file__).resolve().parents[1] / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "snapshot.duckdb")},
        )
        rows = json.loads(output.read_text(encoding="utf-8"))
    periods = [row["record"] for row in rows if row["kind"] == "period"]
    if not periods:
        raise SystemExit("no common reported quarter")
    if len(periods) != 1:
        raise SystemExit(f"ambiguous common quarters: {[(r['start'], r['end']) for r in periods]}")
    sources = [row["record"] for row in rows if row["kind"] == "source"]
    if not sources:
        raise SystemExit("no primary facts selected")
    return periods[0], sources


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", type=Path, default=Path("site/public/api/v1/index.json"))
    parser.add_argument("--output", type=Path, default=Path("data/quant_audit/semiconductor_latest.json"))
    args = parser.parse_args()

    api = json.loads(args.api.read_text(encoding="utf-8"))
    period, sources = select_facts(api)

    snapshot = {
        "schema_version": "primary-facts-snapshot.v1",
        "as_of": datetime.now(timezone.utc).isoformat(),
        "primary_api_generated_at": api["generated_at"],
        "primary_api_content_hash": api["content_hash"],
        "primary_period": period,
        "sources": sources,
        "selection_rule": "one unique largest cohort of public companies with exact quarterly primary facts; ambiguous cohorts stop the build",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(f"facts_snapshot_sources={len(sources)} period={period['start']}..{period['end']}")


if __name__ == "__main__":
    main()
