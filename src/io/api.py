#!/usr/bin/env python3
"""Publish quarterly, annual, and research datasets from SEC Companyfacts."""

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

from src.sec_bulk import API_URLS, companyfacts_file, request_json

SEC_COMPANYFACTS = API_URLS["companyfacts"]
SEC_SUBMISSIONS = API_URLS["submissions"]
ROOT = Path(__file__).resolve().parents[2]
PROFIT_PATH = ROOT / "site/public/api/v1/semiconductor-profit/index.json"
ONTOLOGY_PATH = ROOT / "data/ontology/financial_research_ontology.json"
BENCHMARK_PATH = ROOT / "data/benchmark/earnings_review_sites.json"
RESEARCH_PATH = ROOT / "site/public/api/v2/semiconductor-research/index.json"


def run_dbt(work: Path, *command: str) -> None:
    subprocess.run(
        ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", *command,
         "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work)],
        cwd=ROOT / "dbt", check=True,
        env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "quarters.duckdb")},
    )


def build_primary_companies(
    entities: list[dict[str, Any]], user_agent: str, work: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    result = work / "quarters.json"
    context = work / "companies.json"
    sources = set()
    companies = []
    for ordinal, entity in enumerate(entities):
        row = {"company_ordinal": ordinal, "entity_id": entity["id"],
               "registry_entity": entity}
        if entity["class"] == "public":
            cik = str(entity["cik"]).zfill(10)
            path, retrieved_at = companyfacts_file(cik, user_agent, work)
            sources.add(str(path))
            row.update(cik=int(cik), source_api_url=SEC_COMPANYFACTS.format(cik=int(cik)),
                       retrieved_at=retrieved_at, path=str(path),
                       submissions=sec_submissions(cik, user_agent), fact_tags=entity["fact_tags"])
        companies.append(row)
    context.write_text(json.dumps(companies, ensure_ascii=False), encoding="utf-8")
    run_dbt(work, "run", "--select", "int_primary_sec_quarterly_facts", "--vars", json.dumps({
        "primary_sec_quarter_context": str(context),
        "primary_sec_quarter_companyfacts": sorted(sources),
        "primary_sec_quarter_export": str(result),
    }))
    publication, = json.loads(result.read_text(encoding="utf-8"))
    return publication["companies"], publication["facts"]


def sec_submissions(cik: str, user_agent: str) -> dict[str, list[str]]:
    return request_json(SEC_SUBMISSIONS.format(cik=int(cik)), user_agent, retries=1)["filings"]["recent"]


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def write_company_files(output: Path, companies: list[dict[str, Any]]) -> None:
    for company in companies:
        identifier = company["id"]
        if (not identifier or identifier in {".", ".."} or "/" in identifier
                or "\\" in identifier or ":" in identifier):
            raise ValueError(f"Invalid company identifier: {identifier!r}")
        write_json(output / "companies" / f"{identifier}.json", company)


def write_flat_facts(output: Path, payload: dict[str, Any], facts: list[dict[str, Any]]) -> None:
    write_json(output / "facts.json", {
        "schema_version": payload["schema_version"],
        "generated_at": payload["generated_at"],
        "facts": facts,
    })

def publish_company_files(args: argparse.Namespace) -> None:
    directories = [args.output / relative for relative in ("", "semiconductor-profit", "demand")]
    indexes = [directory / "index.json" for directory in directories]
    payloads = [json.loads(path.read_text(encoding="utf-8")) for path in indexes]
    with TemporaryDirectory(prefix="sec-flat-facts-") as temp:
        work = Path(temp)
        exports = [work / name for name in ("primary.json", "profit.json")]
        run_dbt(work, "run-operation", "export_sec_flat_facts", "--args", json.dumps({
            "index_paths": [str(path.resolve()) for path in indexes[:2]],
            "export_paths": [str(path) for path in exports],
        }))
        for directory, payload, export in zip(directories[:2], payloads[:2], exports, strict=True):
            flat, = json.loads(export.read_text(encoding="utf-8"))
            write_flat_facts(directory, payload, flat["facts"])
    for directory, payload in zip(directories, payloads, strict=True):
        write_company_files(directory, payload["companies"])


def content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_profit_companies(
    entities: list[dict[str, Any]], user_agent: str
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    with TemporaryDirectory(prefix="semiconductor-profit-") as temp:
        work = Path(temp)
        origin, export = work / "companies.ndjson", work / "quarters.json"
        sources = set()
        with origin.open("w", encoding="utf-8") as port:
            for company_ordinal, entity in enumerate(entities):
                entity_id = entity["id"]
                cik = str(entity["cik"]).zfill(10)
                path, retrieved_at = companyfacts_file(cik, user_agent, work)
                sources.add(str(path))
                port.write(json.dumps({
                    "company_ordinal": company_ordinal, "entity_id": entity_id, "cik": int(cik),
                    "registry_entity": entity,
                    "source_api_url": SEC_COMPANYFACTS.format(cik=int(cik)), "retrieved_at": retrieved_at,
                    "path": str(path), "revenue_tag": entity["revenue_tag"],
                    "operating_income_tag": entity["operating_income_tag"],
                    "forms": sec_submissions(cik, user_agent)["form"],
                }, ensure_ascii=False) + "\n")
        run_dbt(work, "run", "--select", "mart_semiconductor_profit_quarters", "--vars", json.dumps({
            "semiconductor_profit_input": str(origin) if origin.stat().st_size else "",
            "semiconductor_profit_export": str(export),
            "semiconductor_profit_companyfacts": sorted(sources),
        }))
        publication, = json.loads(export.read_text(encoding="utf-8"))
        if publication["cohort"] is None:
            raise ValueError("dbt export is missing the profit cohort")
        return publication["companies"], publication["cohort"], publication["facts"]


def build_demand_companies(entities: list[dict[str, Any]], user_agent: str) -> list[dict[str, Any]]:
    if not entities:
        return []
    with TemporaryDirectory(prefix="demand-cash-flow-") as temp:
        work = Path(temp)
        origin, export = work / "companies.ndjson", work / "quarters.json"
        sources = set()
        with origin.open("w", encoding="utf-8") as port:
            for ordinal, entity in enumerate(entities):
                row = {"company_ordinal": ordinal, "entity_id": entity["id"],
                       "registry_entity": entity, "fact_tags": entity.get("fact_tags", {})}
                if entity["class"] == "public" and entity.get("cik"):
                    cik = str(entity["cik"]).zfill(10)
                    path, retrieved_at = companyfacts_file(cik, user_agent, work)
                    sources.add(str(path))
                    row.update(cik=int(cik), source_api_url=SEC_COMPANYFACTS.format(cik=int(cik)),
                               retrieved_at=retrieved_at, path=str(path))
                port.write(json.dumps(row, ensure_ascii=False) + "\n")
        run_dbt(work, "run", "--select", "mart_demand_cash_flow_quarters", "--vars", json.dumps({
            "demand_cash_flow_input": str(origin),
            "demand_cash_flow_companyfacts": sorted(sources),
            "demand_cash_flow_export": str(export),
        }))
        return [row["record"] for row in json.loads(export.read_text(encoding="utf-8"))]


def publish_primary(args: argparse.Namespace) -> None:
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="primary-sec-") as temp:
        work = Path(temp)
        companies, facts = build_primary_companies(registry["entities"], args.user_agent, work)
    generated_at = datetime.now(timezone.utc).isoformat()
    payload_core = {
        "schema_version": "primary-finance-api.v1",
        "generated_at": generated_at,
        "source_policy": registry["source_policy"],
        "companies": companies,
    }
    payload = {**payload_core, "content_hash": content_hash(payload_core)}
    write_json(args.output / "index.json", payload)
    write_flat_facts(args.output, payload, facts)
    write_company_files(args.output, companies)
    print(f"primary_api_companies={len(companies)} primary_facts={len(facts)} output={args.output}")


def publish_profit(args: argparse.Namespace) -> None:
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    companies, cohort, facts = build_profit_companies(registry["entities"], args.user_agent)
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
    write_flat_facts(args.output, payload, facts)
    write_company_files(args.output, companies)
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
    write_company_files(args.output, companies)
    print(f"demand_api_companies={len(companies)} histories={sum(bool(company['quarters']) for company in companies)}")


def build_annual_companies(
    entities: list[dict[str, Any]], user_agent: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    with TemporaryDirectory(prefix="sec-annual-") as temp:
        work = Path(temp)
        source, output = work / "input.json", work / "results.json"
        companies = []
        paths = set()
        for entity in entities:
            cik = int(entity["cik"])
            path, retrieved_at = companyfacts_file(str(cik).zfill(10), user_agent, work, timeout=45)
            paths.add(str(path))
            companies.append({
                "entity": entity, "path": str(path), "retrieved_at": retrieved_at,
                "url": SEC_COMPANYFACTS.format(cik=cik),
            })
        source.write_text(json.dumps(companies, ensure_ascii=False), encoding="utf-8")
        run_dbt(work, "run", "--select", "mart_semiconductor_resilience", "--vars", json.dumps({
            "semiconductor_resilience_input": str(source),
            "semiconductor_resilience_export": str(output),
            "semiconductor_resilience_companyfacts": sorted(paths),
        }))
        result, = json.loads(output.read_text(encoding="utf-8"))
    return result["companies"], result["scenarios"]


def build_comparison(resilience: Path, profit: Path, benchmark: Path) -> dict[str, Any]:
    with TemporaryDirectory(prefix="semiconductor-research-") as temp:
        work = Path(temp)
        output = work / "comparison.json"
        run_dbt(work, "run", "--select", "mart_semiconductor_research_comparison", "--vars", json.dumps({
            "semiconductor_research_resilience": str(resilience.resolve()),
            "semiconductor_research_profit": str(profit.resolve()),
            "semiconductor_research_benchmark": str(benchmark.resolve()),
            "semiconductor_research_export": str(output),
        }))
        result, = json.loads(output.read_text(encoding="utf-8"))
    return result


def publish_research(resilience_path: Path) -> None:
    comparison = build_comparison(resilience_path, PROFIT_PATH, BENCHMARK_PATH)
    payload_core = {
        "schema_version": "semiconductor-research-workbench.v2",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "ontology": json.loads(ONTOLOGY_PATH.read_text(encoding="utf-8")),
        **comparison,
    }
    payload = {**payload_core, "content_hash": content_hash(payload_core)}
    write_json(RESEARCH_PATH, payload)
    summary = comparison["summary"]
    print(
        f"semiconductor_research_workbench={summary['company_count']} "
        f"facts={summary['reported_fact_count']} metrics={summary['derived_metric_count']} "
        f"evaluations={summary['evaluation_count']} edges={summary['evidence_edge_count']}"
    )


def publish_resilience(args: argparse.Namespace) -> None:
    if args.research_only:
        publish_research(args.output / "index.json")
        return
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    companies, scenarios = build_annual_companies(registry["entities"], args.user_agent)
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
        "scenarios": scenarios,
        "companies": companies,
    }
    payload = {**payload_core, "content_hash": content_hash(payload_core)}
    write_json(args.output / "index.json", payload)
    write_company_files(args.output, companies)
    if args.with_research:
        publish_research(args.output / "index.json")
    print(f"semiconductor_resilience_companies={len(companies)} complete={sum(bool(company['years']) for company in companies)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish sourced SEC financial datasets.")
    modes = parser.add_subparsers(dest="dataset", required=True)
    for name, registry, output, handler in (
        ("primary", "data/primary/entities.json", "site/public/api/v1", publish_primary),
        ("profit", "data/primary/semiconductor_entities.json", "site/public/api/v1/semiconductor-profit", publish_profit),
        ("demand", "data/primary/entities.json", "site/public/api/v1/demand", publish_demand),
        ("resilience", "data/primary/semiconductor_entities.json", "site/public/api/v1/semiconductor-resilience", publish_resilience),
    ):
        command = modes.add_parser(name)
        command.add_argument("--registry", type=Path, default=Path(registry))
        command.add_argument("--output", type=Path, default=Path(output))
        command.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
        command.set_defaults(handler=handler)
        if name == "resilience":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--with-research", action="store_true")
            mode.add_argument("--research-only", action="store_true")
    company_files = modes.add_parser("company-files", help="Materialize company files and flat facts from the published indexes.")
    company_files.add_argument("--output", type=Path, default=ROOT / "site/public/api/v1")
    company_files.set_defaults(handler=publish_company_files, user_agent=None)
    args = parser.parse_args()
    if args.dataset != "company-files" and not getattr(args, "research_only", False) and not args.user_agent:
        raise SystemExit("SEC_USER_AGENT is required; do not use an unidentified or browser-shaped identity")
    args.handler(args)


if __name__ == "__main__":
    main()
