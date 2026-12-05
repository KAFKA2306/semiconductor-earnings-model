#!/usr/bin/env python3
"""Build a five-year semiconductor liquidity and downside-runway ledger from SEC facts."""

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
from typing import Any, Iterable

SEC_COMPANYFACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

DURATION_TAGS = {
    "revenue": ("registry",),
    "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities",),
    "capital_expenditures": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsForAdditionsToPropertyPlantAndEquipment",
    ),
}
INSTANT_TAGS = {
    "cash": (
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    ),
    "short_term_investments": (
        "ShortTermInvestments",
        "MarketableSecuritiesCurrent",
        "ShortTermInvestmentsAndMarketableSecuritiesCurrent",
    ),
    "retained_earnings": ("RetainedEarningsAccumulatedDeficit",),
    "debt_current": (
        "LongTermDebtCurrent",
        "CurrentPortionOfLongTermDebt",
        "ShortTermBorrowings",
    ),
    "debt_noncurrent": (
        "LongTermDebtNoncurrent",
        "LongTermDebtAndFinanceLeaseObligationsNoncurrent",
    ),
    "debt_total_fallback": (
        "LongTermDebtAndFinanceLeaseObligations",
        "LongTermDebt",
    ),
}
SCENARIOS = (
    {
        "id": "cycle",
        "name": "景気後退",
        "operating_cash_flow_decline": 0.30,
        "capital_expenditure_reduction": 0.15,
        "description": "営業CFを30%減、CapExを15%削減。通常の半導体循環を想定した機械的感応度。",
    },
    {
        "id": "severe",
        "name": "深い下振れ",
        "operating_cash_flow_decline": 0.60,
        "capital_expenditure_reduction": 0.35,
        "description": "営業CFを60%減、CapExを35%削減。需要急減と投資抑制が同時進行するケース。",
    },
    {
        "id": "crisis",
        "name": "危機",
        "operating_cash_flow_decline": 0.90,
        "capital_expenditure_reduction": 0.50,
        "description": "営業CFを90%減、CapExを50%削減。資金創出がほぼ停止する極端な感応度。",
    },
)


def get_json(url: str, user_agent: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=45) as response:
        return json.load(response)


def tag_inputs(
    entity_id: str, metric: str, facts: dict[str, Any], tags: Iterable[str], *, annual: bool
) -> list[dict[str, Any]]:
    return [
        {"entity_id": entity_id, "metric": metric, "tag": tag, "priority": priority, "annual": annual,
         "records": facts[tag].get("units", {}).get("USD", [])}
        for priority, tag in enumerate(dict.fromkeys(tags)) if tag in facts and facts[tag]
    ]


def choose_tag_rows(
    facts: dict[str, Any], tags: Iterable[str], *, annual: bool, prefer_recency: bool = False
) -> tuple[str | None, dict[Any, dict[str, Any]]]:
    selected_tag = None
    selected = {}
    for row in financial_models([], facts=tag_inputs("selection", "selection", facts, tags, annual=annual),
                                prefer_recency=prefer_recency, return_selected=True):
        if row["kind"] == "tag":
            selected_tag = row["record"]["tag"]
        elif row["kind"] == "selected":
            fact = row["record"]["fact"]
            key = (fact["start"], fact["end"]) if annual else fact["end"]
            selected[key] = fact
    return selected_tag, selected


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
        "period_start": row.get("start"),
        "period_end": row["end"],
        "duration_days": row.get("duration_days"),
        "form": row["form"],
        "fiscal_year": row.get("fy"),
        "fiscal_period": row.get("fp"),
        "filed": row.get("filed"),
        "accession": row["accn"],
        "source_url": filing_url(entity["cik"], row["accn"]),
        "source_api_url": api_url,
        "source_kind": "SEC EDGAR Companyfacts / 10-K",
        "retrieved_at": retrieved_at,
    }


def synthetic_fact(entity_id: str, kind: str, period_end: str, value: int, derivation: str) -> dict[str, Any]:
    return {
        "entity_id": entity_id,
        "kind": kind,
        "reported_value": value,
        "period_end": period_end,
        "source_kind": "derived_from_reported_facts",
        "derivation": derivation,
    }


def financial_models(
    periods: list[dict[str, Any]], scenarios=SCENARIOS, *, facts: list[dict[str, Any]] | None = None,
    prefer_recency: bool = False, return_selected: bool = False,
) -> list[dict[str, Any]]:
    if not periods and not facts:
        return []
    with TemporaryDirectory(prefix="semiconductor-resilience-") as temp:
        work = Path(temp)
        source, output = work / "input.json", work / "results.json"
        source.write_text(json.dumps({"periods": periods, "scenarios": scenarios, "facts": facts or [],
                                      "prefer_recency": prefer_recency, "return_selected": return_selected}),
                          encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_semiconductor_resilience",
             "--vars", json.dumps({"semiconductor_resilience_input": str(source),
                                   "semiconductor_resilience_export": str(output)})],
            cwd=Path(__file__).resolve().parents[1] / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "resilience.duckdb")}, check=True,
        )
        return json.loads(output.read_text(encoding="utf-8"))


def scenario_record(record: dict[str, Any]) -> dict[str, Any]:
    runway = record["liquid_reserve_runway_years"]
    return {**record, "liquid_reserve_runway_years": None if runway is None else round(runway, 2)}


def scenario_result(liquid_reserve: int, operating_cash_flow: int, capex: int, scenario: dict[str, Any]) -> dict[str, Any]:
    rows = financial_models([{"entity_id": "scenario", "year_ordinal": 0, "cash": liquid_reserve,
                             "operating_cash_flow": operating_cash_flow, "capital_expenditures": capex}], [scenario])
    return scenario_record(next(row["record"] for row in rows if row["kind"] == "scenario"))


