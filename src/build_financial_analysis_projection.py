from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = ROOT / "data" / "edinetdb_projections" / "KAFKA2306__semiconductor-earnings-model" / "semiconductor-kioxia-financials.json"
DEFAULT_OUTPUT = ROOT / "data" / "financial_analysis" / "kioxia-annual-analysis.json"

METRICS = {
    "revenue_yoy": "(revenue_t / revenue_t-1) - 1; only when adjacent records share accounting_standard and basis",
    "operating_margin": "operating_income / revenue",
    "net_margin": "net_income / revenue",
    "free_cash_flow": "cf_operating + cf_investing",
}


def build(source: dict[str, Any], source_path: str) -> dict[str, Any]:
    with TemporaryDirectory(prefix="annual-financial-analysis-") as temp:
        work = Path(temp)
        origin, output = work / "input.json", work / "records.json"
        origin.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_kioxia_annual_financial_analysis",
             "--vars", json.dumps({"annual_financial_analysis_input": str(origin), "annual_financial_analysis_export": str(output)})],
            cwd=ROOT / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "analysis.duckdb")},
            check=True,
        )
        out = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "financial-analysis.v1", "entity": "Kioxia Holdings Corporation", "frequency": "annual", "currency": "JPY", "ratio_unit": "decimal",
        "source": {"projection_path": source_path, "provider": source.get("provider"), "source_endpoint": source.get("source_endpoint"), "request_fingerprint": source.get("request_fingerprint"), "response_sha256": source.get("response_sha256"), "fetched_at": source.get("fetched_at")},
        "metric_definitions": METRICS, "records": out,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build deterministic annual financial analysis from an EDINET DB projection.")
    parser.add_argument("--input", default=str(DEFAULT_INPUT)); parser.add_argument("--output", default=str(DEFAULT_OUTPUT)); args = parser.parse_args()
    input_path = Path(args.input); output_path = Path(args.output)
    source = json.loads(input_path.read_text(encoding="utf-8"))
    source_path = str(input_path.relative_to(ROOT)) if input_path.is_relative_to(ROOT) else str(input_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(build(source, source_path), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__": raise SystemExit(main())
