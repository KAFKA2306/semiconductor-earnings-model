#!/usr/bin/env python3
"""Build an ontology-backed semiconductor research workbench API."""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).parents[1]
RESILIENCE_PATH = ROOT / "site/public/api/v1/semiconductor-resilience/index.json"
PROFIT_PATH = ROOT / "site/public/api/v1/semiconductor-profit/index.json"
ONTOLOGY_PATH = ROOT / "data/ontology/financial_research_ontology.json"
BENCHMARK_PATH = ROOT / "data/benchmark/earnings_review_sites.json"
OUTPUT_PATH = ROOT / "site/public/api/v2/semiconductor-research/index.json"


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def safe_divide(numerator: float | int | None, denominator: float | int | None) -> float | None:
    if numerator is None or denominator in (None, 0):
        return None
    return float(numerator) / float(denominator)


def build_company(company: dict[str, Any], profit_company: dict[str, Any] | None) -> dict[str, Any]:
    years = company["years"]
    margins = [safe_divide(year["free_cash_flow"]["reported_value"], year["revenue"]["reported_value"]) for year in years]
    margins = [value for value in margins if value is not None]
    quarters = profit_company.get("quarters", []) if profit_company else []
    return {
        "id": company["id"], "name": company["name"], "ticker": company["ticker"], "cik": str(company["cik"]),
        "role": company["role"], "peer_group_id": company["role"], "latest_annual_period": years[0]["period_end"],
        "history_years": len(years), "quarter_history": len(quarters),
        "quality": {"selected_tags": company["selected_tags"]},
        "annual_history": years, "quarterly_history": quarters, "scenarios": company["scenarios"],
        "fcf_margin_volatility": statistics.pstdev(margins) if len(margins) >= 2 else None,
    }


def company_comparison_record(company: dict[str, Any], results: dict[str, Any]) -> None:
    metrics = results["metrics"]
    company["classification"] = results["classification"]
    company["metrics"] = metrics
    company["latest_quarter_period"] = results["latest_quarter_period"]
    quality = company["quality"]
    checks = results["required_checks"]
    quality["required_checks"] = checks
    years, latest = company["history_years"], company["annual_history"][0]
    operating_margin, net_liquidity = metrics["operating_margin"], metrics["net_liquidity_usd"]
    reasons = [
        "深い下振れ後もFCF黒字" if results["self_funding"] else f"深い下振れ耐久 {metrics['severe_runway_years']}年",
        f"FCF黒字 {results['positive_years']}/{years}年",
        "純流動性は負債fact不足" if net_liquidity is None else "純流動性は非負" if net_liquidity >= 0 else "純流動性は負",
    ]
    if operating_margin is not None:
        reasons.append(f"直近営業利益率 {operating_margin:.1%}")
    reasons.append(f"データ充足率 {metrics['data_completeness']:.0%}")
    company["classification_reasons"] = reasons
    quality["flags"] = [flag for flag, applicable in (
        ("annual_history_under_five_years", years < 5),
        ("short_term_investments_not_separately_reported", latest.get("short_term_investments") is None),
        ("debt_unavailable", metrics["total_debt_usd"] is None),
        ("alternative_capex_concept", quality["selected_tags"]["capital_expenditures"] == "PaymentsToAcquireProductiveAssets"),
        ("quarterly_profit_unavailable", not checks["quarterly_profit"]),
        ("prior_year_comparable_quarter_unavailable", not results["has_prior"]),
    ) if applicable]
    company.pop("fcf_margin_volatility")


def attach_comparison(companies: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, list[dict[str, Any]]]]:
    by_id = {company["id"]: company for company in companies}
    for company in companies:
        company["evaluations"], company["peer_context"] = [], {}
    groups: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    database: dict[str, list[dict[str, Any]]] = {key: [] for key in (
        "reported_facts", "derived_metrics", "evaluations", "evidence_edges"
    )}
    with TemporaryDirectory(prefix="semiconductor-research-") as temp:
        work = Path(temp)
        source, output = work / "input.json", work / "comparison.json"
        source.write_text(json.dumps([
            {key: company[key] for key in ("id", "peer_group_id", "annual_history", "quarterly_history", "scenarios", "fcf_margin_volatility")}
            for company in companies
        ], ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_semiconductor_research_comparison",
             "--vars", json.dumps({"semiconductor_research_input": str(source),
                                   "semiconductor_research_export": str(output)})],
            cwd=ROOT.resolve() / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "comparison.duckdb")}, check=True,
        )
        for row in json.loads(output.read_text(encoding="utf-8")):
            kind, identifier, record = row["kind"], row["entity_id"], row["record"]
            if kind.startswith("db_"):
                database[kind.removeprefix("db_")].append(record)
            elif kind == "group":
                groups.append(record)
            elif kind == "count":
                counts[identifier] = record
            elif kind == "classification":
                company_comparison_record(by_id[identifier], record)
            elif kind == "evaluation":
                by_id[identifier]["evaluations"].append(record)
            elif kind == "peer":
                rank = record["peer_percentile"]
                record["peer_percentile"] = None if rank is None else round(rank, 4)
                by_id[identifier]["peer_context"][row["metric"]] = record
    return groups, counts, database


def content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def main() -> None:
    resilience, profit, ontology, benchmark = load(RESILIENCE_PATH), load(PROFIT_PATH), load(ONTOLOGY_PATH), load(BENCHMARK_PATH)
    profit_by_id = {company["id"]: company for company in profit["companies"]}
    companies = [build_company(company, profit_by_id.get(company["id"])) for company in resilience["companies"] if company.get("years")]
    peer_groups, classification_counts, database = attach_comparison(companies)
    reported_facts, derived_metrics, evaluations, evidence_edges = (
        database[key] for key in ("reported_facts", "derived_metrics", "evaluations", "evidence_edges")
    )
    payload_core = {
        "schema_version":"semiconductor-research-workbench.v2","generated_at":datetime.now(timezone.utc).isoformat(),
        "source_api_hashes":{"resilience":resilience["content_hash"],"profit":profit["content_hash"]},
        "ontology":ontology,"benchmark":benchmark,
        "summary":{"company_count":len(companies),"reported_fact_count":len(reported_facts),"derived_metric_count":len(derived_metrics),"evaluation_count":len(evaluations),"evidence_edge_count":len(evidence_edges),"classification_counts":classification_counts,"benchmark_platform_count":len(benchmark["platforms"]),"implemented_capability_count":len(benchmark["implementation_target"]["implemented"]),"remaining_capability_count":len(benchmark["implementation_target"]["remaining"])},
        "peer_groups":peer_groups,"companies":companies,
        "database":{"entities":[{"id":company["id"],"type":"issuer","name":company["name"],"ticker":company["ticker"],"cik":company["cik"],"role":company["role"],"peer_group_id":company["peer_group_id"]} for company in companies],"reported_facts":reported_facts,"derived_metrics":derived_metrics,"evaluations":evaluations,"evidence_edges":evidence_edges},
    }
    payload = {**payload_core,"content_hash":content_hash(payload_core)}
    OUTPUT_PATH.parent.mkdir(parents=True,exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(payload,ensure_ascii=False,sort_keys=True,indent=2)+"\n",encoding="utf-8")
    print(f"semiconductor_research_workbench={len(companies)} facts={len(reported_facts)} metrics={len(derived_metrics)} evaluations={len(evaluations)} edges={len(evidence_edges)}")


if __name__ == "__main__":
    main()
