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


def fact_id(company_id: str, period_end: str, concept: str) -> str:
    return f"fact:{company_id}:{period_end}:{concept}"


def metric_id(company_id: str, metric: str) -> str:
    return f"metric:{company_id}:{metric}"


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


def attach_comparison(companies: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    by_id = {company["id"]: company for company in companies}
    for company in companies:
        company["evaluations"], company["peer_context"] = [], {}
    groups: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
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
            if kind == "group":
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
    return groups, counts


def normalize_database(companies: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    reported_facts, derived_metrics, evaluations, evidence_edges = [], [], [], []
    fact_fields = {"revenue":"revenue", "operating_cash_flow":"operating_cash_flow", "capital_expenditures":"capital_expenditures", "cash":"cash", "short_term_investments":"short_term_investments", "retained_earnings":"retained_earnings"}
    for company in companies:
        for year in company["annual_history"]:
            for concept, field in fact_fields.items():
                fact = year.get(field)
                if not fact:
                    continue
                identifier = fact_id(company["id"], year["period_end"], concept)
                reported_facts.append({"id":identifier,"issuer_id":company["id"],"concept_id":concept,"xbrl_tag":fact.get("fact_tag"),"value":fact.get("reported_value"),"unit":fact.get("unit","USD"),"period_start":fact.get("period_start"),"period_end":fact.get("period_end"),"period_type":"instant" if fact.get("period_start") is None else "duration","form":fact.get("form"),"accession":fact.get("accession"),"source_url":fact.get("source_url")})
            if year.get("total_debt"):
                derived_metrics.append({"id":f"metric:{company['id']}:{year['period_end']}:total_debt","issuer_id":company["id"],"metric_id":"total_debt","value":year["total_debt"]["reported_value"],"unit":"USD","period_end":year["period_end"],"formula":year["total_debt"].get("derivation")})
            for metric_name, source_concepts in {"free_cash_flow":["operating_cash_flow","capital_expenditures"],"liquid_reserve":["cash","short_term_investments"]}.items():
                value = year[metric_name]["reported_value"]
                derived_identifier = f"metric:{company['id']}:{year['period_end']}:{metric_name}"
                derived_metrics.append({"id":derived_identifier,"issuer_id":company["id"],"metric_id":metric_name,"value":value,"unit":"USD","period_end":year["period_end"],"formula":year[metric_name].get("derivation")})
                for concept in source_concepts:
                    source = year.get(concept)
                    if source:
                        evidence_edges.append({"from_id":derived_identifier,"relationship":"derived_from","to_id":fact_id(company["id"],year["period_end"],concept)})
        for name, value in company["metrics"].items():
            if isinstance(value, (int, float)) or value is None:
                derived_metrics.append({"id":metric_id(company["id"],name),"issuer_id":company["id"],"metric_id":name,"value":value,"unit":"USD" if name.endswith("_usd") else "basis_points" if name.endswith("_bps") else "ratio","period_end":company["latest_annual_period"]})
        rule_metric = {"severe_self_funding":"severe_stressed_fcf_usd","minimum_two_year_runway":"severe_runway_years","fcf_consistency":"positive_fcf_ratio","net_liquidity_nonnegative":"net_liquidity_usd","operating_profitability":"operating_margin","minimum_data_quality":"data_completeness"}
        for evaluation in company["evaluations"]:
            evaluation_identifier = f"evaluation:{company['id']}:{evaluation['rule_id']}"
            evaluations.append({"id":evaluation_identifier,"issuer_id":company["id"],**evaluation})
            evidence_edges.append({"from_id":evaluation_identifier,"relationship":"uses_metric","to_id":metric_id(company["id"],rule_metric[evaluation["rule_id"]])})
    return reported_facts, derived_metrics, evaluations, evidence_edges


def content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def main() -> None:
    resilience, profit, ontology, benchmark = load(RESILIENCE_PATH), load(PROFIT_PATH), load(ONTOLOGY_PATH), load(BENCHMARK_PATH)
    profit_by_id = {company["id"]: company for company in profit["companies"]}
    companies = [build_company(company, profit_by_id.get(company["id"])) for company in resilience["companies"] if company.get("years")]
    peer_groups, classification_counts = attach_comparison(companies)
    reported_facts, derived_metrics, evaluations, evidence_edges = normalize_database(companies)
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
