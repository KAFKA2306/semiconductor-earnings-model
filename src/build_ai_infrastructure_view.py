#!/usr/bin/env python3
"""Merge stored AI infrastructure evidence into one reusable view."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

def load(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["observations"]


def validate_comparability(rows: list[dict]) -> None:
    """Fail closed if SEC cash PP&E is mislabeled as company total CapEx."""
    for row in rows:
        if row.get("sec_concept") == "PaymentsToAcquirePropertyPlantAndEquipment":
            if row.get("concept_id") != "cash_paid_for_property_plant_equipment":
                raise ValueError(
                    f"{row.get('id')}: SEC cash PP&E must not use a total-capex concept"
                )
        if row.get("concept_id") == "capital_expenditures" and row.get("source_tier") == "primary_regulatory":
            raise ValueError(
                f"{row.get('id')}: primary regulatory cash-flow fact cannot be total CapEx"
            )


def build(manual_path: Path, sec_path: Path, output_dir: Path) -> None:
    rows = [*load(manual_path), *load(sec_path)]
    ids = [row["id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate AI infrastructure observation id")
    validate_comparability(rows)
    with TemporaryDirectory(prefix="ai-infrastructure-") as temp:
        work = Path(temp)
        source, output = work / "observations.json", work / "view.json"
        source.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_ai_infrastructure_observations",
             "--vars", json.dumps({"ai_infrastructure_view_input": str(source),
                                   "ai_infrastructure_view_export": str(output)})],
            cwd=Path(__file__).resolve().parents[1] / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "infrastructure.duckdb")}, check=True,
        )
        result = json.loads(output.read_text(encoding="utf-8"))
    coverage = next(item["record"] for item in result if item["kind"] == "coverage")
    rows = [item["record"] for item in result if item["kind"] == "observation"]
    output = {
        "schema_version": "ai-infrastructure-view.v2",
        "comparison_rule": "Only observations with the same concept_id, unit and compatible period definition may be compared. SEC PaymentsToAcquirePropertyPlantAndEquipment is cash PP&E and is not interchangeable with company-reported total CapEx.",
        "observations": rows,
    }
    required = {"compute", "memory", "network", "power"}
    companies, domains = coverage["company_count"], coverage["domains"]
    if companies < 10 or not required.issubset(domains):
        raise ValueError(f"coverage incomplete: companies={companies}, domains={domains}")
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "index.json").write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output_dir / "coverage.json").write_text(json.dumps(coverage, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manual", type=Path, default=Path("data/financial_db/ai_infrastructure_observations.json"))
    parser.add_argument("--sec", type=Path, default=Path("data/financial_db/ai_infrastructure_sec_cash_ppe.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("site/public/api/v1/ai-infrastructure"))
    args = parser.parse_args()
    build(args.manual, args.sec, args.output_dir)


if __name__ == "__main__":
    main()
