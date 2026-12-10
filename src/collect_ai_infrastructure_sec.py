#!/usr/bin/env python3
"""Collect SEC cash PP&E or publish the AI infrastructure observations."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
try:
    from src.sec_bulk import API_URLS, companyfacts_file
except ModuleNotFoundError as exc:
    if exc.name != "src":
        raise
    from sec_bulk import API_URLS, companyfacts_file

CONCEPT = "PaymentsToAcquirePropertyPlantAndEquipment"
CONCEPT_ID = "cash_paid_for_property_plant_equipment"
COMPANIES = {
    "MSFT": (789019, "Microsoft Corporation"),
    "GOOGL": (1652044, "Alphabet Inc."),
    "AMZN": (1018724, "Amazon.com, Inc."),
    "META": (1326801, "Meta Platforms, Inc."),
    "NVDA": (1045810, "NVIDIA Corporation"),
    "AVGO": (1730168, "Broadcom Inc."),
    "MU": (723125, "Micron Technology, Inc."),
    "AMD": (2488, "Advanced Micro Devices, Inc."),
    "INTC": (50863, "Intel Corporation"),
    "ORCL": (1341439, "Oracle Corporation"),
}


def source_url(cik: int) -> str:
    return API_URLS["companyfacts"].format(cik=cik)


def dbt_rows(model: str, variables: dict, export_key: str) -> list[dict]:
    with TemporaryDirectory(prefix="ai-infrastructure-") as temp:
        work = Path(temp)
        output = work / "result.json"
        variables = {**variables, export_key: str(output)}
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", model,
             "--vars", json.dumps(variables)],
            cwd=Path(__file__).resolve().parents[1] / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "infrastructure.duckdb")}, check=True,
        )
        return json.loads(output.read_text(encoding="utf-8"))


def collect() -> dict:
    user_agent = os.environ.get("SEC_USER_AGENT", "").strip()
    if not user_agent:
        raise RuntimeError("SEC_USER_AGENT is required for SEC automated access")
    with TemporaryDirectory(prefix="sec-cash-ppe-") as temp:
        work = Path(temp)
        context = work / "companies.ndjson"
        paths = []
        with context.open("w", encoding="utf-8") as port:
            for ordinal, (ticker, (cik, entity)) in enumerate(COMPANIES.items()):
                path, _ = companyfacts_file(str(cik), user_agent, work, timeout=60)
                path = path.resolve()
                paths.append(str(path))
                with path.open("rb") as source:
                    sha256 = hashlib.file_digest(source, "sha256").hexdigest()
                port.write(json.dumps({
                    "company_ordinal": ordinal, "ticker": ticker, "entity": entity,
                    "cik": f"{cik:010d}", "source_url": source_url(cik),
                    "source_sha256": sha256, "path": str(path),
                }, ensure_ascii=False) + "\n")
        result, = dbt_rows("mart_ai_infrastructure_sec_cash_ppe", {
            "ai_infrastructure_sec_context": str(context),
            "ai_infrastructure_sec_companyfacts": paths,
            "ai_infrastructure_sec_concept": CONCEPT,
            "ai_infrastructure_sec_concept_id": CONCEPT_ID,
        }, "ai_infrastructure_sec_export")
    return result["publication"]


def build(manual_path: Path, sec_path: Path, output_dir: Path) -> None:
    result, = dbt_rows("mart_ai_infrastructure_observations", {
        "ai_infrastructure_manual_input": str(manual_path.resolve()),
        "ai_infrastructure_regulatory_input": str(sec_path.resolve()),
    }, "ai_infrastructure_view_export")
    coverage = result["coverage"]
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "index.json").write_text(json.dumps(result["publication"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output_dir / "coverage.json").write_text(json.dumps(coverage, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("data/financial_db/ai_infrastructure_sec_cash_ppe.json"),
    )
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--manual", type=Path, default=Path("data/financial_db/ai_infrastructure_observations.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("site/public/api/v1/ai-infrastructure"))
    args = parser.parse_args()
    if args.publish:
        build(args.manual, args.output, args.output_dir)
        return
    payload = collect()
    if payload["company_count"] < 10:
        raise SystemExit(f"expected 10 companies, got {payload['company_count']}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"wrote {len(payload['observations'])} observations "
        f"across {payload['company_count']} companies"
    )


if __name__ == "__main__":
    main()
