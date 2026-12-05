#!/usr/bin/env python3
"""Build a five-year quarterly demand-side API from SEC cash-flow facts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from build_semiconductor_profit_api import SEC_COMPANYFACTS, filing_url, get_json

def raw_record(entity: dict[str, Any], row: dict[str, Any], api_url: str, retrieved_at: str) -> dict[str, Any]:
    accession = row["accn"]
    return {
        "entity_id": entity["id"],
        "fact_tag": row["tag"],
        "unit": row["unit"],
        "reported_value": row["val"],
        "period_start": row["start"],
        "period_end": row["end"],
        "duration_days": row["duration_days"],
        "form": row["form"],
        "fiscal_year": row.get("fy"),
        "fiscal_period": row.get("fp"),
        "filed": row.get("filed"),
        "accession": accession,
        "source_url": filing_url(entity["cik"], accession),
        "source_api_url": api_url,
        "source_kind": "SEC EDGAR Companyfacts / 10-Q or 10-K",
        "retrieved_at": retrieved_at,
    }


def build_companies(entities: list[dict[str, Any]], user_agent: str) -> list[dict[str, Any]]:
    companies: list[dict[str, Any]] = []
    source_info = {}
    with TemporaryDirectory(prefix="demand-cash-flow-") as temp:
        work = Path(temp)
        origin, export = work / "source.ndjson", work / "quarters.json"
        with origin.open("w", encoding="utf-8") as port:
            for entity in entities:
                company = {**entity, "quarters": []}
                companies.append(company)
                if entity["class"] != "public" or not entity.get("cik"):
                    company.update(availability="no_public_sec_10q_10k", quantitative_status="excluded_without_estimate")
                    continue
                api_url = SEC_COMPANYFACTS.format(cik=str(entity["cik"]).zfill(10))
                facts = get_json(api_url, user_agent).get("facts", {}).get("us-gaap", {})
                company.update(availability="sec_companyfacts" if facts else "sec_companyfacts_without_us_gaap",
                               quantitative_status="public_no_quarterly_demand_facts")
                if not facts:
                    continue
                company["normalization"] = {"method": "within_company_shared_absolute_max",
                                            "scale_usd": 0, "display_range": "-100 to +100"}
                source_info[entity["id"]] = company, api_url, datetime.now(timezone.utc).isoformat()
                tags = entity.get("fact_tags", {})
                for metric, label in (("ocf", "operating_cash_flow"), ("capex", "capital_expenditures")):
                    tag = tags.get(label)
                    if not tag or tag not in facts:
                        continue
                    for ordinal, record in enumerate(facts[tag]["units"].get("USD", [])):
                        row = {"entity_id": entity["id"], "metric": metric, "ordinal": ordinal,
                               "record": {**record, "tag": tag, "unit": "USD"}}
                        port.write(json.dumps(row, ensure_ascii=False) + "\n")
        if origin.stat().st_size:
            subprocess.run(
                ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
                 "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
                 "--select", "mart_demand_cash_flow_quarters",
                 "--vars", json.dumps({"demand_cash_flow_input": str(origin), "demand_cash_flow_export": str(export)})],
                cwd=Path(__file__).resolve().parents[1] / "dbt",
                env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "demand.duckdb")}, check=True,
            )
            for row in json.loads(export.read_text(encoding="utf-8")):
                company, api_url, retrieved_at = source_info[row["entity_id"]]
                company["normalization"]["scale_usd"] = row["scale_usd"]
                company["quantitative_status"] = "reported_or_derived_quarterly_facts"
                quarter = {key: row[key] for key in ("period_start", "period_end", "fiscal_year", "fiscal_period")}
                for metric, label in (("ocf", "operating_cash_flow"), ("capex", "capital_expenditures")):
                    facts = row[f"{metric}_facts"]
                    sources = [raw_record(company, fact, api_url, retrieved_at) for fact in facts]
                    value = row[f"{metric}_normalized"]
                    quarter[label] = {
                        "value_usd": row[f"{metric}_value"], "unit": facts[0]["unit"],
                        "value_type": "reported_quarter" if len(facts) == 1 else "derived_from_reported_periods",
                        "period_start": row["period_start"], "period_end": row["period_end"],
                        "fiscal_year": row[f"{metric}_fiscal_year"], "fiscal_period": row["fiscal_period" if metric == "ocf" else "capex_fiscal_period"],
                        "fact_tag": facts[0]["tag"], "source_url": sources[-1]["source_url"],
                        "source_api_url": api_url, "source_facts": sources, "retrieved_at": retrieved_at,
                        "normalized_value": round(value, 1) if value is not None else 0,
                    }
                ratio = row["capex_to_ocf"]
                quarter["capital_expenditure_to_operating_cash_flow"] = round(ratio, 4) if ratio is not None else None
                company["quarters"].append(quarter)
    return companies


def content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", type=Path, default=Path("data/primary/entities.json"))
    parser.add_argument("--output", type=Path, default=Path("site/public/api/v1/demand"))
    parser.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
    args = parser.parse_args()
    if not args.user_agent:
        raise SystemExit("SEC_USER_AGENT is required; do not use an unidentified or browser-shaped identity")
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    companies = build_companies(registry["entities"], args.user_agent)
    payload_core = {
        "schema_version": "demand-side-api.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_policy": registry["source_policy"],
        "selection_rule": "up to 20 exact quarterly periods; direct quarterly facts preferred, otherwise same-tag reported YTD/annual differences",
        "companies": companies,
    }
    payload = {**payload_core, "content_hash": content_hash(payload_core)}
    write_json(args.output / "index.json", payload)
    for company in companies:
        write_json(args.output / "companies" / f"{company['id']}.json", company)
    print(f"demand_api_companies={len(companies)} histories={sum(bool(company['quarters']) for company in companies)}")


if __name__ == "__main__":
    main()
