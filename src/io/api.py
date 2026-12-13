#!/usr/bin/env python3
"""Publish dbt-backed financial datasets and their downloadable files."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TextIO, TypedDict

from src.infrastructure_ledger import load_json, load_jsonl
from src.io.get import API_URLS, companyfacts_file, request_json, run_source_dbt

SEC_COMPANYFACTS = API_URLS["companyfacts"]
SEC_SUBMISSIONS = API_URLS["submissions"]
ROOT = Path(__file__).resolve().parents[2]
PROFIT_PATH = ROOT / "site/public/api/v1/semiconductor-profit/index.json"
ONTOLOGY_PATH = ROOT / "data/ontology/financial_research_ontology.json"
BENCHMARK_PATH = ROOT / "data/benchmark/earnings_review_sites.json"
RESEARCH_PATH = ROOT / "site/public/api/v2/semiconductor-research/index.json"

PRIMARY_PATH = ROOT / "site/public/api/v1/index.json"
CATALOG_PATH = ROOT / "data/financial_db/metric_catalog.json"
MANUAL_PATH = ROOT / "data/financial_db/manual_observations.json"
OUTPUT_DIR = ROOT / "site/public/api/v3/financial-database"
JSON_PATH = OUTPUT_DIR / "index.json"
SQLITE_PATH = OUTPUT_DIR / "financial.db"
STAR_PATH = OUTPUT_DIR / "star-schema.json"
SCHEMA_VERSION = "financial-star-schema.v1"
INDUSTRY=ROOT/"data/financial_db/industry_entities.json"
SEMICONDUCTOR_ENTITIES=ROOT/"data/primary/semiconductor_entities.json"
NAND=ROOT/"data/financial_db/nand_kpi_observations.json"
STATE=ROOT/"data/financial_db/nand_kpi_collection_state.json"
MICRON_BU=ROOT/"data/financial_db/micron_business_unit_revenue_fy2026.json"
MICRON_BU_MARGIN=ROOT/"data/financial_db/micron_business_unit_operating_margin_fy2026.json"


ANNUAL_INPUT = ROOT / "data" / "edinetdb_projections" / "KAFKA2306__semiconductor-earnings-model" / "semiconductor-kioxia-financials.json"
ANNUAL_OUTPUT = ROOT / "data" / "financial_analysis" / "kioxia-annual-analysis.json"

ANNUAL_METRICS = {
    "revenue_yoy": "(revenue_t / revenue_t-1) - 1; only when adjacent records share accounting_standard and basis",
    "operating_margin": "operating_income / revenue",
    "net_margin": "net_income / revenue",
    "free_cash_flow": "cf_operating + cf_investing",
}

def run_dbt(
    work: Path, *command: str, stdout: TextIO | None = None, env: dict[str, str] | None = None,
) -> None:
    run_source_dbt(work, *command, database="quarters", stdout=stdout, env=env)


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
        profit_export = work / "profit-with-breakdowns.json"
        run_dbt(work, "run", "--select", "+mart_earnings_breakdown", "--vars", json.dumps({
            "profit_breakdown_input": str(indexes[1].resolve()),
            "profit_breakdown_export": str(profit_export),
        }))
        exported, = json.loads(profit_export.read_text(encoding="utf-8"))
        profit = exported["payload"]
        payloads[1] = {**profit, "content_hash": content_hash(profit)}
        write_json(indexes[1], payloads[1])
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
        issue336_output = work / "issue-336.json"
        run_dbt(work, "run", "--select", "mart_semiconductor_research_comparison",
            "+mart_semiconductor_issue336_export", "--vars", json.dumps({
            "semiconductor_research_resilience": str(resilience.resolve()),
            "semiconductor_research_profit": str(profit.resolve()),
            "semiconductor_research_benchmark": str(benchmark.resolve()),
            "semiconductor_research_export": str(output),
            "semiconductor_issue336_export": str(issue336_output),
        }))
        result, = json.loads(output.read_text(encoding="utf-8"))
        exported_rows = json.loads(issue336_output.read_text(encoding="utf-8"))
    issue336: dict[str, list[dict[str, Any]]] = {
        "company_research_coverage": [], "product_demand_inputs": [],
        "scenarios_2031": [], "value_chain_stage_coverage": [],
    }
    kind_to_key = {
        "company_research_coverage": "company_research_coverage",
        "product_demand_inputs": "product_demand_inputs",
        "scenarios_2031": "scenarios_2031",
        "value_chain_stage_coverage": "value_chain_stage_coverage",
    }
    for row in exported_rows:
        kind = row.get("kind")
        record = row.get("record")
        if kind not in kind_to_key or record is None:
            raise ValueError(f"Unexpected Issue #336 dbt export row: {kind!r}")
        issue336[kind_to_key[kind]].append(json.loads(record) if isinstance(record, str) else record)
    issue336["company_research_coverage"].sort(key=lambda row: row["scope_ordinal"])
    issue336["product_demand_inputs"].sort(key=lambda row: row["scope_ordinal"])
    issue336["scenarios_2031"].sort(key=lambda row: (row["scope_ordinal"], row["scenario"]))
    issue336["value_chain_stage_coverage"].sort(key=lambda row: row["value_chain_stage"])
    issue336_payload = {
        "schema_version": "semiconductor-issue-336-research.v1",
        **issue336,
    }
    issue336["content_hash"] = content_hash(issue336_payload)
    result["issue_336"] = issue336
    result["summary"].update({
        "issue_336_company_coverage_count": len(issue336["company_research_coverage"]),
        "issue_336_product_demand_input_count": len(issue336["product_demand_inputs"]),
        "issue_336_2031_scenario_count": len(issue336["scenarios_2031"]),
        "issue_336_value_chain_stage_count": len(issue336["value_chain_stage_coverage"]),
    })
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



def build_annual_analysis(source: dict[str, Any], source_path: str) -> dict[str, Any]:
    with TemporaryDirectory(prefix="annual-financial-analysis-") as temp:
        work = Path(temp)
        origin, output = work / "input.json", work / "records.json"
        origin.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        run_dbt(work, "run", "--select", "mart_kioxia_annual_financial_analysis", "--vars", json.dumps({"annual_financial_analysis_input": str(origin), "annual_financial_analysis_export": str(output)}))
        out = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "financial-analysis.v1", "entity": "Kioxia Holdings Corporation", "frequency": "annual", "currency": "JPY", "ratio_unit": "decimal",
        "source": {"projection_path": source_path, "provider": source.get("provider"), "source_endpoint": source.get("source_endpoint"), "request_fingerprint": source.get("request_fingerprint"), "response_sha256": source.get("response_sha256"), "fetched_at": source.get("fetched_at")},
        "metric_definitions": ANNUAL_METRICS, "records": out,
    }



def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def register_semiconductor_research_entities(
    entity_inputs: dict[str, list[dict[str, Any]]], entities: list[dict[str, Any]],
) -> None:
    """Keep registered issuers addressable when their current fact history is empty."""
    known_ids = {
        entity.get("id")
        for records in entity_inputs.values()
        for entity in records
        if entity.get("id")
    }
    research_entities = entity_inputs.setdefault("research_entity", [])
    for entity in entities:
        entity_id = entity.get("id")
        if not entity_id or entity_id in known_ids:
            continue
        research_entities.append({
            "id": entity_id,
            "name": entity.get("name") or entity.get("company_name"),
            "ticker": entity.get("ticker"),
            "cik": entity.get("cik"),
            "role": entity.get("role"),
            "class": "public",
        })
        known_ids.add(entity_id)


def run_financial_models(
    inputs: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    with TemporaryDirectory(prefix="financial-views-") as temp:
        root = Path(temp)
        source = root / "input.ndjson"
        output = root / "views.json"
        with source.open("w", encoding="utf-8") as port:
            for kind, records in inputs.items():
                for ordinal, record in enumerate(records):
                    port.write(json.dumps({"kind": kind, "ordinal": ordinal, "record": record}, ensure_ascii=False) + "\n")
        run_dbt(root, "run", "--select", "+mart_financial_database_latest", "--vars", json.dumps({
            "financial_views_input": str(source), "financial_views_export": str(output),
        }))
        projection, = json.loads(output.read_text(encoding="utf-8"))
        return projection


def write_sqlite(payload: dict[str, Any]) -> None:
    if SQLITE_PATH.exists():
        SQLITE_PATH.unlink()
    connection = sqlite3.connect(SQLITE_PATH)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(
        """
        CREATE TABLE entities (
          id TEXT PRIMARY KEY, name TEXT, ticker TEXT, cik TEXT, class TEXT,
          role TEXT, peer_group_id TEXT, availability TEXT, raw_json TEXT NOT NULL
        );
        CREATE TABLE concepts (
          id TEXT PRIMARY KEY, statement TEXT, default_unit TEXT, aggregation TEXT,
          status TEXT, formula TEXT, raw_json TEXT NOT NULL
        );
        CREATE TABLE sources (
          id TEXT PRIMARY KEY, name TEXT, tier TEXT, url TEXT NOT NULL, api_url TEXT,
          document_form TEXT, accession TEXT, raw_json TEXT NOT NULL
        );
        CREATE TABLE observations (
          id TEXT PRIMARY KEY, entity_id TEXT NOT NULL, concept_id TEXT NOT NULL,
          value_type TEXT NOT NULL, value REAL, value_low REAL, value_high REAL,
          unit TEXT, currency TEXT, period_start TEXT, period_end TEXT, period_type TEXT,
          fiscal_year INTEGER, fiscal_period TEXT, scope TEXT, segment TEXT, geography TEXT,
          as_of TEXT, observed_at TEXT, filed_at TEXT, revision INTEGER NOT NULL,
          source_id TEXT, source_url TEXT NOT NULL, raw_json TEXT NOT NULL,
          FOREIGN KEY(entity_id) REFERENCES entities(id),
          FOREIGN KEY(source_id) REFERENCES sources(id)
        );
        CREATE TABLE metrics (
          id TEXT PRIMARY KEY, entity_id TEXT, metric_id TEXT, value REAL, unit TEXT,
          period_end TEXT, formula TEXT, raw_json TEXT NOT NULL
        );
        CREATE TABLE evaluations (
          id TEXT PRIMARY KEY, entity_id TEXT, rule_id TEXT, value REAL, result TEXT,
          raw_json TEXT NOT NULL
        );
        CREATE TABLE evidence_edges (
          from_id TEXT NOT NULL, relationship TEXT NOT NULL, to_id TEXT NOT NULL,
          raw_json TEXT NOT NULL
        );
        CREATE TABLE audit_issues (
          sequence INTEGER PRIMARY KEY, severity TEXT, code TEXT, entity_id TEXT,
          record_id TEXT, raw_json TEXT NOT NULL
        );
        CREATE INDEX observations_entity_concept_period
          ON observations(entity_id, concept_id, period_end);
        CREATE INDEX observations_value_type ON observations(value_type);
        CREATE INDEX metrics_entity_metric ON metrics(entity_id, metric_id);
        CREATE INDEX evaluations_entity_rule ON evaluations(entity_id, rule_id);
        """
    )
    for row in payload["entities"]:
        connection.execute(
            "INSERT INTO entities VALUES (?,?,?,?,?,?,?,?,?)",
            (
                row["id"], row.get("name"), row.get("ticker"), row.get("cik"),
                row.get("class"), row.get("role"), row.get("peer_group_id"),
                row.get("availability"), json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    for row in payload["catalog"]["concepts"]:
        connection.execute(
            "INSERT INTO concepts VALUES (?,?,?,?,?,?,?)",
            (
                row["id"], row.get("statement"), row.get("default_unit"),
                row.get("aggregation"), row.get("status"), row.get("formula"),
                json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    for row in payload["sources"]:
        connection.execute(
            "INSERT INTO sources VALUES (?,?,?,?,?,?,?,?)",
            (
                row["id"], row.get("name"), row.get("tier"), row["url"],
                row.get("api_url"), row.get("document_form"), row.get("accession"),
                json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    for row in payload["observations"]:
        connection.execute(
            "INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["id"], row["entity_id"], row["concept_id"], row["value_type"],
                row.get("value"), row.get("value_low"), row.get("value_high"),
                row.get("unit"), row.get("currency"), row.get("period_start"),
                row.get("period_end"), row.get("period_type"), row.get("fiscal_year"),
                row.get("fiscal_period"), row.get("scope"), row.get("segment"),
                row.get("geography"), row.get("as_of"), row.get("observed_at"),
                row.get("filed_at"), row.get("revision", 0), row.get("source_id"),
                row.get("source_url"), json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    for row in payload["derived_metrics"]:
        connection.execute(
            "INSERT INTO metrics VALUES (?,?,?,?,?,?,?,?)",
            (
                row["id"], row.get("issuer_id"), row.get("metric_id"), row.get("value"),
                row.get("unit"), row.get("period_end"), row.get("formula"),
                json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    for row in payload["evaluations"]:
        connection.execute(
            "INSERT INTO evaluations VALUES (?,?,?,?,?,?)",
            (
                row["id"], row.get("issuer_id"), row.get("rule_id"), row.get("value"),
                row.get("result"), json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    for row in payload["evidence_edges"]:
        connection.execute(
            "INSERT INTO evidence_edges VALUES (?,?,?,?)",
            (
                row.get("from_id"), row.get("relationship"), row.get("to_id"),
                json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    for sequence, row in enumerate(payload["audit"]["issues"], start=1):
        connection.execute(
            "INSERT INTO audit_issues VALUES (?,?,?,?,?,?)",
            (
                sequence, row.get("severity"), row.get("code"), row.get("entity_id"),
                row.get("record_id"), json.dumps(row, ensure_ascii=False, sort_keys=True),
            ),
        )
    connection.commit()
    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    connection.close()
    if integrity != "ok":
        raise AssertionError(f"SQLite integrity check failed: {integrity}")


def publish_database() -> dict[str, Any]:
    primary=load(PRIMARY_PATH); research=load(RESEARCH_PATH); catalog=load(CATALOG_PATH); manual=load(MANUAL_PATH); micron_bu=load(MICRON_BU); micron_bu_margin=load(MICRON_BU_MARGIN); industry=load(INDUSTRY); semiconductor_registry=load(SEMICONDUCTOR_ENTITIES); ledger=load(NAND); state=load(STATE) if STATE.exists() else {"schema_version":"nand-kpi-collection-state.v1","generated_at":None,"issues":[]}
    entity_inputs = {
        "primary_entity": primary.get("companies", []),
        "research_entity": research.get("database", {}).get("entities", []),
        "industry_entity": industry.get("entities", []),
    }
    register_semiconductor_research_entities(entity_inputs, semiconductor_registry.get("entities", []))
    research_db = research.get("database", {})
    metrics = research_db.get("derived_metrics", [])
    evaluations = research_db.get("evaluations", [])
    projection = run_financial_models({
        **entity_inputs,
        "research_fact": research_db.get("reported_facts", []),
        "research_evidence_edge": research_db.get("evidence_edges", []),
        "manual_ledger": [manual, micron_bu, micron_bu_margin, ledger],
        "manual_catalog": [{"value_types": catalog["value_types"], "source_tiers": catalog["source_tiers"]}],
        "metric": metrics,
        "audit_concept": catalog["concepts"],
        "audit_context": [{"generated_date": datetime.now(timezone.utc).date().isoformat()}],
    })
    audit = projection["audit"]
    core={"schema_version":"financial-database.v3","extensions":["nand-operating-kpis.v1"],"source_api_hashes":{"primary":primary.get("snapshot_hash") or primary.get("content_hash"),"semiconductor_research":research.get("content_hash"),"semiconductor_entity_registry":content_hash(semiconductor_registry),"metric_catalog":content_hash(catalog),"manual_observations":content_hash(manual),"micron_business_unit_revenue_fy2026":content_hash(micron_bu),"micron_business_unit_operating_margin_fy2026":content_hash(micron_bu_margin),"industry_entities":content_hash(industry),"nand_kpi_observations":content_hash(ledger),"nand_kpi_collection_state":content_hash(state)},"catalog":catalog,**projection,"derived_metrics":metrics,"evaluations":evaluations,"collection_state":{"nand_kpi":state}}
    payload={**core,"generated_at":datetime.now(timezone.utc).isoformat(),"content_hash":content_hash(core),"sqlite_path":"financial.db"}
    if audit["status"]!="PASS": raise AssertionError(f"Financial database NAND audit failed: {audit['issues']}")
    write_json(JSON_PATH, payload)
    write_sqlite(payload)
    print(f"financial_database_v3_nand=entities={len(projection['entities'])} observations={len(projection['observations'])} nand_actuals={audit['counts']['nand_actual_observations']} nand_derived={audit['counts']['nand_derived_observations']} periods={len(projection['views']['nand_kpi_comparisons'])} hash={payload['content_hash']}")
    return payload


def build_star(financial_path: Path) -> dict[str, Any]:
    with TemporaryDirectory(prefix="financial-star-") as temp:
        work = Path(temp)
        export = work / "relations.json"
        run_dbt(work, "run", "--select", "mart_financial_star_schema", "--vars", json.dumps({
            "financial_star_input": str(financial_path.resolve()), "financial_star_export": str(export),
        }))
        result, = json.loads(export.read_text(encoding="utf-8"))
    dimensions, facts = result["dimensions"], result["facts"]

    core = {
        "schema_version": SCHEMA_VERSION,
        "source_schema_version": result["source_schema_version"],
        "source_content_hash": result["source_content_hash"],
        "grain": {
            "fact_observation": "one source-traceable semantic observation",
            "fact_derived_metric": "one formula-backed derived metric for one issuer and period",
            "fact_evaluation": "one explicit rule evaluation for one issuer",
            "fact_evidence_edge": "one lineage relationship between two natural record identifiers",
        },
        "dimensions": dimensions,
        "facts": facts,
        "audit": {
            "status": "PASS",
            "counts": result["counts"],
        },
    }
    return {**core, "content_hash": content_hash(core)}


def write_star_sqlite(star: dict[str, Any]) -> None:
    connection = sqlite3.connect(SQLITE_PATH)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(
        """
        DROP TABLE IF EXISTS fact_evidence_edge;
        DROP TABLE IF EXISTS fact_evaluation;
        DROP TABLE IF EXISTS fact_derived_metric;
        DROP TABLE IF EXISTS fact_observation;
        DROP TABLE IF EXISTS dim_rule;
        DROP TABLE IF EXISTS dim_scope;
        DROP TABLE IF EXISTS dim_value_type;
        DROP TABLE IF EXISTS dim_source;
        DROP TABLE IF EXISTS dim_period;
        DROP TABLE IF EXISTS dim_metric;
        DROP TABLE IF EXISTS dim_company;

        CREATE TABLE dim_company (
          company_key INTEGER PRIMARY KEY,
          company_id TEXT NOT NULL UNIQUE,
          name TEXT, ticker TEXT, cik TEXT, class TEXT, role TEXT,
          peer_group_id TEXT, availability TEXT
        );
        CREATE TABLE dim_metric (
          metric_key INTEGER PRIMARY KEY,
          metric_id TEXT NOT NULL UNIQUE,
          statement TEXT, default_unit TEXT, aggregation TEXT, status TEXT, formula TEXT
        );
        CREATE TABLE dim_period (
          period_key INTEGER PRIMARY KEY,
          period_start TEXT, period_end TEXT, period_type TEXT NOT NULL,
          fiscal_year INTEGER, fiscal_period TEXT,
          UNIQUE(period_start, period_end, period_type, fiscal_year, fiscal_period)
        );
        CREATE TABLE dim_source (
          source_key INTEGER PRIMARY KEY,
          source_id TEXT NOT NULL UNIQUE,
          name TEXT, tier TEXT, url TEXT, api_url TEXT, document_form TEXT, accession TEXT
        );
        CREATE TABLE dim_value_type (
          value_type_key INTEGER PRIMARY KEY,
          value_type TEXT NOT NULL UNIQUE,
          is_reported INTEGER NOT NULL,
          is_forward_looking INTEGER NOT NULL
        );
        CREATE TABLE dim_scope (
          scope_key INTEGER PRIMARY KEY,
          scope TEXT NOT NULL, segment TEXT, geography TEXT,
          UNIQUE(scope, segment, geography)
        );
        CREATE TABLE dim_rule (
          rule_key INTEGER PRIMARY KEY,
          rule_id TEXT NOT NULL UNIQUE
        );

        CREATE TABLE fact_observation (
          observation_key INTEGER PRIMARY KEY,
          observation_id TEXT NOT NULL UNIQUE,
          company_key INTEGER NOT NULL,
          metric_key INTEGER NOT NULL,
          period_key INTEGER NOT NULL,
          source_key INTEGER NOT NULL,
          value_type_key INTEGER NOT NULL,
          scope_key INTEGER NOT NULL,
          value REAL, value_low REAL, value_high REAL,
          unit TEXT, currency TEXT, as_of TEXT, observed_at TEXT, filed_at TEXT,
          revision INTEGER NOT NULL,
          FOREIGN KEY(company_key) REFERENCES dim_company(company_key),
          FOREIGN KEY(metric_key) REFERENCES dim_metric(metric_key),
          FOREIGN KEY(period_key) REFERENCES dim_period(period_key),
          FOREIGN KEY(source_key) REFERENCES dim_source(source_key),
          FOREIGN KEY(value_type_key) REFERENCES dim_value_type(value_type_key),
          FOREIGN KEY(scope_key) REFERENCES dim_scope(scope_key)
        );
        CREATE TABLE fact_derived_metric (
          derived_metric_key INTEGER PRIMARY KEY,
          derived_metric_id TEXT NOT NULL UNIQUE,
          company_key INTEGER NOT NULL,
          metric_key INTEGER NOT NULL,
          period_key INTEGER NOT NULL,
          value REAL, unit TEXT, formula TEXT,
          FOREIGN KEY(company_key) REFERENCES dim_company(company_key),
          FOREIGN KEY(metric_key) REFERENCES dim_metric(metric_key),
          FOREIGN KEY(period_key) REFERENCES dim_period(period_key)
        );
        CREATE TABLE fact_evaluation (
          evaluation_key INTEGER PRIMARY KEY,
          evaluation_id TEXT NOT NULL UNIQUE,
          company_key INTEGER NOT NULL,
          rule_key INTEGER NOT NULL,
          period_key INTEGER NOT NULL,
          value REAL, result TEXT,
          FOREIGN KEY(company_key) REFERENCES dim_company(company_key),
          FOREIGN KEY(rule_key) REFERENCES dim_rule(rule_key),
          FOREIGN KEY(period_key) REFERENCES dim_period(period_key)
        );
        CREATE TABLE fact_evidence_edge (
          evidence_edge_key INTEGER PRIMARY KEY,
          from_id TEXT NOT NULL,
          relationship TEXT NOT NULL,
          to_id TEXT NOT NULL,
          UNIQUE(from_id, relationship, to_id)
        );

        CREATE INDEX fact_observation_company_metric_period
          ON fact_observation(company_key, metric_key, period_key);
        CREATE INDEX fact_observation_source
          ON fact_observation(source_key);
        CREATE INDEX fact_observation_value_type
          ON fact_observation(value_type_key);
        CREATE INDEX fact_derived_metric_company_metric_period
          ON fact_derived_metric(company_key, metric_key, period_key);
        CREATE INDEX fact_evaluation_company_rule
          ON fact_evaluation(company_key, rule_key);
        """
    )

    for table_name, rows in star["dimensions"].items():
        if not rows:
            continue
        columns = list(rows[0])
        placeholders = ",".join("?" for _ in columns)
        sql = f"INSERT INTO {table_name} ({','.join(columns)}) VALUES ({placeholders})"
        connection.executemany(sql, [[row.get(column) for column in columns] for row in rows])

    for table_name, rows in star["facts"].items():
        if not rows:
            continue
        columns = list(rows[0])
        placeholders = ",".join("?" for _ in columns)
        sql = f"INSERT INTO {table_name} ({','.join(columns)}) VALUES ({placeholders})"
        connection.executemany(sql, [[row.get(column) for column in columns] for row in rows])

    violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    connection.commit()
    connection.close()
    if violations:
        raise AssertionError(f"star schema foreign key violations: {violations[:5]}")
    if integrity != "ok":
        raise AssertionError(f"SQLite integrity check failed after star projection: {integrity}")


def publish_star() -> None:
    star = build_star(JSON_PATH)

    counts = star["audit"]["counts"]
    parity = (
        counts["source_observations"] == counts["fact_observations"]
        and counts["source_derived_metrics"] == counts["fact_derived_metrics"]
        and counts["source_evaluations"] == counts["fact_evaluations"]
        and counts["source_evidence_edges"] == counts["fact_evidence_edges"]
    )
    if not parity:
        raise AssertionError(f"star schema source/fact parity failed: {counts}")

    write_json(STAR_PATH, star)
    write_star_sqlite(star)
    print(
        "financial_star_schema="
        f"observations={counts['fact_observations']} "
        f"derived_metrics={counts['fact_derived_metrics']} "
        f"evaluations={counts['fact_evaluations']} "
        f"hash={star['content_hash']}"
    )


def publish_financial_database(args: argparse.Namespace) -> None:
    if args.annual_analysis:
        input_path, output_path = args.input or ANNUAL_INPUT, args.output or ANNUAL_OUTPUT
        source_path = str(input_path.relative_to(ROOT)) if input_path.is_relative_to(ROOT) else str(input_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(build_annual_analysis(load(input_path), source_path), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return
    if args.output is not None:
        global OUTPUT_DIR, JSON_PATH, SQLITE_PATH, STAR_PATH
        OUTPUT_DIR = args.output
        JSON_PATH = OUTPUT_DIR / "index.json"
        SQLITE_PATH = OUTPUT_DIR / "financial.db"
        STAR_PATH = OUTPUT_DIR / "star-schema.json"
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    if not args.star_only:
        publish_database()
    if args.star_only or args.with_star:
        publish_star()


logger = logging.getLogger("primary_facts_graph")
GRAPH_VERSION = "primary-facts-graph.v1"


class AuditState(TypedDict, total=False):
    snapshot: dict[str, Any]
    snapshot_hash: str
    normalized: dict[str, Any]
    audit: dict[str, Any]
    events: list[dict[str, Any]]
    status: str


def _event(state: AuditState, node: str, status: str, **fields: Any) -> list[dict[str, Any]]:
    event = {"node": node, "status": status, "event_index": len(state.get("events", [])), **fields}
    logger.info("graph_node_%s", status, extra={"node": node, **fields})
    return [*state.get("events", []), event]


def validate_snapshot(state: AuditState) -> AuditState:
    snapshot = state["snapshot"]
    required = {"schema_version", "as_of", "primary_api_generated_at", "primary_api_content_hash", "primary_period", "sources", "selection_rule"}
    errors = sorted(required - snapshot.keys())
    sources = snapshot.get("sources", [])
    if not sources:
        errors.append("sources must not be empty")
    source_required = {
        "id",
        "period_start",
        "period_end",
        "operating_cash_flow_usd",
        "capital_expenditures_usd",
        "operating_cash_flow_fact_tag",
        "capital_expenditures_fact_tag",
        "operating_cash_flow_accession",
        "capital_expenditures_accession",
        "operating_cash_flow_source_url",
        "capital_expenditures_source_url",
        "source_api_url",
        "source_kind",
    }
    ids: set[str] = set()
    periods: set[tuple[str, str]] = set()
    for index, source in enumerate(sources):
        missing = sorted(source_required - source.keys())
        if missing:
            errors.append(f"source[{index}] missing primary fields: {','.join(missing)}")
            continue
        if source["id"] in ids:
            errors.append(f"duplicate source id: {source['id']}")
        ids.add(source["id"])
        periods.add((source["period_start"], source["period_end"]))
        for key in ("operating_cash_flow_usd", "capital_expenditures_usd"):
            if isinstance(source[key], bool) or not isinstance(source[key], int):
                errors.append(f"source[{index}] {key} must be an integer USD fact")
    if len(periods) > 1:
        errors.append("sources must cover one common reported period")
    if any(source.get("operating_cash_flow_usd", 0) == 0 for source in sources):
        errors.append("operating cash flow must not be zero")
    valid = not errors
    return {
        **state,
        "snapshot_hash": content_hash(snapshot),
        "audit": {"valid_input": valid, "errors": errors, "graph_version": GRAPH_VERSION},
        "status": "validated" if valid else "blocked",
        "events": _event(state, "validate_snapshot", "success" if valid else "blocked", errors=errors),
    }


def aggregate_cash(sources: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    with TemporaryDirectory(prefix="quarterly-cash-audit-") as temp:
        work = Path(temp)
        source = work / "cash.ndjson"
        output = work / "summary.json"
        with source.open("w", encoding="utf-8") as port:
            for row in sources:
                port.write(json.dumps({
                    key: row[key] for key in (
                        "operating_cash_flow_usd", "capital_expenditures_usd",
                        "capital_expenditures_fact_tag",
                    )
                }) + "\n")
        run_dbt(work, "run", "--select", "mart_quarterly_cash_audit", "--vars", json.dumps({
            "quarterly_cash_input": str(source), "quarterly_cash_export": str(output),
        }))
        result, = json.loads(output.read_text(encoding="utf-8"))
    result = result["record"]
    audit = result.pop("cash_audit")
    return result, audit


def audit_cash_snapshot(state: AuditState) -> AuditState:
    normalized, audit = aggregate_cash(state["snapshot"]["sources"])
    state = {
        **state,
        "normalized": normalized,
        "events": _event(state, "normalize_metrics", "success", metric_count=len(normalized)),
    }
    return {
        **state,
        "audit": {**state["audit"], **audit},
        "status": "audited",
        "events": _event(state, "audit_facts", "success", finding_count=len(audit["findings"])),
    }


def finish(state: AuditState) -> AuditState:
    return {
        **state,
        "status": state.get("status", "blocked"),
        "events": _event(state, "finish", "success", final_status=state.get("status", "blocked")),
    }


def run_audit(snapshot: dict[str, Any]) -> AuditState:
    state = validate_snapshot({"snapshot": snapshot, "events": []})
    if state["audit"]["valid_input"]:
        state = audit_cash_snapshot(state)
    return finish(state)


def select_facts(api_path: Path) -> tuple[dict[str, Any], dict[str, str], list[dict[str, Any]]]:
    with TemporaryDirectory(prefix="primary-facts-snapshot-") as temp:
        work = Path(temp)
        output = work / "selection.json"
        run_dbt(work, "run", "--select", "mart_primary_facts_snapshot", "--vars", json.dumps({
            "primary_snapshot_input": str(api_path.resolve()), "primary_snapshot_export": str(output),
        }))
        selection, = json.loads(output.read_text(encoding="utf-8"))
    periods = selection["periods"]
    if not periods:
        raise SystemExit("no common reported quarter")
    if len(periods) != 1:
        raise SystemExit(f"ambiguous common quarters: {[(r['start'], r['end']) for r in periods]}")
    sources = selection["sources"]
    if not sources:
        raise SystemExit("no primary facts selected")
    return selection["header"], periods[0], sources


def write_audit(snapshot: dict[str, Any], destination: Path) -> None:
    result = run_audit(snapshot)
    if result["status"] == "blocked" or not result["audit"].get("valid_input"):
        raise SystemExit("quant audit blocked: " + "; ".join(result["audit"].get("errors", [])))
    write_json(destination, result)


def publish_quant_audit(args: argparse.Namespace) -> None:
    if args.audit_output:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.snapshot:
        saved = load(args.snapshot)
        snapshot = saved.get("snapshot", saved)
        if snapshot is not saved and saved.get("snapshot_hash") != content_hash(snapshot):
            raise SystemExit("quant audit blocked: saved snapshot hash mismatch")
        write_audit(snapshot, args.audit_output)
        return

    api, period, sources = select_facts(args.api)

    snapshot = {
        "schema_version": "primary-facts-snapshot.v1",
        "as_of": datetime.now(timezone.utc).isoformat(),
        "primary_api_generated_at": api["generated_at"],
        "primary_api_content_hash": api["content_hash"],
        "primary_period": period,
        "sources": sources,
        "selection_rule": "one unique largest cohort of public companies with exact quarterly primary facts; ambiguous cohorts stop the build",
    }
    write_json(args.output, snapshot)
    if args.audit_output:
        write_audit(snapshot, args.audit_output)
    print(f"facts_snapshot_sources={len(sources)} period={period['start']}..{period['end']}")


def publish_ai_infrastructure(args: argparse.Namespace) -> None:
    with TemporaryDirectory(prefix="ai-infrastructure-") as temp:
        work = Path(temp)
        output = work / "result.json"
        run_dbt(work, "run", "--select", "mart_ai_infrastructure_observations", "--vars", json.dumps({
            "ai_infrastructure_manual_input": str(args.manual.resolve()),
            "ai_infrastructure_regulatory_input": str(args.input.resolve()),
            "ai_infrastructure_view_export": str(output),
        }))
        result, = json.loads(output.read_text(encoding="utf-8"))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for filename, key in (("index.json", "publication"), ("coverage.json", "coverage")):
        (args.output_dir / filename).write_text(
            json.dumps(result[key], ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )


GENERATED_TABS = (
    "Company_Master", "Annual_Financials", "CapEx_Projects", "Facilities",
    "Orders_Backlog", "Customer_Commitments", "Project_Lifecycle",
    "Project_Economics", "Decision_Evidence", "Sources", "Coverage",
)


def build_projection(root: Path = ROOT) -> dict[str, list[list[Any]]]:
    sources = {
        "entities": (load_json(root / "data/registry/entities.json", {}) or {}).get("entities", []),
        **{name: load_jsonl(root / f"data/canonical/{name}.jsonl") for name in (
            "facts", "capex_projects", "facilities", "orders_backlog",
            "customer_commitments", "events",
        )},
    }
    with TemporaryDirectory(prefix="google-sheets-") as temp:
        work = Path(temp)
        source, output = work / "sources.json", work / "sheets.json"
        source.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
        run_dbt(work, "run", "--select", "+mart_google_sheets_projection", "--vars", json.dumps({
            "google_sheets_input": str(source), "google_sheets_export": str(output),
            "repo_root": str(root.resolve()),
        }), stdout=sys.stderr, env={"DBT_SEND_ANONYMOUS_USAGE_STATS": "false"})
        sheets = json.loads(output.read_text(encoding="utf-8"))

    for sheet in sheets:
        for cells in sheet["rows"][1:] if sheet["json_text_positions"] else ():
            for position in sheet["json_text_positions"]:
                cells[position] = json.dumps(cells[position], ensure_ascii=False, sort_keys=True)
    return {sheet["tab"]: sheet["rows"] for sheet in sheets}


def _google_json(url: str, token: str, *, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Google Sheets API failed: HTTP {exc.code}: {detail[:1000]}") from exc
    return json.loads(body.decode("utf-8")) if body else {}


def apply_projection(spreadsheet_id: str, projection: dict[str, list[list[Any]]], token: str) -> dict[str, Any]:
    """Replace generated view tabs from canonical data using Google Sheets API v4."""
    sid = urllib.parse.quote(spreadsheet_id, safe="")
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{sid}"
    metadata = _google_json(base + "?fields=sheets.properties.title", token)
    existing = {
        str(sheet.get("properties", {}).get("title"))
        for sheet in metadata.get("sheets", [])
        if sheet.get("properties", {}).get("title")
    }
    missing = [name for name in GENERATED_TABS if name not in existing]
    if missing:
        _google_json(
            base + ":batchUpdate",
            token,
            method="POST",
            payload={"requests": [{"addSheet": {"properties": {"title": name}}} for name in missing]},
        )

    ranges = [f"{name}!A:ZZ" for name in GENERATED_TABS]
    _google_json(base + "/values:batchClear", token, method="POST", payload={"ranges": ranges})

    data = [
        {
            "range": f"{name}!A1",
            "majorDimension": "ROWS",
            "values": projection.get(name, [[]]),
        }
        for name in GENERATED_TABS
    ]
    result = _google_json(
        base + "/values:batchUpdate",
        token,
        method="POST",
        payload={"valueInputOption": "RAW", "includeValuesInResponse": False, "data": data},
    )
    return {
        "spreadsheet_id": spreadsheet_id,
        "tabs_created": missing,
        "tabs_written": list(GENERATED_TABS),
        "updated_cells": result.get("totalUpdatedCells", 0),
        "updated_rows": result.get("totalUpdatedRows", 0),
    }


def publish_google_sheets(args: argparse.Namespace) -> None:
    projection = build_projection(args.root)
    summary: dict[str, Any] = {name: max(len(rows) - 1, 0) for name, rows in projection.items()}
    if not args.dry_run:
        write_json(args.output_json, {"schema_version": "google-sheets-projection.v1", "tabs": projection})

    if args.apply:
        token = os.getenv(args.access_token_env) or os.getenv("GOOGLE_SHEETS_BEARER_TOKEN")
        if not token:
            raise SystemExit(
                f"Missing OAuth token. Set {args.access_token_env} or GOOGLE_SHEETS_BEARER_TOKEN with Sheets write scope."
            )
        summary["apply"] = apply_projection(args.spreadsheet_id, projection, token)

    print(json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2))


def build_canonical_api(root: Path = ROOT, *, orders_only: bool = False, site: bool = False) -> dict[str, int]:
    output = root / "site/public/api/v2"
    canonical = root / "data/canonical"
    source_files = {path.stem: str(path.resolve()) for path in canonical.glob("*.jsonl")}
    entity_registry = root / "data/registry/entities.json"
    with TemporaryDirectory(prefix="canonical-api-") as temp:
        work = Path(temp)
        export = work / "datasets.json"
        market_input = root / "data/market_positioning/observations.json"
        market_output = work / "market-positioning.json"
        selectors = ["+mart_canonical_api_publication"]
        market_vars = {}
        if site:
            selectors.append("int_market_positioning_publication")
            market_vars = {
                "market_publication_snapshot": True,
                "market_publication_input": str(market_input.resolve(strict=True)),
                "market_publication_export": str(market_output),
            }
        run_dbt(work, "run", "--select", *selectors, "--vars", json.dumps({
            "canonical_source_files": source_files,
            "canonical_entity_registry": str(entity_registry.resolve()) if entity_registry.exists() else "",
            "canonical_verified_export": str(export), "canonical_site_export": site,
            "canonical_orders_only": orders_only, "repo_root": str(root.resolve()), **market_vars,
        }))
        publications = json.loads(export.read_text(encoding="utf-8"))
        if site:
            market, = json.loads(market_output.read_text(encoding="utf-8"))
            write_json(root / "site/public/api/v1/market-positioning/index.json", {
                **market,
                "comparison_coverage": json.loads((market_input.parent / "source_registry.json").read_text(encoding="utf-8")).get("comparison_coverage", []),
                "methodology_url": "https://github.com/KAFKA2306/semiconductor-earnings-model/blob/main/docs/market-positioning-pipeline.md",
            })

    counts: dict[str, int] = {}
    for row in publications:
        write_json(output / row["path"], row["payload"])
        counts[row["path"]] = row["record_count"]
    return counts



def build_project_analysis(root: Path = ROOT) -> dict[str, int]:
    with TemporaryDirectory(prefix="capex-analysis-") as work:
        export = Path(work) / "capex-project-analysis.json"
        run_dbt(Path(work), "run", "--select", "+mart_capex_project_analysis", "--vars", json.dumps({
            "repo_root": str(root.resolve()), "capex_project_analysis_export": str(export),
        }))
        payloads, = json.loads(export.read_text(encoding="utf-8"))

    project_count = payloads.pop("project_count")
    for name, payload in payloads.items():
        write_json(root / "data/derived" / f"{name}.json", payload)
    return {
        "projects": project_count, "economics": project_count, "earnings_inputs": project_count,
        "facts": len(load_jsonl(root / "data/canonical/facts.jsonl")),
    }


_PUBLICATION_WATCH_ROOTS = [
    "data/raw/google_sheets_import",
    "data/raw/company_ir",
    "data/canonical",
    "data/derived",
    "data/conflicts",
]


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def collect_file_status(root: Path) -> dict:
    files = []
    for rel in _PUBLICATION_WATCH_ROOTS:
        base = root / rel
        if not base.exists():
            continue
        for path in sorted(p for p in base.rglob("*") if p.is_file()):
            stat = path.stat()
            files.append({
                "path": path.relative_to(root).as_posix(),
                "sha256": _file_sha256(path),
                "bytes": stat.st_size,
                "mtime_utc": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            })
    digest = hashlib.sha256(
        "\n".join(f"{f['path']}\t{f['sha256']}" for f in files).encode()
    ).hexdigest()
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tree_sha256": digest,
        "file_count": len(files),
        "files": files,
    }


def nonempty_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def semantic_sha256(lines: list[str]) -> str:
    """Hash JSONL records by parsed value, ignoring whitespace-only formatting changes."""
    records = []
    for line in lines:
        value = json.loads(line)
        records.append(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    payload = "\n".join(records).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def baseline_text(root: Path, rel: str) -> str | None:
    result = subprocess.run(
        ["git", "show", f"HEAD:{rel}"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def collect_semantic_diff(root: Path) -> dict:
    tables = {}
    changed = False
    for path in sorted((root / "data/canonical").glob("*.jsonl")):
        rel = path.relative_to(root).as_posix()
        current_text = path.read_text(encoding="utf-8")
        current_lines = nonempty_lines(current_text)
        current = len(current_lines)
        current_hash = semantic_sha256(current_lines)
        baseline = baseline_text(root, rel)
        baseline_rows, baseline_hash = None, None
        if baseline == current_text:
            baseline_rows, baseline_hash = current, current_hash
        elif baseline is not None:
            baseline_lines = nonempty_lines(baseline)
            baseline_rows, baseline_hash = len(baseline_lines), semantic_sha256(baseline_lines)
        delta = None if baseline_rows is None else current - baseline_rows
        table_changed = baseline_hash is None or current_hash != baseline_hash
        changed = changed or table_changed
        tables[path.stem] = {
            "baseline_rows": baseline_rows,
            "current_rows": current,
            "delta_rows": delta,
            "baseline_semantic_sha256": baseline_hash,
            "current_semantic_sha256": current_hash,
            "semantic_change": table_changed,
        }
    return {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "semantic_change": changed,
        "tables": tables,
    }


def write_publication_metadata(root: Path) -> None:
    for filename, payload in (
        ("canonical-ledger-status.json", collect_file_status(root)),
        ("canonical-semantic-diff.json", collect_semantic_diff(root)),
    ):
        out = root / "data" / "audit" / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(out.relative_to(root))


def publish_canonical_api(args: argparse.Namespace) -> None:
    if args.analysis_only:
        print(build_project_analysis(args.root))
        return
    if not args.metadata_only:
        print(build_canonical_api(args.root, orders_only=args.orders_only, site=args.site))
    if args.with_metadata or args.metadata_only:
        write_publication_metadata(args.root)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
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
    canonical = modes.add_parser("canonical", help="Publish canonical ledger and project analysis datasets.")
    canonical.add_argument("--root", type=Path, default=ROOT)
    mode = canonical.add_mutually_exclusive_group()
    mode.add_argument("--analysis-only", action="store_true")
    mode.add_argument("--orders-only", action="store_true")
    mode.add_argument("--site", action="store_true")
    mode.add_argument("--with-metadata", action="store_true")
    mode.add_argument("--metadata-only", action="store_true")
    canonical.set_defaults(handler=publish_canonical_api)
    database = modes.add_parser("financial-database", help="Publish JSON, SQLite, and the Kioxia annual analysis.")
    mode = database.add_mutually_exclusive_group()
    mode.add_argument("--with-star", action="store_true", help="Publish the database and its analysis tables")
    mode.add_argument("--star-only", action="store_true", help="Rebuild analysis tables from a saved financial database")
    mode.add_argument("--annual-analysis", action="store_true", help="Publish the Kioxia annual EDINET DB analysis")
    database.add_argument("--input", type=Path)
    database.add_argument("--output", type=Path)
    database.set_defaults(handler=publish_financial_database, user_agent=None)
    quant = modes.add_parser("quant-audit", help="Publish and audit a snapshot of same-quarter primary facts.")
    quant.add_argument("--api", type=Path, default=Path("site/public/api/v1/index.json"))
    quant.add_argument("--output", type=Path, default=Path("data/quant_audit/semiconductor_latest.json"))
    quant.add_argument("--snapshot", type=Path, help="Audit a saved snapshot or published audit without rebuilding it")
    quant.add_argument("--audit-output", type=Path)
    quant.set_defaults(handler=publish_quant_audit)
    infrastructure = modes.add_parser("ai-infrastructure", help="Publish dbt-validated AI infrastructure observations.")
    infrastructure.add_argument("--manual", type=Path, default=Path("data/financial_db/ai_infrastructure_observations.json"))
    infrastructure.add_argument("--input", type=Path, default=Path("data/financial_db/ai_infrastructure_sec_cash_ppe.json"))
    infrastructure.add_argument("--output-dir", type=Path, default=Path("site/public/api/v1/ai-infrastructure"))
    infrastructure.set_defaults(handler=publish_ai_infrastructure)
    sheets = modes.add_parser("google-sheets", help="Publish dbt views for Google Sheets.")
    sheets.add_argument("--root", type=Path, default=ROOT)
    sheets.add_argument("--output-json", type=Path, default=Path("data/derived/google_sheets_projection.json"))
    sheets.add_argument("--spreadsheet-id", help="Target spreadsheet for --apply. The canonical ledger remains the source of truth.")
    sheets.add_argument("--apply", action="store_true", help="Replace generated tabs in the target Google Sheet.")
    sheets.add_argument("--access-token-env", default="GOOGLE_OAUTH_ACCESS_TOKEN")
    sheets.add_argument("--dry-run", action="store_true")
    sheets.set_defaults(handler=publish_google_sheets)
    args = parser.parse_args()
    if args.dataset == "google-sheets":
        if args.apply and args.dry_run:
            sheets.error("--apply and --dry-run are mutually exclusive")
        if args.apply and not args.spreadsheet_id:
            sheets.error("--spreadsheet-id is required with --apply")
    if args.dataset == "quant-audit" and args.snapshot is not None and args.audit_output is None:
        quant.error("--snapshot requires --audit-output")
    if args.dataset == "financial-database" and not args.annual_analysis and args.input is not None:
        database.error("--input requires --annual-analysis")
    if args.dataset in {"primary", "profit", "demand", "resilience"} and not getattr(args, "research_only", False) and not args.user_agent:
        raise SystemExit("SEC_USER_AGENT is required; do not use an unidentified or browser-shaped identity")
    args.handler(args)


if __name__ == "__main__":
    main()
