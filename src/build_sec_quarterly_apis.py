#!/usr/bin/env python3
"""Build a static, primary-source financial facts API from SEC Companyfacts."""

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

try:
    from src.sec_api_subset import companyfacts
except ModuleNotFoundError as exc:
    if exc.name != "src":
        raise
    from sec_api_subset import companyfacts

SEC_COMPANYFACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
ROOT = Path(__file__).resolve().parents[1]
METRICS = ("operating_cash_flow", "capital_expenditures")


def get_json(url: str, user_agent: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)



def select_quarterly_facts(source: Path, work: Path) -> dict[tuple[str, str], dict[str, Any]]:
    result = work / "quarters.json"
    subprocess.run(
        ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
         "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
         "--select", "int_primary_sec_quarterly_facts", "--vars", json.dumps({
             "primary_sec_quarter_input": str(source), "primary_sec_quarter_export": str(result),
         })], cwd=ROOT / "dbt", check=True,
        env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "quarters.duckdb")},
    )
    return {(row["entity_id"], row["metric"]): row["record"]
            for row in json.loads(result.read_text(encoding="utf-8"))}


def filing_url(cik: str, accession: str) -> str:
    compact = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{compact}/{accession}-index.html"


def recent_filings(cik: str, user_agent: str) -> list[dict[str, Any]]:
    url = SEC_SUBMISSIONS.format(cik=str(cik).zfill(10))
    recent = get_json(url, user_agent)["filings"]["recent"]
    rows = []
    for index, form in enumerate(recent["form"]):
        if form not in {"10-Q", "10-K", "S-1", "S-1/A", "8-K"}:
            continue
        accession = recent["accessionNumber"][index]
        primary = recent["primaryDocument"][index]
        compact = accession.replace("-", "")
        rows.append({
            "form": form,
        "filed": recent["filingDate"][index],
        "report_date": recent["reportDate"][index],
            "accession": accession,
            "source_url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{compact}/{primary}",
            "index_url": filing_url(str(cik), accession),
        })
    return sorted(rows, key=lambda row: (row["filed"], row["accession"]), reverse=True)[:12]


def primary_fact_record(entity: dict[str, Any], row: dict[str, Any] | None, kind: str, api_url: str, retrieved_at: str) -> dict[str, Any] | None:
    if row is None:
        return None
    accession = row["accn"]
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
        "fiscal_period": row.get("fp"),
        "filed": row.get("filed"),
        "accession": accession,
        "source_url": filing_url(entity["cik"], accession),
        "source_api_url": api_url,
        "source_kind": "SEC EDGAR Companyfacts / 10-Q",
        "retrieved_at": retrieved_at,
    }


def collect_company(entity: dict[str, Any], user_agent: str, port) -> dict[str, Any]:
    if entity["class"] != "public":
        return {
            **entity,
            "availability": "no_public_sec_10q_10k",
            "facts": [],
            "quantitative_status": "excluded_without_estimate",
        }
    cik = str(entity["cik"]).zfill(10)
    payload, retrieved_at = companyfacts(cik, user_agent)
    facts = payload["facts"]["us-gaap"]
    filings = recent_filings(cik, user_agent)
    for metric in METRICS:
        tag = entity["fact_tags"].get(metric)
        if not tag or tag not in facts:
            continue
        for record in facts[tag]["units"].get("USD", []):
            port.write(json.dumps({"entity_id": entity["id"], "metric": metric, "tag": tag,
                                   "record": record}, ensure_ascii=False) + "\n")
    return {**entity, "availability": "sec_companyfacts", "recent_filings": filings,
            "retrieved_at": retrieved_at}