REVENUE_EQUIVALENT_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)
CAPEX_EQUIVALENT_TAGS = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsForAdditionsToPropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
)


def expanded_equivalent_tags(tags: Iterable[str], *, annual: bool) -> tuple[str, ...]:
    requested = tuple(tags)
    if not annual:
        return requested
    if len(requested) == 1 and requested[0] in REVENUE_EQUIVALENT_TAGS:
        return tuple(dict.fromkeys((*requested, *REVENUE_EQUIVALENT_TAGS)))
    if requested and all(tag in CAPEX_EQUIVALENT_TAGS for tag in requested):
        return tuple(dict.fromkeys((*requested, *CAPEX_EQUIVALENT_TAGS)))
    return requested


def choose_recency_aware_tag_rows(
    facts: dict[str, Any],
    tags: Iterable[str],
    *,
    annual: bool,
) -> tuple[str | None, dict[Any, dict[str, Any]]]:
    return choose_tag_rows(facts, expanded_equivalent_tags(tags, annual=annual),
                                  annual=annual, prefer_recency=True)


def build_companies(
    entities: list[dict[str, Any]], user_agent: str,
) -> list[dict[str, Any]]:
    companies = {}
    requests = []
    source_info = {}
    for entity in entities:
        entity_id = entity["id"]
        cik = str(entity["cik"]).zfill(10)
        api_url = SEC_COMPANYFACTS.format(cik=cik)
        facts = get_json(api_url, user_agent)["facts"]["us-gaap"]
        source_info[entity_id] = api_url, datetime.now(timezone.utc).isoformat()
        companies[entity_id] = {
            **entity, "availability": "sec_companyfacts", "quantitative_status": "insufficient_annual_resilience_facts",
            "selected_tags": dict.fromkeys((*DURATION_TAGS, *INSTANT_TAGS)), "years": [], "scenarios": [],
        }
        for annual, definitions in ((True, DURATION_TAGS), (False, INSTANT_TAGS)):
            for metric, defaults in definitions.items():
                tags = (entity["revenue_tag"],) if metric == "revenue" else defaults
                tags = expanded_equivalent_tags(tags, annual=annual)
                requests.extend(tag_inputs(entity_id, metric, facts, tags, annual=annual))

    years = {}
    for row in financial_models([], facts=requests, prefer_recency=True):
        entity_id, record = row["entity_id"], row["record"]
        company = companies[entity_id]
        kind = row["kind"]
        if kind == "tag":
            company["selected_tags"][record["metric"]] = record["tag"]
        elif kind == "scenario":
            company["scenarios"].append(scenario_record(record))
        elif kind == "source":
            api_url, retrieved_at = source_info[entity_id]
            year = {key: record[key] for key in ("period_start", "period_end")}
            year["fiscal_year"] = record["revenue"].get("fy")
            for key in (*DURATION_TAGS, *INSTANT_TAGS):
                field = "debt_total_reported" if key == "debt_total_fallback" else key
                concept = "debt_total" if key == "debt_total_fallback" else key
                fact = record[field]
                year[field] = fact_record(company, fact, concept, api_url, retrieved_at) if fact else None
            company["years"].append(year)
            company["quantitative_status"] = "reported_annual_resilience_facts"
            years[(entity_id, row["year_ordinal"])] = year
        elif kind == "year":
            year = years[(entity_id, row["year_ordinal"])]
            period_end = year["period_end"]
            year["liquid_reserve"] = synthetic_fact(entity_id, "liquid_reserve", period_end, record["liquid_reserve"],
                                                   "cash + short-term investments when separately reported")
            year["total_debt"] = (None if record["total_debt"] is None else synthetic_fact(
                entity_id, "total_debt", period_end, record["total_debt"], record["debt_method"]))
            year["net_liquidity_usd"] = record["net_liquidity_usd"]
            year["free_cash_flow"] = synthetic_fact(entity_id, "free_cash_flow", period_end, record["free_cash_flow"],
                                                   "operating cash flow - absolute capital expenditures")
    return list(companies.values())


def content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", type=Path, default=Path("data/primary/semiconductor_entities.json"))
    parser.add_argument("--output", type=Path, default=Path("site/public/api/v1/semiconductor-resilience"))
    parser.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
    args = parser.parse_args()
    if not args.user_agent:
        raise SystemExit("SEC_USER_AGENT is required; do not use an unidentified or browser-shaped identity")

    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    companies = build_companies(registry["entities"], args.user_agent)
    generated_at = datetime.now(timezone.utc).isoformat()
    payload_core = {
        "schema_version": "semiconductor-resilience-api.v1",
        "generated_at": generated_at,
        "target": registry["target"],
        "source_policy": "Only annual SEC 10-K Companyfacts are used. Liquid reserve is cash plus separately reported current investments. Retained earnings is displayed but never treated as spendable cash.",
        "calculation_policy": {
            "free_cash_flow": "operating cash flow - absolute capital expenditures",
            "liquid_reserve": "cash and cash equivalents + short-term investments when separately reported",
            "runway": "liquid reserve / annual cash burn when stressed free cash flow is negative; otherwise self-funding",
            "warning": "Scenario outputs are deterministic sensitivities, not management guidance, forecasts, credit ratings, or bankruptcy probabilities.",
        },
        "scenarios": list(SCENARIOS),
        "companies": companies,
    }
    payload = {**payload_core, "content_hash": content_hash(payload_core)}
    write_json(args.output / "index.json", payload)
    for company in companies:
        write_json(args.output / "companies" / f"{company['id']}.json", company)
    print(f"semiconductor_resilience_companies={len(companies)} complete={sum(bool(company['years']) for company in companies)}")


if __name__ == "__main__":
    main()
