#!/usr/bin/env python3
"""Build direct quarterly semiconductor revenue and operating-income facts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

SEC_COMPANYFACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"


def get_json(url: str, user_agent: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def filing_url(cik: str, accession: str) -> str:
    compact = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{compact}/{accession}-index.html"


def fact_record(entity: dict[str, Any], row: dict[str, Any], kind: str, api_url: str, retrieved_at: str) -> dict[str, Any]:
    return {
        "entity_id": entity["id"],
        "kind": kind,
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
        "accession": row["accn"],
        "source_url": filing_url(entity["cik"], row["accn"]),
        "source_api_url": api_url,
        "source_kind": "SEC EDGAR Companyfacts / 10-Q",
        "retrieved_at": retrieved_at,
    }


def build_companies(
    entities: list[dict[str, Any]], user_agent: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    companies: dict[str, dict[str, Any]] = {}
    source_info = {}
    with TemporaryDirectory(prefix="semiconductor-profit-") as temp:
        work = Path(temp)
        origin, export = work / "source.ndjson", work / "quarters.json"
        with origin.open("w", encoding="utf-8") as port:
            for company_ordinal, entity in enumerate(entities):
                entity_id = entity["id"]
                cik = str(entity["cik"]).zfill(10)
                api_url = SEC_COMPANYFACTS.format(cik=cik)
                facts = get_json(api_url, user_agent)["facts"]["us-gaap"]
                source_info[entity_id] = api_url, datetime.now(timezone.utc).isoformat()
                for metric, tag in (("revenue", entity["revenue_tag"]), ("operating_income", entity["operating_income_tag"])):
                    if tag not in facts:
                        continue
                    for ordinal, record in enumerate(facts[tag]["units"].get("USD", [])):
                        port.write(json.dumps({"company_ordinal": company_ordinal, "entity_id": entity_id,
                            "metric": metric, "ordinal": ordinal, "record": {**record, "tag": tag, "unit": "USD"}},
                            ensure_ascii=False) + "\n")
                forms = get_json(SEC_SUBMISSIONS.format(cik=cik), user_agent)["filings"]["recent"]["form"]
                companies[entity_id] = {
                    **entity, "availability": "sec_companyfacts", "facts": [], "quarters": [],
                    "quantitative_status": "public_no_quarterly_profit_facts" if "10-Q" in forms else "public_no_10q_facts_yet",
                }
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_semiconductor_profit_quarters",
             "--vars", json.dumps({"semiconductor_profit_input": str(origin) if origin.stat().st_size else "",
                                   "semiconductor_profit_export": str(export)})],
            cwd=Path(__file__).resolve().parents[1] / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "profit.duckdb")},
            check=True,
        )
        cohort = None
        for result in json.loads(export.read_text(encoding="utf-8")):
            row = result["record"]
            if result["kind"] == "cohort":
                cohort = row
                continue
            company = companies[row["entity_id"]]
            api_url, retrieved_at = source_info[row["entity_id"]]
            revenue, income = (
                fact_record(company, row[metric], metric, api_url, retrieved_at)
                for metric in ("revenue", "operating_income")
            )
            company["quarters"].append({
                "period_start": row["period_start"], "period_end": row["period_end"],
                "fiscal_year": revenue["fiscal_year"], "fiscal_period": revenue["fiscal_period"],
                "revenue": revenue, "operating_income": income,
            })
            company["facts"].extend((revenue, income))
            company["quantitative_status"] = "reported_profit_facts_same_period"
        if cohort is None:
            raise ValueError("dbt export is missing the profit cohort")
        return list(companies.values()), cohort


def content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", type=Path, default=Path("data/primary/semiconductor_entities.json"))
    parser.add_argument("--output", type=Path, default=Path("site/public/api/v1/semiconductor-profit"))
    parser.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
    args = parser.parse_args()
    if not args.user_agent:
        raise SystemExit("SEC_USER_AGENT is required; do not use an unidentified or browser-shaped identity")
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    companies, cohort = build_companies(registry["entities"], args.user_agent)
    generated_at = datetime.now(timezone.utc).isoformat()
    payload_core = {
        "schema_version": "semiconductor-profit-api.v1",
        "generated_at": generated_at,
        "target": registry["target"],
        "source_policy": registry["source_policy"],
        "selection_rule": "largest unique common reported quarter among registered direct SEC issuer facts; no index weights or estimates",
        "cohort": cohort,
        "companies": companies,
    }
    payload = {**payload_core, "content_hash": content_hash(payload_core)}
    write_json(args.output / "index.json", payload)
    write_json(args.output / "facts.json", {"schema_version": payload["schema_version"], "generated_at": generated_at, "facts": [fact for company in companies for fact in company["facts"]]})
    for company in companies:
        write_json(args.output / "companies" / f"{company['id']}.json", company)
    print(f"semiconductor_profit_companies={len(companies)} cohort={len(cohort['company_ids'])} cohort_status={cohort['status']}")


if __name__ == "__main__":
    main()