def publish_company(entity: dict[str, Any], selected: dict) -> dict[str, Any]:
    if entity["availability"] != "sec_companyfacts":
        return entity
    retrieved_at = entity.pop("retrieved_at")
    filings = entity["recent_filings"]
    api_url = SEC_COMPANYFACTS.format(cik=str(entity["cik"]).zfill(10))
    ocf, capex = (primary_fact_record(entity, selected.get((entity["id"], metric)), metric, api_url, retrieved_at)
                  for metric in METRICS)
    records = [record for record in (ocf, capex) if record is not None]
    same_period = bool(ocf and capex and ocf["period_start"] == capex["period_start"] and ocf["period_end"] == capex["period_end"])
    has_10q = any(filing["form"] == "10-Q" for filing in filings)
    if not ocf and not capex:
        status = "public_no_quarterly_10q_facts" if has_10q else "public_no_10q_facts_yet"
    elif not capex:
        status = "capital_expenditure_fact_unavailable"
    elif same_period:
        status = "reported_facts_same_period"
    else:
        status = "reported_facts_period_mismatch"
    return {
        **entity,
        "availability": "sec_companyfacts",
        "recent_filings": filings,
        "facts": records,
        "quantitative_status": status,
    }


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def profit_fact_record(entity: dict[str, Any], row: dict[str, Any], kind: str, api_url: str, retrieved_at: str) -> dict[str, Any]:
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


def build_profit_companies(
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
                payload, retrieved_at = companyfacts(cik, user_agent)
                facts = payload["facts"]["us-gaap"]
                source_info[entity_id] = api_url, retrieved_at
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
                profit_fact_record(company, row[metric], metric, api_url, retrieved_at)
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


def build_demand_companies(entities: list[dict[str, Any]], user_agent: str) -> list[dict[str, Any]]:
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
                cik = str(entity["cik"]).zfill(10)
                api_url = SEC_COMPANYFACTS.format(cik=cik)
                payload, retrieved_at = companyfacts(cik, user_agent)
                facts = payload.get("facts", {}).get("us-gaap", {})
                company.update(availability="sec_companyfacts" if facts else "sec_companyfacts_without_us_gaap",
                               quantitative_status="public_no_quarterly_demand_facts")
                if not facts:
                    continue
                company["normalization"] = {"method": "within_company_shared_absolute_max",
                                            "scale_usd": 0, "display_range": "-100 to +100"}
                source_info[entity["id"]] = company, api_url, retrieved_at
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


def publish_primary(args: argparse.Namespace) -> None:
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="primary-sec-") as temp:
        work = Path(temp)
        source = work / "facts.ndjson"
        with source.open("w", encoding="utf-8") as port:
            collected = [collect_company(entity, args.user_agent, port) for entity in registry["entities"]]
        selected = select_quarterly_facts(source, work)
    companies = [publish_company(entity, selected) for entity in collected]
    generated_at = datetime.now(timezone.utc).isoformat()
    payload_core = {
        "schema_version": "primary-finance-api.v1",
        "generated_at": generated_at,
        "source_policy": registry["source_policy"],
        "companies": companies,
    }
    payload = {**payload_core, "content_hash": content_hash(payload_core)}
    facts = [fact for company in companies for fact in company["facts"]]
    write_json(args.output / "index.json", payload)
    write_json(args.output / "facts.json", {"schema_version": payload["schema_version"], "generated_at": generated_at, "facts": facts})
    for company in companies:
        write_json(args.output / "companies" / f"{company['id']}.json", company)
    print(f"primary_api_companies={len(companies)} primary_facts={len(facts)} output={args.output}")


def publish_profit(args: argparse.Namespace) -> None:
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    companies, cohort = build_profit_companies(registry["entities"], args.user_agent)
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


def publish_demand(args: argparse.Namespace) -> None:
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    companies = build_demand_companies(registry["entities"], args.user_agent)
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish sourced SEC quarterly datasets.")
    modes = parser.add_subparsers(dest="dataset", required=True)
    for name, registry, output, handler in (
        ("primary", "data/primary/entities.json", "site/public/api/v1", publish_primary),
        ("profit", "data/primary/semiconductor_entities.json", "site/public/api/v1/semiconductor-profit", publish_profit),
        ("demand", "data/primary/entities.json", "site/public/api/v1/demand", publish_demand),
    ):
        command = modes.add_parser(name)
        command.add_argument("--registry", type=Path, default=Path(registry))
        command.add_argument("--output", type=Path, default=Path(output))
        command.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
        command.set_defaults(handler=handler)
    args = parser.parse_args()
    if not args.user_agent:
        raise SystemExit("SEC_USER_AGENT is required; do not use an unidentified or browser-shaped identity")
    args.handler(args)


if __name__ == "__main__":
    main()
