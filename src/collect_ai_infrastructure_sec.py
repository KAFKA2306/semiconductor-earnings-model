#!/usr/bin/env python3
"""Collect SEC cash PP&E or publish the AI infrastructure observations."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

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
    return f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"


def fetch(cik: int) -> bytes:
    user_agent = os.environ.get("SEC_USER_AGENT", "").strip()
    if not user_agent:
        raise RuntimeError("SEC_USER_AGENT is required for SEC automated access")
    request = Request(
        source_url(cik),
        headers={"User-Agent": user_agent, "Accept-Encoding": "identity"},
    )
    with urlopen(request, timeout=60) as response:
        return response.read()


def _concept_facts(payload: dict) -> list[dict]:
    try:
        return payload["facts"]["us-gaap"][CONCEPT]["units"]["USD"]
    except KeyError as exc:
        raise ValueError(f"{CONCEPT} not found") from exc


def dbt_rows(model: str, variables: dict, export_key: str, facts: list[dict] | None = None) -> list[dict]:
    with TemporaryDirectory(prefix="ai-infrastructure-") as temp:
        work = Path(temp)
        output = work / "result.json"
        variables = {**variables, export_key: str(output)}
        if facts is not None:
            source = work / "facts.ndjson"
            with source.open("w", encoding="utf-8") as port:
                for row in facts:
                    port.write(json.dumps(row, ensure_ascii=False) + "\n")
            variables["ai_infrastructure_sec_input"] = str(source)
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", model,
             "--vars", json.dumps(variables)],
            cwd=Path(__file__).resolve().parents[1] / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "infrastructure.duckdb")}, check=True,
        )
        return json.loads(output.read_text(encoding="utf-8"))


def _quarterly_rows(companies: list[tuple[str, str, int, str, list[dict]]]) -> list[list[dict]]:
    groups: list[list[dict]] = [[] for _ in companies]
    result = dbt_rows("mart_ai_infrastructure_sec_cash_ppe", {}, "ai_infrastructure_sec_export", [
        {"company_ordinal": i, "facts": company[4]} for i, company in enumerate(companies)
    ])
    for item in result:
        ordinal = item["company_ordinal"]
        ticker, entity, cik, raw_sha256, _ = companies[ordinal]
        record = item["record"]
        groups[ordinal].append({
            "id": f"{ticker.lower()}:{record['period_end']}:cash-paid-for-property-plant-equipment:actual",
            "entity": entity,
            "ticker": ticker,
            "cik": f"{cik:010d}",
            "concept_id": CONCEPT_ID,
            "sec_concept": CONCEPT,
            "definition": "Cash paid to acquire property, plant and equipment as reported under the SEC XBRL cash-flow concept; not total company CapEx when leases or other non-cash additions are included.",
            "value_type": "actual",
            "value": record["value"],
            "unit": "USD",
            "period_end": record["period_end"],
            "period_type": "quarter",
            "fiscal_year": record["fiscal_year"],
            "fiscal_period": record["fiscal_period"],
            "as_of": record["as_of"],
            "source_tier": "primary_regulatory",
            "source_url": source_url(cik),
            "source_sha256": raw_sha256,
            "formula": record["formula"],
            "source_facts": record["source_facts"],
        })
    return groups


def quarterly_capex(payload: dict, ticker: str, entity: str, cik: int, raw_sha256: str) -> list[dict]:
    rows, = _quarterly_rows([(ticker, entity, cik, raw_sha256, _concept_facts(payload))])
    return rows


def collect() -> dict:
    inputs = []
    source_hashes = {}
    for index, (ticker, (cik, entity)) in enumerate(COMPANIES.items()):
        if index:
            time.sleep(0.12)
        raw = fetch(cik)
        digest = hashlib.sha256(raw).hexdigest()
        source_hashes[ticker] = digest
        inputs.append((ticker, entity, cik, digest, _concept_facts(json.loads(raw))))
    observations = []
    for (ticker, *_), rows in zip(inputs, _quarterly_rows(inputs), strict=True):
        if len(rows) < 4:
            raise ValueError(
                f"{ticker}: only {len(rows)} complete quarterly cash-PP&E observations"
            )
        observations.extend(rows)
    return {
        "schema_version": "ai-infrastructure-sec-cash-ppe.v2",
        "publisher": "U.S. Securities and Exchange Commission",
        "source_api": "SEC Company Facts",
        "concept": CONCEPT,
        "concept_id": CONCEPT_ID,
        "company_count": len({row["ticker"] for row in observations}),
        "observations": observations,
        "source_hashes": source_hashes,
    }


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
    result = dbt_rows("mart_ai_infrastructure_observations", {
        "ai_infrastructure_manual_input": str(manual_path.resolve()),
        "ai_infrastructure_regulatory_input": str(sec_path.resolve()),
    }, "ai_infrastructure_view_export")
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
