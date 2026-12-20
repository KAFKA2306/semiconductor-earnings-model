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

import asyncio
import errno
import fnmatch
import hmac
import math
import re
import shutil
import statistics
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from functools import cache
from http import HTTPStatus
from pathlib import PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Callable, Iterator, Mapping, Sequence
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from src.io.get import API_URLS, companyfacts_file, load_json, load_jsonl, project_section, request_json, run_source_dbt, sha256_path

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
            fact_tags = entity["fact_tags"]
            row.update(cik=int(cik), submissions=sec_submissions(cik, user_agent), fact_tags=fact_tags)
            if fact_tags:
                path, retrieved_at = companyfacts_file(cik, user_agent, work)
                sources.add(str(path))
                row.update(source_api_url=SEC_COMPANYFACTS.format(cik=int(cik)),
                           retrieved_at=retrieved_at, path=str(path), source_sha256=sha256_path(path))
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


def content_hash(payload: object) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def research_sec_entities(registered: list[dict[str, Any]], *, include_ifrs: bool = False) -> list[dict[str, Any]]:
    """Reuse identity-verified USD research issuers in the existing SEC APIs."""
    manifest = load_json(ROOT / "data/earnings_ledger/verified_research_sec_backfill_manifest.json")
    registry = load_json(ROOT / "data/registry/entities.json")
    universe = next(row for row in registry["research_universes"] if row["id"] == "semiconductor-research-50")
    members = {row["entity_id"]: row for row in universe["members"]}
    entities = {row["id"]: row for row in registry["entities"]}
    existing = {int(row["cik"]) for row in registered}
    existing_ids = {row["id"] for row in registered}
    additions = []
    for source in manifest["companies"]:
        entity_id = source["entity_id"]
        if (entity_id not in members or source.get("identity_verified") is not True
                or source.get("taxonomy") not in (("us-gaap", "ifrs-full") if include_ifrs else ("us-gaap",))
                or source.get("currency") != "USD"
                or source.get("status") != "covered" or int(source["cik"]) in existing):
            continue
        tags = source.get("selected_tags") or {}
        if not tags.get("revenue"):
            continue
        if (source.get("source_url") != SEC_COMPANYFACTS.format(cik=int(source["cik"]))
                or source.get("identity_source_url") != SEC_SUBMISSIONS.format(cik=int(source["cik"]))
                or len(source.get("identity_payload_sha256") or "") != 64):
            raise ValueError(f"Invalid verified SEC research identity: {entity_id}")
        if source["company_id"] in existing_ids:
            raise ValueError(f"Duplicate SEC company identifier: {source['company_id']}")
        entity = entities[entity_id]
        additions.append({
            "id": source["company_id"], "research_entity_id": entity_id,
            "name": entity.get("company_name") or entity.get("name"),
            "ticker": source["ticker"], "cik": str(source["cik"]),
            "taxonomy": source["taxonomy"],
            "role": "semiconductor-equipment" if members[entity_id]["value_chain_stage"]
                    == "equipment" else "semiconductor",
            "revenue_tag": tags["revenue"],
            "operating_income_tag": tags.get("operating_income") or "OperatingIncomeLoss",
        })
        existing.add(int(source["cik"]))
        existing_ids.add(source["company_id"])
    return [*registered, *additions]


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
                    "path": str(path), "taxonomy": entity.get("taxonomy", "us-gaap"),
                    "source_sha256": sha256_path(path), "revenue_tag": entity["revenue_tag"],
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
    entities = research_sec_entities(registry["entities"], include_ifrs=True) if args.registry.resolve() == SEMICONDUCTOR_ENTITIES else registry["entities"]
    companies, cohort, facts = build_profit_companies(entities, args.user_agent)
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
                "url": SEC_COMPANYFACTS.format(cik=cik), "source_sha256": sha256_path(path),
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
        run_dbt(work, "run", "--select", "+mart_semiconductor_research_comparison",
            "--vars", json.dumps({
            "semiconductor_research_resilience": str(resilience.resolve()),
            "semiconductor_research_profit": str(profit.resolve()),
            "semiconductor_research_benchmark": str(benchmark.resolve()),
            "semiconductor_research_export": str(output),
        }))
        result, = json.loads(output.read_text(encoding="utf-8"))
    issue336 = result["issue_336"]
    issue336["content_hash"] = content_hash({
        "schema_version": "semiconductor-issue-336-research.v1",
        **issue336,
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
    entities = research_sec_entities(registry["entities"], include_ifrs=True) if args.registry.resolve() == SEMICONDUCTOR_ENTITIES else registry["entities"]
    companies, scenarios = build_annual_companies(entities, args.user_agent)
    generated_at = datetime.now(timezone.utc).isoformat()
    payload_core = {
        "schema_version": "semiconductor-resilience-api.v1",
        "generated_at": generated_at,
        "target": registry["target"],
        "source_policy": "Only annual SEC 10-K, 20-F and 40-F USD US-GAAP or IFRS Companyfacts are used. Liquid reserve is cash plus same-filing current investments, or cash only. Retained earnings is displayed but never treated as spendable cash.",
        "calculation_policy": {
            "free_cash_flow": "operating cash flow - absolute capital expenditures",
            "liquid_reserve": "cash and cash equivalents plus short-term investments from the same filing, otherwise cash only",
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
        "semiconductor_registry_entity": semiconductor_registry.get("entities", []),
    }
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
    core={"schema_version":"financial-database.v3","extensions":["nand-operating-kpis.v1"],"source_api_hashes":{"primary":primary.get("snapshot_hash") or primary.get("content_hash"),"semiconductor_research":research.get("content_hash"),"semiconductor_entity_registry":content_hash(semiconductor_registry),"earnings_source_registry":content_hash(load(ROOT/"data/earnings_ledger/source_registry.json")),"metric_catalog":content_hash(catalog),"manual_observations":content_hash(manual),"micron_business_unit_revenue_fy2026":content_hash(micron_bu),"micron_business_unit_operating_margin_fy2026":content_hash(micron_bu_margin),"industry_entities":content_hash(industry),"nand_kpi_observations":content_hash(ledger),"nand_kpi_collection_state":content_hash(state)},"catalog":catalog,**projection,"derived_metrics":metrics,"evaluations":evaluations,"collection_state":{"nand_kpi":state}}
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


def _main_core_datasets(argv: list[str] | None = None) -> None:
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
    args = parser.parse_args(argv)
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

# === Consolidated section: build_earnings_ledger_publication ===
LEDGER = ROOT / "data" / "earnings_ledger"
EARNINGS_PUBLIC_PATH = ROOT / "site" / "public" / "api" / "v1" / "earnings-ledger" / "index.json"
SNAPSHOT = LEDGER / "publication_latest.json"
HISTORY_ORDER_NAME = "history_order_latest.json"
CROSS_LEDGER_IDENTITY_OUTPUT = LEDGER / "cross_ledger_identity_audit_latest.json"

COHERENCE_ARTIFACTS = (
    "source_registry_audit_latest.json",
    "audit_latest.json",
    "rejection_reason_audit_latest.json",
    "semantic_duplicate_audit_latest.json",
    "period_normalization_latest.json",
    "accounting_basis_audit_latest.json",
    "published_at_audit_latest.json",
    "evidence_latest.json",
    "consensus_separation_audit_latest.json",
    "publication_latest.json",
)

# These artifacts already expose a timezone-aware run_at and are produced in the same
# ledger workflow as audit_latest.json. Artifacts without run_at remain covered by the
# existing existence/schema/PASS/issues checks rather than fabricating a timestamp.
RUN_BOUND = (
    "semantic_duplicate_audit_latest.json",
    "period_normalization_latest.json",
    "accounting_basis_audit_latest.json",
    "published_at_audit_latest.json",
)
MAX_RUN_SKEW_SECONDS = 300


AUDITS = {
    "ledger": "audit_latest.json",
    "semantic_duplicates": "semantic_duplicate_audit_latest.json",
    "period_normalization": "period_normalization_latest.json",
    "accounting_basis": "accounting_basis_audit_latest.json",
    "evidence": "evidence_latest.json",
}




def load_events(path: Path, *, required: bool = False) -> list[dict]:
    if not required and not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def require_pass(name: str, payload: dict) -> None:
    status = payload.get("status")
    if status is not None and status != "PASS":
        raise SystemExit(f"{name} audit is not PASS: {status}")
    if payload.get("issues"):
        raise SystemExit(f"{name} audit contains issues")


def parse_timestamp(value: str, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f"required timestamp missing: {field}")
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise SystemExit(f"invalid timestamp: {field}") from exc
    if parsed.tzinfo is None:
        raise SystemExit(f"timezone missing: {field}")
    return parsed.astimezone(timezone.utc)


def _dbt_export(model: str | tuple[str, ...], work: Path, **variables: str | bool) -> None:

    run_source_dbt(
        work, "run", "--select", *((model,) if isinstance(model, str) else model), "--vars", json.dumps(variables),
        database="publication", stdout=sys.stderr,
        env={"DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
    )


def project_public_events(
    events: list[dict], run_at: datetime, *,
    history_projection: tuple[bytes, Path] | None = None,
) -> tuple[list[dict], int]:
    if not events and history_projection is None:
        return [], 0
    with TemporaryDirectory(prefix="earnings-publication-") as temp:
        root = Path(temp)
        source = root / "events.ndjson"
        output = root / "published.json"
        with source.open("w", encoding="utf-8") as port:
            for ordinal, record in enumerate(events):
                if record.get("freshness") != "PASS":
                    raise SystemExit(f"non-PASS event cannot be published: {record.get('event_id')}")
                published = parse_timestamp(record.get("published_at"), "event.published_at")
                port.write(json.dumps({
                    "ordinal": ordinal,
                    "published_utc": published.replace(tzinfo=None).isoformat(),
                    "record": record,
                }, ensure_ascii=False) + "\n")
        models = []
        variables = {}
        if events:
            models.append("mart_earnings_ledger_publication")
            variables.update(
                earnings_publication_input=str(source),
                earnings_publication_run_at=run_at.replace(tzinfo=None).isoformat(),
                earnings_publication_export=str(output),
            )
        if history_projection is not None:
            raw, history_output = history_projection
            snapshot = root / "canonical.ndjson"
            snapshot.write_bytes(raw)
            models.append("mart_earnings_history_order")
            variables.update(
                earnings_history_input=str(snapshot), earnings_history_export=str(history_output),
            )
        _dbt_export(tuple(models), root, **variables)
        if not events:
            return [], 0
        result, = json.loads(output.read_text(encoding="utf-8"))
    if rejected := result["rejected"]:
        raise SystemExit(f"{rejected['disposition']} event cannot be published: {rejected['event_id']}")
    return result["events"], result["expired_total"]


def build_publication(*, history_output: Path | None = None) -> dict:
    audits: dict[str, dict] = {}
    for name, filename in AUDITS.items():
        path = LEDGER / filename
        if not path.exists():
            raise SystemExit(f"required audit artifact missing: {filename}")
        payload = load_json(path)
        require_pass(name, payload)
        audits[name] = payload

    ledger_audit = audits["ledger"]
    run_at = parse_timestamp(ledger_audit.get("run_at"), "audit_latest.run_at")
    source = LEDGER / "events.ndjson"
    raw = source.read_bytes() if source.is_file() else None
    events = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()] if raw is not None else []
    history = (raw, history_output) if raw is not None and history_output is not None else None
    ledger_accepted_total = ledger_audit.get("accepted_events_total")
    if ledger_accepted_total != len(events):
        raise SystemExit(
            f"accepted event count mismatch: audit={ledger_accepted_total} events={len(events)}"
        )

    safe_events, expired_events_total = project_public_events(events, run_at, history_projection=history)

    return {
        "schema_version": "earnings-ledger-publication.v1",
        "generated_from_run_at": ledger_audit.get("run_at"),
        "audit_status": "PASS",
        "accepted_events_total": len(safe_events),
        "ledger_accepted_events_total": ledger_accepted_total,
        "expired_events_total": expired_events_total,
        "rejected_events_total": ledger_audit.get("rejected_events_total"),
        "unsupported_or_disabled_sources": ledger_audit.get(
            "unsupported_or_disabled_sources", []
        ),
        "events": safe_events,
        "audit_artifacts": {name: filename for name, filename in AUDITS.items()},
        "contract": {
            "primary_sources_only": True,
            "freshness_gate_hours": 24,
            "publication_rechecks_freshness": True,
            "fail_closed": True,
            "unverified_values_published": False,
        },
    }


def parse_dt(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise RuntimeError(f"timezone missing: {value}")
    return dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def build_source_state(
    registry: dict[str, Any],
    audit: dict[str, Any],
    state: dict[str, Any],
    accepted: list[dict[str, Any]],
    rejected: list[dict[str, Any]],
) -> dict[str, Any]:
    if audit.get("status") != "PASS" or audit.get("issues") not in ([], None):
        raise RuntimeError("latest ledger audit must be PASS with no issues")
    if state.get("audit_status") != "PASS":
        raise RuntimeError("latest ledger state must be PASS")
    run_at_raw = audit.get("run_at")
    if not run_at_raw or state.get("last_run_at") != run_at_raw:
        raise RuntimeError("ledger audit/state run binding mismatch")
    run_at = parse_dt(str(run_at_raw))

    buckets: dict[str, list[dict[str, Any]]] = {}
    for disposition, rows in (("accepted", accepted), ("rejected", rejected)):
        validated = buckets[disposition] = []
        for row in rows:
            event_id = row.get("event_id")
            published_at = row.get("published_at")
            if not event_id or not published_at:
                raise RuntimeError("ledger row missing event_id/published_at")
            published = parse_dt(str(published_at))
            adapter, company_id = row.get("source_adapter"), row.get("company_id")
            if not adapter or not company_id:
                raise RuntimeError("ledger row missing source_adapter/company_id")
            validated.append({
                "source_adapter": adapter,
                "company_id": company_id,
                "event_id": str(event_id),
                "published_at": iso(published),
            })
    output_sources = []
    with TemporaryDirectory(prefix="earnings-source-state-") as temp:
        work = Path(temp)
        source, output = work / "sources.json", work / "result.json"
        source.write_text(json.dumps({
            "sources": registry.get("sources"), "source_status": audit.get("source_status"),
            "ledgers": buckets, "run_at": iso(run_at),
        }), encoding="utf-8")
        _dbt_export("mart_earnings_source_state", work,
                    earnings_source_state_input=str(source), earnings_source_state_export=str(output))
        for item in load_json(output):
            record = item["record"]
            if item["kind"] == "invalid":
                raise RuntimeError(record["reason"])
            if item["kind"] == "unmapped":
                raise RuntimeError(
                    "ledger row cannot be mapped to exactly one source: "
                    f"adapter={record['adapter']!r} company_id={record['company_id']!r}"
                )
            output_sources.append(record)

    return {
        "schema_version": "earnings-source-state.v1",
        "generated_from_run_at": iso(run_at),
        "sources": output_sources,
        "contract": {
            "derived_from_persisted_ledgers_only": True,
            "audit_state_run_binding_required": True,
            "timezone_required": True,
            "failed_source_persistence": "forbidden",
        },
    }


def write_source_state() -> int:
    result = build_source_state(
        load_json(LEDGER / "source_registry.json"),
        load_json(LEDGER / "audit_latest.json"),
        load_json(LEDGER / "state.json"),
        load_events(LEDGER / "events.ndjson", required=True),
        load_events(LEDGER / "rejected.ndjson", required=True),
    )
    (LEDGER / "source_state.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "sources": len(result["sources"])}, ensure_ascii=False))
    return 0


def load_identity_ledger(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError(f"{path.name}:{line_number} must be a JSON object")
        rows.append(value)
    return rows


def normalize_url(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    parts = urlsplit(value.strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, ""))


def audit_cross_ledger_identity(accepted: list[dict], rejected: list[dict]) -> dict:
    with TemporaryDirectory(prefix="earnings-identity-") as temp:
        work = Path(temp)
        source, output = work / "events.ndjson", work / "identity.json"
        with source.open("w", encoding="utf-8") as port:
            for ledger, rows in (("accepted", accepted), ("rejected", rejected)):
                for ordinal, row in enumerate(rows, start=1):
                    port.write(json.dumps({
                        "ledger": ledger,
                        "ordinal": ordinal,
                        "record": {key: row.get(key) for key in ("event_id", "source_adapter", "accession_number")},
                        "normalized_url": normalize_url(row.get("source_url")),
                    }, ensure_ascii=False) + "\n")
        _dbt_export(
            "mart_earnings_cross_ledger_identity", work,
            earnings_identity_input=str(source), earnings_identity_export=str(output),
        )
        result, = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "earnings-cross-ledger-identity-audit.v1",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        **result,
        "contract": (
            "an event identity may exist in exactly one ledger state; event_id, SEC accession, "
            "and normalized primary-source URL are checked without inventing missing identifiers"
        ),
    }


def write_cross_ledger_identity() -> int:
    try:
        result = audit_cross_ledger_identity(
            load_identity_ledger(LEDGER / "events.ndjson"),
            load_identity_ledger(LEDGER / "rejected.ndjson"),
        )
    except (json.JSONDecodeError, ValueError) as exc:
        result = {
            "schema_version": "earnings-cross-ledger-identity-audit.v1",
            "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "issues": [{"code": "LEDGER_PARSE_ERROR", "detail": str(exc)}],
            "status": "FAIL",
        }
    CROSS_LEDGER_IDENTITY_OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def parse_coherence_timestamp(value: object, *, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing timestamp: {field}")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise ValueError(f"timezone missing: {field}")
    return parsed.astimezone(timezone.utc)


def audit_run_coherence(ledger: Path = LEDGER) -> dict:
    inputs: list[dict] = []
    payloads: dict[str, dict] = {}
    for name in COHERENCE_ARTIFACTS:
        item = {"name": name}
        inputs.append(item)
        path = ledger / name
        if not path.is_file():
            item["read_issue"] = f"MISSING_ARTIFACT:{name}"
            continue
        try:
            payload = load_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            item["read_issue"] = f"INVALID_JSON:{name}:{type(exc).__name__}"
            continue
        payloads[name] = payload
        status = payload.get("status", payload.get("audit_status"))
        item.update(status=status, status_label=str(status), issues=payload.get("issues", []),
                    schema_version=payload.get("schema_version"))

    ledger_audit = payloads.get("audit_latest.json")
    publication = payloads.get("publication_latest.json")
    state: dict[str, Any] = {"artifacts": inputs, "run_bound": [], "max_skew_seconds": MAX_RUN_SKEW_SECONDS}
    if ledger_audit is not None:
        ledger_run_at_raw = ledger_audit.get("run_at")
        try:
            ledger_run_at = parse_coherence_timestamp(ledger_run_at_raw, field="audit_latest.json.run_at")
        except (TypeError, ValueError) as exc:
            state["run_at_error"] = f"INVALID_LEDGER_RUN_AT:{exc}"
        else:
            state["ledger_run_at"] = ledger_run_at.isoformat()
            for name in RUN_BOUND:
                if (payload := payloads.get(name)) is None:
                    continue
                try:
                    run_at = parse_coherence_timestamp(payload.get("run_at"), field=f"{name}.run_at")
                except (TypeError, ValueError) as exc:
                    state["run_bound"].append({"name": name, "error": f"INVALID_ARTIFACT_RUN_AT:{name}:{exc}"})
                else:
                    state["run_bound"].append({"name": name, "run_at": run_at.isoformat()})

        if publication is not None:
            source_run_at = publication.get("generated_from_run_at")
            state["publication"] = {
                "accepted": ledger_audit.get("accepted_events_total"),
                "reported": {key: publication[key] for key in (
                    "ledger_accepted_events_total", "events_total",
                    "accepted_events_total", "expired_events_total",
                ) if key in publication},
                "ledger_run_at": ledger_run_at_raw if isinstance(ledger_run_at_raw, str) and ledger_run_at_raw else None,
                "source_run_at": source_run_at if isinstance(source_run_at, str) and source_run_at else None,
            }

    issues = [row["read_issue"] for row in inputs] if not payloads else []
    artifacts = []
    if payloads:
        with TemporaryDirectory(prefix="earnings-coherence-") as temp:
            work = Path(temp)
            source, output = work / "runs.json", work / "issues.json"
            source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            _dbt_export(
                "mart_earnings_run_coherence", work,
                earnings_coherence_input=str(source), earnings_coherence_export=str(output),
            )
            for row in load_json(output):
                if row["issue"] is not None:
                    issues.append(row["issue"])
                if row["artifact_row"] is not None:
                    artifacts.append(row["artifact_row"])

    return {
        "schema_version": "earnings-run-coherence-audit.v2",
        "required_artifacts": list(COHERENCE_ARTIFACTS),
        "required_artifacts_total": len(COHERENCE_ARTIFACTS),
        "checked_artifacts_total": len(artifacts),
        "run_bound_artifacts": list(RUN_BOUND),
        "max_run_skew_seconds": MAX_RUN_SKEW_SECONDS,
        "artifacts": artifacts,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": (
            "A ledger run is publishable only when every required audit artifact exists, parses as JSON, "
            "declares a schema version, reports PASS, contains zero audit issues, every timestamped run-bound "
            "derived audit was generated within 300 seconds of the audited ledger run, and the publication is "
            "bound to the exact same ledger run_at. The publication may omit events older than 24 hours, but "
            "its fresh plus expired counts must reconcile exactly to the audited ledger count."
        ),
    }


def write_run_coherence() -> int:
    result = audit_run_coherence()
    (LEDGER / "run_coherence_audit_latest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "PASS" else 1


CORE_ARTIFACTS = (
    "events.ndjson",
    "rejected.ndjson",
    "source_registry.json",
    "state.json",
    "audit_latest.json",
    "publication_latest.json",
    "source_state.json",
)

DERIVED_AUDIT_ARTIFACTS = (
    "semantic_duplicate_audit_latest.json",
    "period_normalization_latest.json",
    "accounting_basis_audit_latest.json",
    "rejection_reason_audit_latest.json",
    "published_at_audit_latest.json",
    "source_registry_audit_latest.json",
    "consensus_separation_audit_latest.json",
)

LINEAGE_ARTIFACTS = CORE_ARTIFACTS + DERIVED_AUDIT_ARTIFACTS
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _read_lineage_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"invalid required JSON artifact: {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"required JSON artifact is not an object: {path.name}")
    return value


def sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def require_clean_audit(name: str, value: dict) -> None:
    if value.get("status") != "PASS":
        raise RuntimeError(f"derived audit is not PASS: {name}")
    if value.get("issues") != []:
        raise RuntimeError(f"derived audit has issues: {name}")


def build_manifest(ledger_dir: Path = LEDGER) -> dict:
    missing = [name for name in LINEAGE_ARTIFACTS if not (ledger_dir / name).is_file()]
    if missing:
        raise RuntimeError(f"missing required lineage artifacts: {', '.join(missing)}")

    state = _read_lineage_json(ledger_dir / "state.json")
    audit = _read_lineage_json(ledger_dir / "audit_latest.json")
    publication = _read_lineage_json(ledger_dir / "publication_latest.json")
    source_state = _read_lineage_json(ledger_dir / "source_state.json")

    run_at = state.get("last_run_at")
    if not isinstance(run_at, str) or not run_at:
        raise RuntimeError("state.last_run_at is required")
    if state.get("audit_status") != "PASS":
        raise RuntimeError("state audit_status is not PASS")
    if audit.get("status") != "PASS" or audit.get("issues") != []:
        raise RuntimeError("ledger audit is not a clean PASS")

    bindings = {
        "audit_latest.json": audit.get("run_at"),
        "publication_latest.json": publication.get("generated_from_run_at"),
        "source_state.json": source_state.get("generated_from_run_at"),
    }
    mismatched = {name: value for name, value in bindings.items() if value != run_at}
    if mismatched:
        raise RuntimeError(f"run binding mismatch: expected {run_at}, got {mismatched}")
    if publication.get("audit_status") != "PASS":
        raise RuntimeError("publication audit_status is not PASS")

    for name in DERIVED_AUDIT_ARTIFACTS:
        require_clean_audit(name, _read_lineage_json(ledger_dir / name))

    artifacts = []
    for name in LINEAGE_ARTIFACTS:
        path = ledger_dir / name
        artifacts.append(
            {
                "path": f"data/earnings_ledger/{name}",
                "sha256": sha256_file(path),
                "size_bytes": path.stat().st_size,
            }
        )

    return {
        "schema_version": "earnings-ledger-lineage.v2",
        "generated_from_run_at": run_at,
        "status": "PASS",
        "artifacts": artifacts,
        "contract": {
            "sha256_bound": True,
            "single_run_binding_required": True,
            "ledger_audit_pass_required": True,
            "publication_audit_pass_required": True,
            "derived_audit_clean_pass_required": True,
            "fail_closed": True,
        },
    }


def verify_manifest(root: Path, manifest_path: Path) -> dict[str, object]:
    root = root.resolve()
    manifest_path = manifest_path.resolve()
    if root != manifest_path and root not in manifest_path.parents:
        raise RuntimeError("manifest path escapes repository root")
    if not manifest_path.is_file():
        raise RuntimeError(f"lineage manifest missing: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") != "PASS":
        raise RuntimeError("lineage manifest status is not PASS")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        raise RuntimeError("lineage manifest artifacts must be a non-empty list")

    seen: set[str] = set()
    verified: list[dict[str, object]] = []
    for index, item in enumerate(artifacts):
        if not isinstance(item, dict):
            raise RuntimeError(f"artifact entry {index} is not an object")
        relative = str(item.get("path") or "").strip().replace("\\", "/")
        expected_hash = str(item.get("sha256") or "").strip().lower()
        expected_size = item.get("size_bytes")
        if not relative:
            raise RuntimeError(f"artifact entry {index} missing path")
        if relative in seen:
            raise RuntimeError(f"duplicate lineage artifact path: {relative}")
        seen.add(relative)
        if not SHA256_RE.fullmatch(expected_hash):
            raise RuntimeError(f"invalid SHA-256 for {relative}")
        if not isinstance(expected_size, int) or expected_size < 0:
            raise RuntimeError(f"invalid size_bytes for {relative}")

        artifact_path = (root / relative).resolve()
        if root != artifact_path and root not in artifact_path.parents:
            raise RuntimeError(f"artifact path escapes repository root: {relative}")
        if artifact_path == manifest_path:
            raise RuntimeError("lineage manifest must not bind itself")
        if not artifact_path.is_file():
            raise RuntimeError(f"lineage artifact missing: {relative}")

        actual_hash = sha256_file(artifact_path)
        actual_size = artifact_path.stat().st_size
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"lineage SHA-256 mismatch for {relative}: expected {expected_hash}, got {actual_hash}"
            )
        if actual_size != expected_size:
            raise RuntimeError(
                f"lineage size mismatch for {relative}: expected {expected_size}, got {actual_size}"
            )
        verified.append({"path": relative, "sha256": actual_hash, "size_bytes": actual_size})

    return {
        "schema_version": manifest.get("schema_version"),
        "generated_from_run_at": manifest.get("generated_from_run_at"),
        "status": "PASS",
        "verified_artifact_count": len(verified),
        "artifacts": verified,
    }


def write_lineage_manifest() -> int:
    manifest = build_manifest()
    (LEDGER / "lineage_latest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": manifest["status"], "artifacts": len(manifest["artifacts"])}))
    return 0


def write_lineage_verification(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    manifest = args.manifest if args.manifest.is_absolute() else root / args.manifest
    result = verify_manifest(root, manifest)
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        output = args.output if args.output.is_absolute() else root / args.output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


def stage_publication() -> None:
    EARNINGS_PUBLIC_PATH.parent.mkdir(parents=True, exist_ok=True)
    EARNINGS_PUBLIC_PATH.write_bytes(SNAPSHOT.read_bytes())


def main_earnings_publication(argv: list[str] | None = None) -> int | None:
    parser = argparse.ArgumentParser(description="Publish the earnings ledger and its supporting artifacts")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--stage-publication", action="store_true")
    mode.add_argument("--source-state", action="store_true")
    mode.add_argument("--cross-ledger-identity", action="store_true")
    mode.add_argument("--run-coherence", action="store_true")
    mode.add_argument("--lineage", action="store_true")
    mode.add_argument("--verify-lineage", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--manifest", type=Path, default=Path("data/earnings_ledger/lineage_latest.json"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.stage_publication:
        stage_publication()
        return 0
    if args.lineage:
        return write_lineage_manifest()
    if args.verify_lineage:
        return write_lineage_verification(args)
    if args.source_state:
        return write_source_state()
    if args.cross_ledger_identity:
        return write_cross_ledger_identity()
    if args.run_coherence:
        return write_run_coherence()
    with TemporaryDirectory(dir=LEDGER, prefix=".history-order-") as temp:
        order_output = Path(temp) / HISTORY_ORDER_NAME
        payload = build_publication(history_output=order_output)
        if order_output.is_file():
            result, = load_json(order_output)
            if result["source_sha256"] != hashlib.sha256((LEDGER / "events.ndjson").read_bytes()).hexdigest():
                raise RuntimeError("earnings events changed during history generation")
            order_output.write_text(json.dumps(result, separators=(",", ":")) + "\n", encoding="utf-8")
            order_output.replace(LEDGER / HISTORY_ORDER_NAME)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    SNAPSHOT.write_text(text, encoding="utf-8")
    stage_publication()
    print(
        f"published {payload['accepted_events_total']} fresh audited earnings events; "
        f"excluded {payload['expired_events_total']} expired events"
    )


# === Consolidated section: check_ledger_page_publication_boundary ===
EVENT_ID_RE = re.compile(r'data-event-id=["\']([^"\']+)["\']')
BODY_COUNT_RE = {
    "fresh": re.compile(r'data-fresh-event-count=["\'](\d+)["\']'),
    "expired": re.compile(r'data-expired-event-count=["\'](\d+)["\']'),
    "visible": re.compile(r'data-visible-metric-count=["\'](\d+)["\']'),
    "hidden": re.compile(r'data-hidden-by-freshness-count=["\'](\d+)["\']'),
}


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def audit_rendered_ledger(html: str, publication: dict, revenue: dict) -> list[str]:
    issues: list[str] = []

    if publication.get("schema_version") != "earnings-ledger-publication.v1":
        issues.append("INVALID_PUBLICATION_SCHEMA")
    if publication.get("audit_status") != "PASS":
        issues.append("PUBLICATION_NOT_PASS")

    contract = publication.get("contract") or {}
    required_contract = {
        "primary_sources_only": True,
        "freshness_gate_hours": 24,
        "publication_rechecks_freshness": True,
        "fail_closed": True,
        "unverified_values_published": False,
    }
    for key, expected in required_contract.items():
        if contract.get(key) != expected:
            issues.append(f"INVALID_CONTRACT_{key.upper()}")

    events = publication.get("events")
    if not isinstance(events, list):
        issues.append("PUBLICATION_EVENTS_NOT_LIST")
        events = []

    published_ids = {event.get("event_id") for event in events if event.get("event_id")}
    if len(published_ids) != len(events):
        issues.append("MISSING_OR_DUPLICATE_PUBLICATION_EVENT_ID")

    accepted = publication.get("accepted_events_total")
    expired = publication.get("expired_events_total")
    ledger_accepted = publication.get("ledger_accepted_events_total")
    if accepted != len(events):
        issues.append("PUBLICATION_ACCEPTED_COUNT_MISMATCH")
    if not all(isinstance(value, int) and value >= 0 for value in (accepted, expired, ledger_accepted)):
        issues.append("INVALID_FRESHNESS_COUNTS")
    elif ledger_accepted != accepted + expired:
        issues.append("FRESHNESS_ACCOUNTING_MISMATCH")

    rendered_ids = EVENT_ID_RE.findall(html)
    if len(rendered_ids) != len(set(rendered_ids)):
        issues.append("DUPLICATE_RENDERED_EVENT_ID")
    stale_rendered = sorted(set(rendered_ids) - published_ids)
    if stale_rendered:
        issues.append("STALE_EVENT_RENDERED:" + ",".join(stale_rendered))

    raw_metrics = revenue.get("metrics") or []
    raw_ids = [metric.get("event_id") for metric in raw_metrics if metric.get("event_id")]
    expected_visible = sum(1 for event_id in raw_ids if event_id in published_ids)
    expected_hidden = len(raw_metrics) - expected_visible

    expected_counts = {
        "fresh": accepted,
        "expired": expired,
        "visible": expected_visible,
        "hidden": expected_hidden,
    }
    for key, expected in expected_counts.items():
        match = BODY_COUNT_RE[key].search(html)
        if match is None:
            issues.append(f"MISSING_RENDERED_{key.upper()}_COUNT")
        elif int(match.group(1)) != expected:
            issues.append(f"RENDERED_{key.upper()}_COUNT_MISMATCH")

    return issues


def main_check_page_boundary(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--html", default="site/dist/ledger/index.html")
    parser.add_argument("--publication", default="data/earnings_ledger/publication_latest.json")
    parser.add_argument("--revenue", default="data/earnings_ledger/verified_revenue_latest.json")
    args = parser.parse_args(argv)

    html = Path(args.html).read_text(encoding="utf-8")
    publication = _read_json(Path(args.publication))
    revenue = _read_json(Path(args.revenue))
    issues = audit_rendered_ledger(html, publication, revenue)
    if issues:
        raise SystemExit("ledger page publication boundary audit failed: " + "; ".join(issues))
    print("ledger page publication boundary: PASS")
    return 0


# === Consolidated section: factor_lab ===
HORIZON_DAYS = {"1m": 30, "3m": 91, "6m": 182, "12m": 365}


def calculate_factor_statistics(
    factors: Sequence[dict[str, Any]], prices: Sequence[dict[str, Any]],
    horizons: dict[str, int], bins: int, min_cross_section: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    if not factors:
        return [], [], dict.fromkeys(("attached_row_count", "factor_count", "test_count",
                                     "rows_without_start_price", "rows_with_any_forward_return"), 0)
    # Keep factor intermediate state strictly inside TemporaryDirectory so no raw market prices persist.
    script = """
import pathlib
import sys
import duckdb
from dbt.cli.main import dbtRunner

target = pathlib.Path(sys.argv[1])
data = sys.stdin.read()
result = dbtRunner().invoke(["--quiet", "compile", "--profiles-dir", ".",
        "--target-path", str(target), "--log-path", str(target),
        "--select", "int_factor_forward_returns", "mart_factor_lab_statistics", "--vars", sys.argv[2]])
if not result.success:
    raise RuntimeError("dbt could not compile factor research models")

def query(model):
    path, = target.glob("compiled/*/models/*/" + model + ".sql")
    return path.read_text(encoding="utf-8").strip().removesuffix(";")

temp_dir = target / "duckdb_tmp"
temp_dir.mkdir(parents=True, exist_ok=True)
with duckdb.connect(str(target / "factor.duckdb"), config={"temp_directory": str(temp_dir), "memory_limit": "2GB", "threads": "2"}) as db:
    db.execute("SET preserve_insertion_order=false")
    db.execute("create temporary table factor_return_input as select ?::json as doc", [data])
    db.execute("create temporary table factor_statistics_input as select json_object("
        "'horizons', ?::json, 'rows', coalesce(to_json(list(record order by ordinal)), '[]'::json)) as doc from ("
        + query("int_factor_forward_returns") + ") x", [sys.argv[3]])
    result = db.execute("select to_json(list(struct_pack(kind := kind, record := record) "
        "order by kind, factor_name, item_order, ordinal)) from (" + query("mart_factor_lab_statistics") + ") x").fetchone()[0]
    (target / "statistics.json").write_text(result, encoding="utf-8")
"""
    with TemporaryDirectory(prefix="factor-statistics-") as temp:
        work = Path(temp)
        result = subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "python", "-c", script,
             str(work), json.dumps({"factor_returns_in_memory": True, "factor_statistics_in_memory": True,
                                    "factor_statistics_bins": bins, "factor_statistics_min_cross_section": min_cross_section}),
             json.dumps(list(horizons))],
            cwd=ROOT / "dbt", text=True, capture_output=True,
            input=json.dumps({"factors": factors, "prices": prices, "horizons": horizons}, ensure_ascii=False),
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "compile.duckdb")},
        )
        if result.returncode:
            raise RuntimeError(f"Factor research calculation failed:\n{result.stdout}{result.stderr}")
        rows = json.loads((work / "statistics.json").read_text(encoding="utf-8"))
    audit, = (row["record"] for row in rows if row["kind"] == "audit")
    return ([row["record"] for row in rows if row["kind"] == "test"],
            [row["record"] for row in rows if row["kind"] == "normalized"], audit)


def build_factor_lab(
    factor_rows: Sequence[dict[str, Any]],
    price_rows: Sequence[dict[str, Any]],
    horizons: dict[str, int] | None = None,
    bins: int = 5,
    min_cross_section: int = 3,
) -> dict[str, Any]:
    horizons = horizons or HORIZON_DAYS
    tests, normalized, audit = calculate_factor_statistics(factor_rows, price_rows, horizons, bins, min_cross_section)
    payload = {
        "schema_version": "factor-lab.v1",
        "methodology": {
            "return_formula": "end_close / start_close - 1",
            "start_price_rule": "first close on or after factor as_of, bounded by max price lag",
            "rank_ic": "Spearman cross-sectional correlation with average ranks for ties",
            "ic": "Pearson cross-sectional correlation",
            "quantiles": bins,
            "min_cross_section": min_cross_section,
            "horizons_calendar_days": horizons,
            "anti_leakage": "factor value must be observable on or before as_of; future returns start no earlier than as_of",
        },
        "factor_observations": normalized,
        "factor_tests": tests,
        "audit": {"factor_row_count": len(factor_rows), **audit},
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload["content_hash"] = hashlib.sha256(canonical.encode()).hexdigest()
    return payload


def _load_rows(path: Path) -> list[dict[str, Any]]:
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
        return payload["rows"]
    raise ValueError(f"unsupported row container: {path}")


def build_factor_inputs(
    financial: dict[str, Any], max_age_days: int = 550,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if max_age_days < 1:
        raise ValueError("max_age_days must be positive")
    entities, observations = financial.get("entities", []), financial.get("observations") or []
    if not entities and not observations:
        return [], {}
    with TemporaryDirectory(prefix="factor-inputs-") as temp:
        work = Path(temp)
        source, output = work / "financial.json", work / "factor-panel.json"
        source.write_text(json.dumps({"observations": observations, "entities": entities}, ensure_ascii=False), encoding="utf-8")
        run_dbt(work, "run", "--select", "mart_factor_inputs_point_in_time",
            "--vars", json.dumps({"factor_inputs_source": str(source), "factor_inputs_export": str(output),
                                   "factor_inputs_max_age": max_age_days, "factor_inputs_export_symbols": True}))
        bundle, = json.loads(output.read_text(encoding="utf-8"))
    return bundle["rows"], {row["entity_id"]: row["symbol"] for row in bundle["symbols"]}


def _close_series(raw: Any, symbol: str, symbol_count: int) -> Any:
    if symbol_count > 1:
        try:
            frame = raw[symbol]
        except KeyError:
            return None
    else:
        frame = raw
        if getattr(frame.columns, "nlevels", 1) > 1:
            first_level = set(map(str, frame.columns.get_level_values(0)))
            if symbol in first_level:
                frame = frame[symbol]
    if "Close" not in frame:
        return None
    series = frame["Close"]
    if getattr(series, "ndim", 1) > 1:
        series = series.iloc[:, 0]
    return series.dropna()


def download_prices(
    symbols: dict[str, str],
    start: str,
    end: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    import pandas as pd
    import yfinance as yf

    reverse = {symbol: entity for entity, symbol in symbols.items()}
    requested = sorted(reverse)
    if not requested:
        return [], {
            "source": "Yahoo Finance via yfinance",
            "symbols": {},
            "raw_sha256": None,
            "raw_persisted": False,
        }

    raw = yf.download(
        requested,
        start=start,
        end=end,
        interval="1d",
        auto_adjust=False,
        actions=False,
        repair=True,
        group_by="ticker",
        threads=True,
        progress=False,
    )
    if raw is None or raw.empty:
        raise RuntimeError("Yahoo price download returned no rows")

    rows: list[dict[str, Any]] = []
    digest = hashlib.sha256()
    for symbol in requested:
        series = _close_series(raw, symbol, len(requested))
        if series is None:
            continue
        for index, value in series.items():
            day = pd.Timestamp(index).date().isoformat()
            close = float(value)
            entity = reverse[symbol]
            rows.append({"entity_id": entity, "date": day, "close": close})
            digest.update(f"{entity}|{day}|{close:.12g}\n".encode())

    rows.sort(key=lambda row: (row["entity_id"], row["date"]))
    if not rows:
        raise RuntimeError("Yahoo price download contained no usable closes")
    return rows, {
        "source": "Yahoo Finance via yfinance",
        "symbols": symbols,
        "raw_sha256": digest.hexdigest(),
        "raw_persisted": False,
    }


def main_factor_lab(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build point-in-time factor research from saved or live inputs.")
    parser.add_argument("--financial-db", type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--factors", type=Path)
    parser.add_argument("--prices", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-age-days", type=int, default=550)
    parser.add_argument("--bins", type=int, default=5)
    parser.add_argument("--min-cross-section", type=int, default=3)
    args = parser.parse_args(argv)
    if args.financial_db:
        if args.factors or args.prices:
            parser.error("--financial-db cannot be combined with --factors or --prices")
        financial = json.loads(args.financial_db.read_text(encoding="utf-8"))
        rows, symbols = build_factor_inputs(financial, max_age_days=args.max_age_days)
        if args.live:
            if not rows:
                raise RuntimeError("factor panel is empty")
            start = min(row["as_of"] for row in rows)
            end = (date.today() + timedelta(days=1)).isoformat()
            prices, evidence = download_prices(symbols, start, end)
            payload = build_factor_lab(rows, prices, bins=args.bins, min_cross_section=args.min_cross_section)
            payload["market_data"] = evidence
            payload["input_contract"] = {
                "financial_schema_version": financial.get("schema_version"),
                "factor_panel_rows": len(rows),
                "raw_market_prices_persisted": False,
            }
        else:
            payload = {"schema_version": "factor-input.v1", "rows": rows, "entity_yahoo_symbols": symbols}
    else:
        if args.live or not args.factors or not args.prices:
            parser.error("provide --financial-db for a panel or live run, or supply both --factors and --prices")
        payload = build_factor_lab(
            _load_rows(args.factors), _load_rows(args.prices),
            bins=args.bins, min_cross_section=args.min_cross_section,
        )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


# === Consolidated section: build_data_lake_bundle ===
DEFAULT_CONFIG = ROOT / "config" / "project.json"
DEFAULT_OUTPUT = ROOT / ".data_lake_bundle"
EDINETDB_PLAN_REL = Path("config/project.json")
ALLOWED_REMOTE_REPOSITORY = re.compile(r"^KAFKA2306/[A-Za-z0-9_.-]+$")
EDINETDB_PROJECTION_KEYS = {
    "schema_version",
    "consumer",
    "projection_id",
    "provider",
    "attribution",
    "provider_terms",
    "source_endpoint",
    "request_fingerprint",
    "fetched_at",
    "response_sha256",
    "record_count",
    "records",
}






def ensure_inside(path: Path, root: Path, *, label: str) -> Path:
    resolved = path.resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"{label} escapes its repository root: {path}") from exc
    return resolved


def ensure_inside_repo(path: Path) -> Path:
    return ensure_inside(path, ROOT, label="path")


def normalized_destination(value: str) -> PurePosixPath:
    destination = PurePosixPath(value.strip("/"))
    if (
        destination.is_absolute()
        or not destination.parts
        or any(part in {"", ".", ".."} for part in destination.parts)
    ):
        raise ValueError(f"invalid destination: {value!r}")
    if destination.parts[0] == "manifests":
        raise ValueError("publish roots cannot write into the reserved manifests prefix")
    return destination


def pattern_matches(relative_path: str, pattern: str) -> bool:
    if "/" not in pattern and "/" in relative_path:
        return False
    return fnmatch.fnmatchcase(relative_path, pattern)


def _projection_contract(
    payload: dict[str, Any], quota_plan: dict[str, Any]
) -> tuple[set[str], str]:
    consumer = payload.get("consumer")
    projection_id = payload.get("projection_id")
    if not isinstance(consumer, str) or not consumer:
        raise ValueError("EDINETDB projection consumer is required")
    if not isinstance(projection_id, str) or not projection_id:
        raise ValueError("EDINETDB projection_id is required")

    if projection_id.startswith("company-master-"):
        master = quota_plan.get("company_master", {})
        consumers = {
            repo
            for repos in master.get("code_consumers", {}).values()
            for repo in repos
        }
        if consumer not in consumers:
            raise ValueError(
                f"unregistered EDINETDB company-master consumer: {consumer}"
            )
        fields = set(master.get("projection_fields", []))
        if not fields:
            raise ValueError("EDINETDB company-master projection fields are empty")
        return fields, "/v1/companies"

    matches = [
        item
        for item in quota_plan.get("requests", [])
        if item.get("id") == projection_id and item.get("consumer") == consumer
    ]
    if len(matches) != 1:
        raise ValueError(
            f"EDINETDB projection is not in quota-plan allow list: {consumer}/{projection_id}"
        )
    request = matches[0]
    fields = set(request.get("projection_fields", []))
    if not fields:
        raise ValueError(
            f"EDINETDB projection allow list is empty: {consumer}/{projection_id}"
        )
    return fields, str(request.get("path", ""))


def validate_edinetdb_projection(
    path: Path, quota_plan: dict[str, Any] | None = None
) -> None:
    payload = load_json(path)
    if not isinstance(payload, dict):
        raise ValueError(f"EDINETDB projection must be a JSON object: {path}")
    if payload.get("schema_version") != "edinetdb.consumer-projection.v1":
        raise ValueError(f"unexpected EDINETDB projection schema: {path}")
    if payload.get("provider") != "EDINET DB":
        raise ValueError(f"unexpected EDINETDB projection provider: {path}")
    unknown = set(payload) - EDINETDB_PROJECTION_KEYS
    if unknown:
        raise ValueError(
            f"unexpected EDINETDB projection top-level fields {sorted(unknown)}: {path}"
        )
    if not isinstance(payload.get("records"), list):
        raise ValueError(f"EDINETDB projection records must be a list: {path}")
    if payload.get("record_count") != len(payload["records"]):
        raise ValueError(f"EDINETDB projection record_count mismatch: {path}")
    fingerprint = str(payload.get("request_fingerprint", ""))
    response_sha = str(payload.get("response_sha256", ""))
    if len(fingerprint) != 64 or any(
        ch not in "0123456789abcdef" for ch in fingerprint
    ):
        raise ValueError(f"invalid request fingerprint: {path}")
    if len(response_sha) != 64 or any(
        ch not in "0123456789abcdef" for ch in response_sha
    ):
        raise ValueError(f"invalid response SHA-256: {path}")

    plan = quota_plan or project_section(ROOT / EDINETDB_PLAN_REL, "edinetdb_quota_plan")
    allowed_fields, expected_endpoint = _projection_contract(payload, plan)
    if payload.get("source_endpoint") != expected_endpoint:
        raise ValueError(
            f"EDINETDB projection endpoint is not allow-listed for "
            f"{payload.get('consumer')}/{payload.get('projection_id')}: {path}"
        )

    for index, record in enumerate(payload["records"]):
        if not isinstance(record, dict):
            raise ValueError(
                f"EDINETDB projection record {index} must be an object: {path}"
            )
        unexpected_record_fields = set(record) - allowed_fields
        if unexpected_record_fields:
            raise ValueError(
                "unexpected EDINETDB record fields "
                f"{sorted(unexpected_record_fields)} for "
                f"{payload.get('consumer')}/{payload.get('projection_id')}: {path}"
            )


def validate_publish_root(entry: dict[str, Any]) -> None:
    source = entry.get("source")
    destination = entry.get("destination")
    if not isinstance(source, str) or not source:
        raise ValueError("publish root source is required")
    if not isinstance(destination, str) or not destination:
        raise ValueError("publish root destination is required")
    normalized_destination(destination)

    source_path = PurePosixPath(source)
    if source_path.is_absolute() or any(part == ".." for part in source_path.parts):
        raise ValueError(
            f"publish root source must stay inside its repository: {source!r}"
        )

    repository = entry.get("repository")
    if repository is not None:
        if (
            not isinstance(repository, str)
            or not ALLOWED_REMOTE_REPOSITORY.fullmatch(repository)
        ):
            raise ValueError(f"remote repository is not allow-listed: {repository!r}")
        if entry.get("ref") != "main":
            raise ValueError("remote repositories must use ref=main")
    elif "ref" in entry:
        raise ValueError("local publish roots must not declare ref")

    extensions = entry.get("extensions", [])
    if not isinstance(extensions, list) or not all(
        isinstance(extension, str) and extension.startswith(".")
        for extension in extensions
    ):
        raise ValueError(f"invalid extensions for publish root {source!r}")

    for field in ("include", "exclude"):
        patterns = entry.get(field, [])
        if not isinstance(patterns, list) or not all(
            isinstance(pattern, str) and pattern for pattern in patterns
        ):
            raise ValueError(f"invalid {field} patterns for publish root {source!r}")
        if any(".." in PurePosixPath(pattern).parts for pattern in patterns):
            raise ValueError(f"{field} pattern escapes publish root: {source!r}")


def validate_config(config: dict[str, Any]) -> None:
    if config.get("schema_version") != "data-lake-publish.v1":
        raise ValueError("unsupported data lake publish schema")
    bucket = config.get("bucket")
    if not isinstance(bucket, str) or bucket.count("/") != 1:
        raise ValueError("bucket must be namespace/name")
    prefix = config.get("destination_prefix")
    if not isinstance(prefix, str) or not prefix.strip("/"):
        raise ValueError("destination_prefix is required")
    policy = config.get("policy", {})
    required_policy = {
        "allow_list_only": True,
        "raw_provider_responses": False,
        "manifest_required": True,
        "sha256_readback_required": True,
        "consumer_repository_authentication": False,
    }
    for key, expected in required_policy.items():
        if policy.get(key) is not expected:
            raise ValueError(f"data lake policy {key} must be {expected}")
    roots = config.get("publish_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("publish_roots must be a non-empty list")

    destinations: list[PurePosixPath] = []
    for entry in roots:
        if not isinstance(entry, dict):
            raise ValueError("each publish root must be an object")
        validate_publish_root(entry)
        destination = normalized_destination(entry["destination"])
        for existing in destinations:
            if (
                destination == existing
                or destination.parts == existing.parts[: len(destination.parts)]
                or existing.parts == destination.parts[: len(existing.parts)]
            ):
                raise ValueError(
                    f"publish root destinations overlap: {existing} and {destination}"
                )
        destinations.append(destination)


def run_git(
    command: list[str], *, cwd: Path | None = None, capture: bool = False
) -> str:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    completed = subprocess.run(
        ["git", "-c", "credential.helper=", *command],
        cwd=cwd,
        env=env,
        check=True,
        text=True,
        capture_output=capture,
    )
    return completed.stdout.strip() if capture else ""


def checkout_public_repository(
    repository: str, ref: str, checkout_root: Path
) -> tuple[Path, str]:
    if not ALLOWED_REMOTE_REPOSITORY.fullmatch(repository):
        raise ValueError(f"remote repository is not allow-listed: {repository!r}")
    if ref != "main":
        raise ValueError("remote repositories must use ref=main")

    checkout_root.mkdir(parents=True, exist_ok=True)
    checkout = checkout_root / repository.replace("/", "__")
    if checkout.exists():
        shutil.rmtree(checkout)
    run_git(
        [
            "clone",
            "--quiet",
            "--depth",
            "1",
            "--single-branch",
            "--branch",
            ref,
            f"https://github.com/{repository}.git",
            str(checkout),
        ]
    )
    revision = run_git(["rev-parse", "HEAD"], cwd=checkout, capture=True)
    if len(revision) != 40 or any(
        ch not in "0123456789abcdef" for ch in revision
    ):
        raise ValueError(f"invalid source revision from {repository}: {revision!r}")
    return checkout, revision


def selected_files(source: Path, entry: dict[str, Any]) -> list[Path]:
    extensions = set(entry.get("extensions", []))
    includes = entry.get("include", [])
    excludes = entry.get("exclude", [])
    files: list[Path] = []

    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        if path.is_symlink():
            raise ValueError(f"symlink is not allowed in publish roots: {path}")
        relative = path.relative_to(source).as_posix()
        if extensions and path.suffix not in extensions:
            continue
        if includes and not any(
            pattern_matches(relative, pattern) for pattern in includes
        ):
            continue
        if excludes and any(
            pattern_matches(relative, pattern) for pattern in excludes
        ):
            continue
        files.append(path)
    return files


def collect_files(
    config: dict[str, Any],
    output: Path,
    *,
    source_repo: str,
    source_revision: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    files: list[dict[str, Any]] = []
    roots_manifest: list[dict[str, Any]] = []
    prefix = config["destination_prefix"].strip("/")
    payload_root = output / "payload"
    checkout_root = output / "_sources"
    checkout_cache: dict[tuple[str, str], tuple[Path, str]] = {}
    edinetdb_plan: dict[str, Any] | None = None

    try:
        for entry in config["publish_roots"]:
            repository = entry.get("repository")
            if repository:
                key = (repository, entry["ref"])
                if key not in checkout_cache:
                    checkout_cache[key] = checkout_public_repository(
                        repository, entry["ref"], checkout_root
                    )
                repository_root, revision = checkout_cache[key]
                origin_repository = repository
            else:
                repository_root = ROOT
                revision = source_revision
                origin_repository = source_repo

            source_rel = Path(entry["source"])
            source = ensure_inside(
                repository_root / source_rel,
                repository_root,
                label="publish root",
            )
            destination = normalized_destination(entry["destination"])
            required = bool(entry.get("required", True))
            destination_root = payload_root / prefix / Path(*destination.parts)
            destination_root.mkdir(parents=True, exist_ok=True)

            if not source.exists():
                if required:
                    raise FileNotFoundError(
                        f"required publish root does not exist: "
                        f"{origin_repository}:{source_rel}"
                    )
                roots_manifest.append(
                    {
                        "source_repository": origin_repository,
                        "source_revision": revision,
                        "source_path": source_rel.as_posix(),
                        "destination": (
                            PurePosixPath(prefix) / destination
                        ).as_posix(),
                        "file_count": 0,
                        "total_bytes": 0,
                    }
                )
                continue
            if not source.is_dir():
                raise ValueError(
                    f"publish root is not a directory: "
                    f"{origin_repository}:{source_rel}"
                )

            if repository is None and source_rel.as_posix() == "data/edinetdb_projections":
                edinetdb_plan = project_section(ROOT / EDINETDB_PLAN_REL, "edinetdb_quota_plan")

            root_files: list[dict[str, Any]] = []
            selected = [(path, path.relative_to(source)) for path in selected_files(source, entry)]
            if repository is None and source_rel.as_posix() == "data/earnings_ledger" and ".md" in entry.get("extensions", []):
                # Keep the established published paths while the Markdown sources live in docs/.
                docs = repository_root / "docs"
                readme = docs / "canonical-earnings-flow.md"
                aliases = [(readme, Path("README.md"))]
                includes, excludes = entry.get("include", []), entry.get("exclude", [])
                selected.extend(
                    (path, relative)
                    for path, relative in aliases
                    if path.is_file()
                    and (not includes or any(pattern_matches(relative.as_posix(), pattern) for pattern in includes))
                    and not any(pattern_matches(relative.as_posix(), pattern) for pattern in excludes)
                )
            seen_destinations: set[Path] = set()
            for path, relative in selected:
                if path.is_symlink() or relative in seen_destinations:
                    raise ValueError(f"invalid or duplicate publish source: {path}")
                seen_destinations.add(relative)
                ensure_inside(path, repository_root, label="publish file")
                if repository is None and source_rel.as_posix() == "data/edinetdb_projections":
                    assert edinetdb_plan is not None
                    validate_edinetdb_projection(path, edinetdb_plan)

                remote_path = (
                    PurePosixPath(prefix)
                    / destination
                    / PurePosixPath(relative.as_posix())
                )
                local_copy = payload_root / Path(*remote_path.parts)
                local_copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, local_copy)
                item = {
                    "source_repository": origin_repository,
                    "source_revision": revision,
                    "source_path": path.relative_to(repository_root.resolve()).as_posix(),
                    "bundle_path": local_copy.relative_to(output).as_posix(),
                    "remote_path": remote_path.as_posix(),
                    "size_bytes": local_copy.stat().st_size,
                    "sha256": sha256_file(local_copy),
                }
                files.append(item)
                root_files.append(item)

            if required and not root_files:
                raise ValueError(
                    f"required publish root selected zero files: "
                    f"{origin_repository}:{source_rel}"
                )
            roots_manifest.append(
                {
                    "source_repository": origin_repository,
                    "source_revision": revision,
                    "source_path": source_rel.as_posix(),
                    "destination": (PurePosixPath(prefix) / destination).as_posix(),
                    "file_count": len(root_files),
                    "total_bytes": sum(
                        item["size_bytes"] for item in root_files
                    ),
                }
            )
    finally:
        shutil.rmtree(checkout_root, ignore_errors=True)

    return files, roots_manifest


def build_bundle(
    config_path: Path,
    output: Path,
    *,
    source_repo: str,
    source_revision: str,
    generated_at: str | None = None,
) -> dict[str, Any]:
    config = load_json(config_path)
    if config.get("schema_version") == "semiconductor-project-config.v1":
        config = config["data_lake_publish"]
    validate_config(config)
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)

    files, roots_manifest = collect_files(
        config,
        output,
        source_repo=source_repo,
        source_revision=source_revision,
    )
    timestamp = generated_at or datetime.now(timezone.utc).replace(
        microsecond=0
    ).isoformat().replace("+00:00", "Z")
    manifest = {
        "schema_version": "data-lake-manifest.v2",
        "generated_at": timestamp,
        "source_repository": source_repo,
        "source_revision": source_revision,
        "bucket": config["bucket"],
        "destination_prefix": config["destination_prefix"].strip("/"),
        "file_count": len(files),
        "total_bytes": sum(item["size_bytes"] for item in files),
        "policy": config["policy"],
        "roots": roots_manifest,
        "files": files,
    }
    manifest_path = output / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m src.io.api data-lake-bundle",
        description="Build an allow-listed central data lake bundle."
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument(
        "--source-repo", default="KAFKA2306/semiconductor-earnings-model"
    )
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--generated-at")
    return parser.parse_args(argv)


def main_data_lake_bundle(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    manifest = build_bundle(
        Path(args.config),
        Path(args.output),
        source_repo=args.source_repo,
        source_revision=args.source_revision,
        generated_at=args.generated_at,
    )
    print(
        json.dumps(
            {
                "file_count": manifest["file_count"],
                "total_bytes": manifest["total_bytes"],
            }
        )
    )
    return 0


# === Consolidated section: ontology_runtime ===
ONTOLOGY_SCHEMA_VERSION = "kafka-ontology.v0.2"
ALLOWED_PROPERTY_TYPES = {
    "boolean",
    "date",
    "datetime",
    "integer",
    "number",
    "string",
    "vector",
}


class OntologyContractError(RuntimeError):
    """Raised when the ontology definition or a projection violates the contract."""


class OntologyRuntime:
    """Deterministic read-only ontology compiler and projection runtime."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else ROOT
        self.root = self.root.resolve()
        self.definition_path = self.root / "data" / "ontology" / "semiconductor.ontology.json"

    def _read_json(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            raise OntologyContractError(f"required JSON artifact missing: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise OntologyContractError(f"expected JSON object: {path}")
        return payload

    @staticmethod
    def _sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _unique_by_api_name(
        rows: list[dict[str, Any]],
        label: str,
    ) -> dict[str, dict[str, Any]]:
        index: dict[str, dict[str, Any]] = {}
        for row in rows:
            api_name = str(row.get("api_name") or "").strip()
            if not api_name:
                raise OntologyContractError(f"{label} missing api_name")
            if api_name in index:
                raise OntologyContractError(f"duplicate {label} api_name: {api_name}")
            index[api_name] = row
        return index

    def definition(self) -> dict[str, Any]:
        payload = self._read_json(self.definition_path)
        self.validate_definition(payload)
        return payload

    @staticmethod
    def _validate_property(prop: dict[str, Any], owner: str) -> None:
        if prop.get("type") not in ALLOWED_PROPERTY_TYPES:
            raise OntologyContractError(
                f"{owner} property {prop.get('api_name')!r} has unsupported type "
                f"{prop.get('type')!r}"
            )
        if not isinstance(prop.get("nullable"), bool):
            raise OntologyContractError(
                f"{owner} property {prop.get('api_name')!r} must declare nullable"
            )

    def validate_definition(self, payload: dict[str, Any]) -> None:
        if payload.get("schema_version") != ONTOLOGY_SCHEMA_VERSION:
            raise OntologyContractError(
                f"unsupported ontology schema: {payload.get('schema_version')!r}"
            )

        interfaces = self._unique_by_api_name(
            payload.get("interfaces", []),
            "interface",
        )
        objects = self._unique_by_api_name(
            payload.get("object_types", []),
            "object type",
        )
        links = self._unique_by_api_name(
            payload.get("link_types", []),
            "link type",
        )
        actions = self._unique_by_api_name(
            payload.get("action_types", []),
            "action type",
        )

        interface_properties: dict[str, dict[str, dict[str, Any]]] = {}
        for api_name, interface in interfaces.items():
            props = self._unique_by_api_name(
                interface.get("properties", []),
                f"interface {api_name} property",
            )
            for prop in props.values():
                self._validate_property(prop, f"interface {api_name}")
            interface_properties[api_name] = props

        object_properties: dict[str, dict[str, dict[str, Any]]] = {}
        for api_name, object_type in objects.items():
            props = self._unique_by_api_name(
                object_type.get("properties", []),
                f"object {api_name} property",
            )
            for prop in props.values():
                self._validate_property(prop, f"object {api_name}")

            primary_key = str(object_type.get("primary_key") or "")
            if primary_key not in props:
                raise OntologyContractError(
                    f"object {api_name} primary_key {primary_key!r} "
                    "is not a declared property"
                )

            for interface_name in object_type.get("implements", []):
                if interface_name not in interfaces:
                    raise OntologyContractError(
                        f"object {api_name} implements unknown interface "
                        f"{interface_name}"
                    )
                for prop_name, contract in interface_properties[interface_name].items():
                    current = props.get(prop_name)
                    if current is None:
                        raise OntologyContractError(
                            f"object {api_name} misses interface property "
                            f"{interface_name}.{prop_name}"
                        )
                    if current.get("type") != contract.get("type"):
                        raise OntologyContractError(
                            f"object {api_name} property {prop_name} type "
                            f"disagrees with {interface_name}"
                        )
            object_properties[api_name] = props

        for api_name, link in links.items():
            source = link.get("source_object_type")
            target = link.get("target_object_type")
            if source not in objects or target not in objects:
                raise OntologyContractError(
                    f"link {api_name} references unknown endpoint: "
                    f"{source!r} -> {target!r}"
                )
            if link.get("source_cardinality") not in {"one", "many"}:
                raise OntologyContractError(
                    f"link {api_name} has invalid source_cardinality"
                )
            if link.get("target_cardinality") not in {"one", "many"}:
                raise OntologyContractError(
                    f"link {api_name} has invalid target_cardinality"
                )

        for api_name, action in actions.items():
            target = action.get("target_object_type")
            if target not in objects:
                raise OntologyContractError(
                    f"action {api_name} references unknown target object type "
                    f"{target!r}"
                )
            parameters = self._unique_by_api_name(
                action.get("parameters", []),
                f"action {api_name} parameter",
            )
            for parameter in parameters.values():
                if parameter.get("type") not in ALLOWED_PROPERTY_TYPES:
                    raise OntologyContractError(
                        f"action {api_name} parameter "
                        f"{parameter['api_name']} has unsupported type"
                    )
            for mutation in action.get("mutations", []):
                prop = mutation.get("property")
                if prop not in object_properties[target]:
                    raise OntologyContractError(
                        f"action {api_name} mutates unknown property "
                        f"{target}.{prop}"
                    )
                parameter = mutation.get("parameter")
                if parameter and parameter not in parameters:
                    raise OntologyContractError(
                        f"action {api_name} references unknown parameter "
                        f"{parameter}"
                    )
            if action.get("executable"):
                execution = payload.get("action_execution") or {}
                if execution.get("mode") != "overlay_only":
                    raise OntologyContractError(
                        f"executable action {api_name} requires overlay_only mode"
                    )
                if execution.get("direct_canonical_writes") is not False:
                    raise OntologyContractError(
                        f"executable action {api_name} cannot write canonical data"
                    )
                if not action.get("required_role"):
                    raise OntologyContractError(
                        f"executable action {api_name} must declare required_role"
                    )

    def describe(self) -> dict[str, Any]:
        payload = self.definition()
        return {
            "schema_version": payload["schema_version"],
            "ontology_id": payload["ontology_id"],
            "display_name": payload["display_name"],
            "read_only": payload["read_only"],
            "action_execution": payload.get("action_execution"),
            "counts": {
                "object_types": len(payload["object_types"]),
                "link_types": len(payload["link_types"]),
                "action_types": len(payload["action_types"]),
                "interfaces": len(payload["interfaces"]),
            },
            "object_types": payload["object_types"],
            "link_types": payload["link_types"],
            "action_types": payload["action_types"],
            "interfaces": payload["interfaces"],
        }

    def _apply_action_overlays(
        self,
        definition: dict[str, Any],
        objects: list[dict[str, Any]],
    ) -> int:
        execution = definition.get("action_execution") or {}
        state_relative = execution.get("state_path")
        if not state_relative:
            return 0
        state_path = self.root / str(state_relative)
        if not state_path.is_file():
            return 0
        state = self._read_json(state_path)
        if state.get("schema_version") != "ontology-action-state.v1":
            raise OntologyContractError("unsupported ontology action state schema")
        overrides = state.get("overrides")
        if not isinstance(overrides, dict):
            raise OntologyContractError("ontology action overrides must be an object")

        object_index = {
            (row["object_type"], row["primary_key"]): row
            for row in objects
        }
        object_contracts = {
            row["api_name"]: {
                prop["api_name"]
                for prop in row["properties"]
            }
            for row in definition["object_types"]
        }
        for key, override in overrides.items():
            if "|" not in key:
                raise OntologyContractError(
                    f"invalid ontology action target key: {key}"
                )
            object_type, primary_key = key.split("|", 1)
            identity = (object_type, primary_key)
            row = object_index.get(identity)
            if row is None:
                raise OntologyContractError(
                    f"ontology action override target missing: {identity}"
                )
            properties = override.get("properties")
            if not isinstance(properties, dict):
                raise OntologyContractError(
                    f"ontology action override properties invalid: {identity}"
                )
            allowed = object_contracts[object_type]
            unknown = set(properties) - allowed
            if unknown:
                raise OntologyContractError(
                    f"ontology action override has unknown properties "
                    f"{identity}: {sorted(unknown)}"
                )
            row["properties"].update(properties)
        return int(state.get("global_version") or 0)

    def _base_graph(
        self, definition: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
        kinds = {"Issuer": "issuer", "NormalizedConcept": "concept", "Observation": "observation"}
        sources: list[tuple[str, str]] = []
        hashes: dict[str, str] = {}
        for entry in definition["projections"]:
            if entry["object_type"] not in kinds:
                continue
            relative = entry["source"]
            source = (self.root / relative).resolve()
            if not source.is_relative_to(self.root / "data") or not source.is_file():
                raise OntologyContractError(f"invalid or missing ontology source: {relative}")
            hashes[relative] = self._sha256(source)
            sources.append((kinds[entry["object_type"]], relative))

        model = ROOT / "dbt/models/intermediate/int_ontology_graph.sql"
        model_hash = self._sha256(model)
        definition_hash = self._sha256(self.definition_path)
        fingerprint = hashlib.sha256(f"{model_hash}:{definition_hash}".encode()).hexdigest()
        path = self.root / "dbt/target/ontology-projection.json"
        cached = self._read_json(path) if path.is_file() else {}
        if cached.get("input_hashes") != hashes or cached.get("projection_sha256") != fingerprint:
            with TemporaryDirectory(prefix="semicon-ontology-") as directory:
                work = Path(directory)
                output = work / "graph.json"
                with (work / "compile.log").open("w+", encoding="utf-8") as log:
                    try:
                        run_dbt(work, "run", "--select", "int_ontology_graph", "--vars", json.dumps({
                            "repo_root": str(self.root),
                            "ontology_projection_inputs": sources,
                            "ontology_projection_output": str(output),
                        }), stdout=log)
                    except subprocess.CalledProcessError as error:
                        log.seek(0)
                        raise OntologyContractError(log.read().strip()) from error
                produced, = json.loads(output.read_text(encoding="utf-8"))
                cached = produced["payload"]
                cached["projection_sha256"] = fingerprint
                if (cached.get("input_hashes") != hashes or self._sha256(model) != model_hash
                        or self._sha256(self.definition_path) != definition_hash):
                    raise OntologyContractError("ontology sources changed during projection")
                temporary = None
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as handle:
                        temporary = Path(handle.name)
                        json.dump(cached, handle, ensure_ascii=False)
                    temporary.replace(path)
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EPERM, errno.EROFS}:
                        raise
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)

        if cached.get("schema_version") != "kafka-ontology-base-graph.v1":
            raise OntologyContractError("unsupported ontology projection schema")
        objects, links = cached.get("objects"), cached.get("links")
        if not isinstance(objects, list) or not isinstance(links, list):
            raise OntologyContractError("invalid ontology projection objects or links")
        return objects, links, hashes

    def build_snapshot(self) -> dict[str, Any]:
        definition = self.definition()
        objects, links, input_hashes = self._base_graph(definition)
        action_state_version = self._apply_action_overlays(
            definition,
            objects,
        )

        self._validate_instances(definition, objects, links)
        objects.sort(
            key=lambda row: (row["object_type"], row["primary_key"])
        )
        links.sort(
            key=lambda row: (
                row["link_type"],
                row["source"]["object_type"],
                row["source"]["primary_key"],
                row["target"]["object_type"],
                row["target"]["primary_key"],
            )
        )

        object_type_counts: dict[str, int] = {}
        for row in objects:
            object_type_counts[row["object_type"]] = (
                object_type_counts.get(row["object_type"], 0) + 1
            )
        link_type_counts: dict[str, int] = {}
        for row in links:
            link_type_counts[row["link_type"]] = (
                link_type_counts.get(row["link_type"], 0) + 1
            )

        state_relative = (
            definition.get("action_execution") or {}
        ).get("state_path")
        if state_relative:
            state_path = self.root / str(state_relative)
            if state_path.is_file():
                input_hashes[str(state_relative)] = self._sha256(state_path)

        return {
            "schema_version": "kafka-ontology-snapshot.v0.3",
            "ontology_id": definition["ontology_id"],
            "definition_hash": self._sha256(self.definition_path),
            "input_hashes": input_hashes,
            "action_state_version": action_state_version,
            "object_type_counts": object_type_counts,
            "link_type_counts": link_type_counts,
            "objects": objects,
            "links": links,
        }

    def search_objects(
        self,
        *,
        object_type: str = "",
        query: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        if limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200")
        needle = query.strip().casefold()
        snapshot = self.build_snapshot()
        rows: list[dict[str, Any]] = []
        for row in snapshot["objects"]:
            if object_type and row["object_type"] != object_type:
                continue
            haystack = json.dumps(
                row,
                ensure_ascii=False,
                sort_keys=True,
            ).casefold()
            if needle and needle not in haystack:
                continue
            rows.append(row)
            if len(rows) >= limit:
                break
        return {
            "schema_version": snapshot["schema_version"],
            "ontology_id": snapshot["ontology_id"],
            "object_type": object_type or None,
            "query": query,
            "count": len(rows),
            "records": rows,
        }

    def get_object(
        self,
        *,
        object_type: str,
        primary_key: str,
    ) -> dict[str, Any]:
        snapshot = self.build_snapshot()
        for row in snapshot["objects"]:
            if (
                row["object_type"] == object_type
                and row["primary_key"] == primary_key
            ):
                return {
                    "schema_version": snapshot["schema_version"],
                    "ontology_id": snapshot["ontology_id"],
                    "record": row,
                    "null_reason": None,
                }
        return {
            "schema_version": snapshot["schema_version"],
            "ontology_id": snapshot["ontology_id"],
            "record": None,
            "null_reason": "NOT_FOUND",
        }

    def get_neighbors(
        self,
        *,
        object_type: str,
        primary_key: str,
        link_type: str = "",
    ) -> dict[str, Any]:
        snapshot = self.build_snapshot()
        object_index = {
            (row["object_type"], row["primary_key"]): row
            for row in snapshot["objects"]
        }
        identity = (object_type, primary_key)
        if identity not in object_index:
            return {
                "schema_version": snapshot["schema_version"],
                "ontology_id": snapshot["ontology_id"],
                "object": None,
                "links": [],
                "neighbors": [],
                "null_reason": "NOT_FOUND",
            }

        matched_links: list[dict[str, Any]] = []
        neighbor_ids: set[tuple[str, str]] = set()
        for row in snapshot["links"]:
            if link_type and row["link_type"] != link_type:
                continue
            source = (
                row["source"]["object_type"],
                row["source"]["primary_key"],
            )
            target = (
                row["target"]["object_type"],
                row["target"]["primary_key"],
            )
            if source == identity:
                matched_links.append(row)
                neighbor_ids.add(target)
            elif target == identity:
                matched_links.append(row)
                neighbor_ids.add(source)

        neighbors = [
            object_index[item]
            for item in sorted(neighbor_ids)
            if item in object_index
        ]
        return {
            "schema_version": snapshot["schema_version"],
            "ontology_id": snapshot["ontology_id"],
            "object": object_index[identity],
            "links": matched_links,
            "neighbors": neighbors,
            "null_reason": None,
        }

    def _validate_instances(
        self,
        definition: dict[str, Any],
        objects: list[dict[str, Any]],
        links: list[dict[str, Any]],
    ) -> None:
        object_types = {
            row["api_name"]: row for row in definition["object_types"]
        }
        link_types = {
            row["api_name"]: row for row in definition["link_types"]
        }
        identities: set[tuple[str, str]] = set()

        for row in objects:
            object_type_name = row.get("object_type")
            object_type = object_types.get(object_type_name)
            if object_type is None:
                raise OntologyContractError(
                    f"instance uses unknown object type "
                    f"{object_type_name!r}"
                )

            primary_key = str(row.get("primary_key") or "")
            identity = (object_type_name, primary_key)
            if not primary_key:
                raise OntologyContractError(
                    f"{object_type_name} instance missing primary_key"
                )
            if identity in identities:
                raise OntologyContractError(
                    f"duplicate object identity: {identity}"
                )
            identities.add(identity)

            properties = row.get("properties")
            if not isinstance(properties, dict):
                raise OntologyContractError(
                    f"{identity} properties must be an object"
                )
            property_contracts = {
                prop["api_name"]: prop
                for prop in object_type["properties"]
            }
            undeclared = set(properties) - set(property_contracts)
            if undeclared:
                raise OntologyContractError(
                    f"{identity} has undeclared properties: "
                    f"{sorted(undeclared)}"
                )

            for prop_name, contract in property_contracts.items():
                if prop_name not in properties:
                    raise OntologyContractError(
                        f"{identity} missing property {prop_name}"
                    )
                if (
                    properties[prop_name] is None
                    and not contract["nullable"]
                ):
                    raise OntologyContractError(
                        f"{identity} has null for non-nullable property "
                        f"{prop_name}"
                    )

        for row in links:
            link_type_name = row.get("link_type")
            contract = link_types.get(link_type_name)
            if contract is None:
                raise OntologyContractError(
                    f"instance uses unknown link type "
                    f"{link_type_name!r}"
                )

            source = row.get("source") or {}
            target = row.get("target") or {}
            source_identity = (
                source.get("object_type"),
                str(source.get("primary_key") or ""),
            )
            target_identity = (
                target.get("object_type"),
                str(target.get("primary_key") or ""),
            )

            if source_identity[0] != contract["source_object_type"]:
                raise OntologyContractError(
                    f"link {link_type_name} source type mismatch: "
                    f"{source_identity[0]!r}"
                )
            if target_identity[0] != contract["target_object_type"]:
                raise OntologyContractError(
                    f"link {link_type_name} target type mismatch: "
                    f"{target_identity[0]!r}"
                )
            if source_identity not in identities:
                raise OntologyContractError(
                    f"link {link_type_name} source does not exist: "
                    f"{source_identity}"
                )
            if target_identity not in identities:
                raise OntologyContractError(
                    f"link {link_type_name} target does not exist: "
                    f"{target_identity}"
                )


def main_ontology_runtime(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m src.io.api ontology-runtime").parse_args(argv)
    runtime = OntologyRuntime()
    definition = runtime.describe()
    snapshot = runtime.build_snapshot()
    assert snapshot["schema_version"] == "kafka-ontology-snapshot.v0.3"
    assert snapshot["action_state_version"] >= 0
    assert snapshot["object_type_counts"].get("Observation", 0) > 0
    assert snapshot["object_type_counts"].get("Source", 0) > 0
    assert snapshot["object_type_counts"].get("Document", 0) > 0
    assert snapshot["link_type_counts"].get("observationSource", 0) == snapshot["object_type_counts"]["Observation"]

    print(
        json.dumps(
            {
                "status": "PASS",
                "ontology_id": definition["ontology_id"],
                "object_types": definition["counts"]["object_types"],
                "link_types": definition["counts"]["link_types"],
                "action_types": definition["counts"]["action_types"],
                "interfaces": definition["counts"]["interfaces"],
                "object_type_counts": snapshot["object_type_counts"],
                "link_type_counts": snapshot["link_type_counts"],
                "definition_hash": snapshot["definition_hash"],
                "input_hashes": snapshot["input_hashes"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


# === Consolidated section: ontology_actions ===
ACTION_STATE_SCHEMA_VERSION = "ontology-action-state.v1"
ACTION_LOG_SCHEMA_VERSION = "ontology-action-log.v1"


class ActionError(RuntimeError):
    pass


class ActionAuthorizationError(ActionError):
    pass


class ActionConflictError(ActionError):
    pass


class ActionValidationError(ActionError):
    pass


class OntologyActionExecutor:
    """Controlled ontology mutations written only to an audited overlay."""

    def __init__(
        self,
        root: Path | str,
        ontology: OntologyRuntime | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.ontology = ontology or OntologyRuntime(self.root)
        self.runtime_dir = self.root / "data" / "ontology_runtime"
        self.state_path = self.runtime_dir / "action_state.json"
        self.log_path = self.runtime_dir / "action_log.jsonl"
        self.lock_path = self.runtime_dir / ".action.lock"

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _canonical(payload: Any) -> str:
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @staticmethod
    def _record_hash(record: dict[str, Any]) -> str:
        payload = dict(record)
        payload.pop("record_hash", None)
        return hashlib.sha256(
            OntologyActionExecutor._canonical(payload).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _target_key(object_type: str, primary_key: str) -> str:
        return f"{object_type}|{primary_key}"

    def _ensure_storage(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        if not self.state_path.exists():
            self._write_state(
                {
                    "schema_version": ACTION_STATE_SCHEMA_VERSION,
                    "global_version": 0,
                    "overrides": {},
                }
            )
        if not self.log_path.exists():
            self.log_path.write_text("", encoding="utf-8")

    def _read_state(self) -> dict[str, Any]:
        self._ensure_storage()
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != ACTION_STATE_SCHEMA_VERSION:
            raise ActionValidationError("unsupported action state schema")
        if not isinstance(payload.get("overrides"), dict):
            raise ActionValidationError("action state overrides must be an object")
        return payload

    def _write_state(self, payload: dict[str, Any]) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        temp = self.state_path.with_suffix(".json.tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
            + "\n",
            encoding="utf-8",
        )
        temp.replace(self.state_path)

    def _read_log(self) -> list[dict[str, Any]]:
        self._ensure_storage()
        rows: list[dict[str, Any]] = []
        previous_hash: str | None = None
        for line_number, raw in enumerate(
            self.log_path.read_text(encoding="utf-8").splitlines(),
            start=1,
        ):
            if not raw.strip():
                continue
            row = json.loads(raw)
            if row.get("schema_version") != ACTION_LOG_SCHEMA_VERSION:
                raise ActionValidationError(
                    f"unsupported action log schema at line {line_number}"
                )
            if row.get("previous_hash") != previous_hash:
                raise ActionValidationError(
                    f"action log hash chain broken at line {line_number}"
                )
            actual_hash = self._record_hash(row)
            if not hmac.compare_digest(
                str(row.get("record_hash") or ""),
                actual_hash,
            ):
                raise ActionValidationError(
                    f"action log record hash mismatch at line {line_number}"
                )
            rows.append(row)
            previous_hash = actual_hash
        return rows

    def _append_log(self, record: dict[str, Any]) -> dict[str, Any]:
        rows = self._read_log()
        record = dict(record)
        record["schema_version"] = ACTION_LOG_SCHEMA_VERSION
        record["previous_hash"] = (
            rows[-1]["record_hash"] if rows else None
        )
        record["record_hash"] = self._record_hash(record)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(self._canonical(record) + "\n")
        return record

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(
                self.lock_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            )
        except FileExistsError as exc:
            raise ActionConflictError(
                "another ontology action is already in progress"
            ) from exc
        try:
            os.close(descriptor)
            yield
        finally:
            self.lock_path.unlink(missing_ok=True)

    def status(self) -> dict[str, Any]:
        configured = os.getenv("ONTOLOGY_ACTIONS_ENABLED") == "1"
        actor = os.getenv("ONTOLOGY_ACTION_ACTOR", "").strip()
        role = os.getenv("ONTOLOGY_ACTION_ROLE", "").strip()
        token_configured = bool(os.getenv("ONTOLOGY_ACTION_TOKEN"))
        state = self._read_state()
        log = self._read_log()
        return {
            "schema_version": "ontology-action-status.v1",
            "enabled": configured and bool(actor) and role == "operator",
            "configured": configured,
            "actor": actor or None,
            "role": role or None,
            "token_configured": token_configured,
            "write_mode": "overlay_only",
            "global_version": state["global_version"],
            "override_count": len(state["overrides"]),
            "action_count": len(log),
            "last_record_hash": log[-1]["record_hash"] if log else None,
        }

    def _authorize(self, authorization_token: str | None) -> tuple[str, str]:
        if os.getenv("ONTOLOGY_ACTIONS_ENABLED") != "1":
            raise ActionAuthorizationError(
                "ontology actions are disabled; set ONTOLOGY_ACTIONS_ENABLED=1"
            )
        actor = os.getenv("ONTOLOGY_ACTION_ACTOR", "").strip()
        role = os.getenv("ONTOLOGY_ACTION_ROLE", "").strip()
        if not actor:
            raise ActionAuthorizationError(
                "ONTOLOGY_ACTION_ACTOR is required"
            )
        if role != "operator":
            raise ActionAuthorizationError(
                "ONTOLOGY_ACTION_ROLE must be operator"
            )

        expected = os.getenv("ONTOLOGY_ACTION_TOKEN", "")
        if authorization_token is not None:
            if not expected:
                raise ActionAuthorizationError(
                    "ONTOLOGY_ACTION_TOKEN is not configured"
                )
            if not hmac.compare_digest(
                authorization_token,
                expected,
            ):
                raise ActionAuthorizationError("invalid action token")
        return actor, role

    def _action_contract(self, action_type: str) -> dict[str, Any]:
        definition = self.ontology.definition()
        for action in definition["action_types"]:
            if action["api_name"] == action_type:
                if not action.get("executable"):
                    raise ActionValidationError(
                        f"action {action_type} is not executable"
                    )
                return action
        raise ActionValidationError(f"unknown action type: {action_type}")

    @staticmethod
    def _validate_parameter_type(
        name: str,
        value: Any,
        type_name: str,
    ) -> None:
        valid = True
        if type_name == "string":
            valid = isinstance(value, str)
        elif type_name == "boolean":
            valid = isinstance(value, bool)
        elif type_name == "integer":
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif type_name == "number":
            valid = (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
            )
        elif type_name in {"date", "datetime"}:
            valid = isinstance(value, str)
        if not valid:
            raise ActionValidationError(
                f"parameter {name} must be {type_name}"
            )

    def _validate_parameters(
        self,
        contract: dict[str, Any],
        parameters: dict[str, Any],
    ) -> None:
        declared = {
            row["api_name"]: row
            for row in contract.get("parameters", [])
        }
        unknown = set(parameters) - set(declared)
        if unknown:
            raise ActionValidationError(
                f"unknown action parameters: {sorted(unknown)}"
            )
        for name, spec in declared.items():
            if spec.get("required") and name not in parameters:
                raise ActionValidationError(
                    f"missing required action parameter: {name}"
                )
            if name in parameters:
                self._validate_parameter_type(
                    name,
                    parameters[name],
                    spec["type"],
                )

    def _request_fingerprint(
        self,
        *,
        action_type: str,
        object_type: str,
        primary_key: str,
        parameters: dict[str, Any],
    ) -> str:
        return hashlib.sha256(
            self._canonical(
                {
                    "action_type": action_type,
                    "object_type": object_type,
                    "primary_key": primary_key,
                    "parameters": parameters,
                }
            ).encode("utf-8")
        ).hexdigest()

    def execute(
        self,
        *,
        action_type: str,
        object_type: str,
        primary_key: str,
        parameters: dict[str, Any],
        idempotency_key: str,
        expected_version: int | None = None,
        dry_run: bool = False,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        actor, role = self._authorize(authorization_token)
        if not idempotency_key.strip():
            raise ActionValidationError("idempotency_key is required")
        if expected_version is None:
            raise ActionValidationError("expected_version is required")
        contract = self._action_contract(action_type)
        required_role = str(contract.get("required_role") or "")
        if required_role and role != required_role:
            raise ActionAuthorizationError(
                f"action {action_type} requires role {required_role}"
            )
        if contract["target_object_type"] != object_type:
            raise ActionValidationError(
                f"action {action_type} targets "
                f"{contract['target_object_type']}, not {object_type}"
            )
        self._validate_parameters(contract, parameters)

        target = self.ontology.get_object(
            object_type=object_type,
            primary_key=primary_key,
        )
        if target["record"] is None:
            raise ActionValidationError(
                f"target object does not exist: {object_type}/{primary_key}"
            )

        if action_type == "supersedeObservation":
            replacement_id = str(
                parameters["replacement_observation_id"]
            )
            if replacement_id == primary_key:
                raise ActionValidationError(
                    "replacement observation must differ from target"
                )
            replacement = self.ontology.get_object(
                object_type="Observation",
                primary_key=replacement_id,
            )
            if replacement["record"] is None:
                raise ActionValidationError(
                    f"replacement observation does not exist: {replacement_id}"
                )

        fingerprint = self._request_fingerprint(
            action_type=action_type,
            object_type=object_type,
            primary_key=primary_key,
            parameters=parameters,
        )

        with self._lock():
            rows = self._read_log()
            for row in rows:
                if (
                    row.get("idempotency_key") == idempotency_key
                    and row.get("actor") == actor
                    and row.get("record_type") == "action"
                ):
                    if row.get("request_fingerprint") != fingerprint:
                        raise ActionConflictError(
                            "idempotency key was already used for a different request"
                        )
                    return {
                        "schema_version": "ontology-action-result.v1",
                        "status": "IDEMPOTENT_REPLAY",
                        "action": row,
                    }

            state = self._read_state()
            key = self._target_key(object_type, primary_key)
            current = state["overrides"].get(key)
            current_version = int(
                current.get("version", 0) if current else 0
            )
            if (
                expected_version is not None
                and expected_version != current_version
            ):
                raise ActionConflictError(
                    f"expected_version={expected_version}, "
                    f"current_version={current_version}"
                )

            before_properties = dict(
                current.get("properties", {}) if current else {}
            )
            after_properties = dict(before_properties)
            for mutation in contract.get("mutations", []):
                operation = mutation["operation"]
                if operation == "set":
                    value = mutation.get("value")
                elif operation == "set_from_parameter":
                    value = parameters[mutation["parameter"]]
                else:
                    raise ActionValidationError(
                        f"unsupported mutation operation: {operation}"
                    )
                after_properties[mutation["property"]] = value

            new_version = current_version + 1
            action_id = "action:" + hashlib.sha256(
                f"{actor}|{idempotency_key}|{fingerprint}".encode("utf-8")
            ).hexdigest()[:24]
            record = {
                "record_type": "action",
                "action_id": action_id,
                "action_type": action_type,
                "actor": actor,
                "role": role,
                "executed_at": self._now(),
                "idempotency_key": idempotency_key,
                "request_fingerprint": fingerprint,
                "target": {
                    "object_type": object_type,
                    "primary_key": primary_key,
                },
                "parameters": parameters,
                "prior_version": current_version,
                "new_version": new_version,
                "before": before_properties,
                "after": after_properties,
                "dry_run": dry_run,
            }

            if dry_run:
                return {
                    "schema_version": "ontology-action-result.v1",
                    "status": "DRY_RUN",
                    "action": record,
                }

            state["overrides"][key] = {
                "version": new_version,
                "properties": after_properties,
                "updated_at": record["executed_at"],
                "last_action_id": action_id,
            }
            state["global_version"] = int(state["global_version"]) + 1
            self._write_state(state)
            logged = self._append_log(record)

            return {
                "schema_version": "ontology-action-result.v1",
                "status": "EXECUTED",
                "action": logged,
            }

    def rollback(
        self,
        *,
        action_id: str,
        idempotency_key: str,
        expected_version: int | None = None,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        actor, role = self._authorize(authorization_token)
        if not idempotency_key.strip():
            raise ActionValidationError("idempotency_key is required")
        if expected_version is None:
            raise ActionValidationError("expected_version is required")

        with self._lock():
            rows = self._read_log()
            original = next(
                (
                    row
                    for row in rows
                    if row.get("action_id") == action_id
                    and row.get("record_type") == "action"
                ),
                None,
            )
            if original is None:
                raise ActionValidationError(
                    f"action not found: {action_id}"
                )

            for row in rows:
                if (
                    row.get("idempotency_key") == idempotency_key
                    and row.get("actor") == actor
                    and row.get("record_type") == "rollback"
                ):
                    if row.get("rollback_of") != action_id:
                        raise ActionConflictError(
                            "idempotency key was already used for a different rollback"
                        )
                    return {
                        "schema_version": "ontology-action-result.v1",
                        "status": "IDEMPOTENT_REPLAY",
                        "action": row,
                    }

            target = original["target"]
            key = self._target_key(
                target["object_type"],
                target["primary_key"],
            )
            state = self._read_state()
            current = state["overrides"].get(key)
            current_version = int(
                current.get("version", 0) if current else 0
            )
            required_version = int(original["new_version"])
            if current_version != required_version:
                raise ActionConflictError(
                    "cannot rollback because target has changed since the action"
                )
            if (
                expected_version is not None
                and expected_version != current_version
            ):
                raise ActionConflictError(
                    f"expected_version={expected_version}, "
                    f"current_version={current_version}"
                )

            rollback_id = "rollback:" + hashlib.sha256(
                f"{actor}|{idempotency_key}|{action_id}".encode("utf-8")
            ).hexdigest()[:24]
            before = dict(current.get("properties", {}) if current else {})
            restored = dict(original.get("before") or {})
            new_version = current_version + 1
            timestamp = self._now()

            state["overrides"][key] = {
                "version": new_version,
                "properties": restored,
                "updated_at": timestamp,
                "last_action_id": rollback_id,
            }
            state["global_version"] = int(state["global_version"]) + 1
            self._write_state(state)

            record = self._append_log(
                {
                    "record_type": "rollback",
                    "action_id": rollback_id,
                    "rollback_of": action_id,
                    "actor": actor,
                    "role": role,
                    "executed_at": timestamp,
                    "idempotency_key": idempotency_key,
                    "target": target,
                    "prior_version": current_version,
                    "new_version": new_version,
                    "before": before,
                    "after": restored,
                }
            )
            return {
                "schema_version": "ontology-action-result.v1",
                "status": "ROLLED_BACK",
                "action": record,
            }

    def log(
        self,
        *,
        limit: int = 100,
    ) -> dict[str, Any]:
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        rows = self._read_log()
        selected = rows[-limit:]
        return {
            "schema_version": ACTION_LOG_SCHEMA_VERSION,
            "count": len(selected),
            "records": selected,
        }


# === Consolidated section: data_platform ===
STANDARD_SCHEMA_VERSION = "data-platform-standard.v1"
REPOSITORY = "KAFKA2306/semiconductor-earnings-model"
MAX_QUERY_LENGTH = 128
PROTOCOL_VERSION = "2026-07-28"
MAX_REQUEST_BODY_SIZE = 64 * 1024


class DataContractError(RuntimeError):
    """Raised when canonical data violates a fail-closed contract."""


class DataPlatformService:
    """Read-only deterministic projection of the canonical earnings ledger."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else ROOT
        self.root = self.root.resolve()
        self.ledger = self.root / "data" / "earnings_ledger"
        self.ontology = OntologyRuntime(self.root)
        self.ontology_actions = OntologyActionExecutor(self.root, self.ontology)

    def _safe_path(self, relative_path: str) -> Path:
        path = (self.root / relative_path).resolve()
        if self.root != path and self.root not in path.parents:
            raise DataContractError(f"path escapes repository root: {relative_path}")
        return path

    def _read_json(self, relative_path: str, content: bytes | None = None) -> dict[str, Any]:
        payload = json.loads((self._read_source_bytes(relative_path) if content is None else content).decode("utf-8"))
        if not isinstance(payload, dict):
            raise DataContractError(f"expected JSON object: {relative_path}")
        return payload

    def _read_source_bytes(self, relative_path: str) -> bytes:
        path = self._safe_path(relative_path)
        if not path.is_file():
            raise DataContractError(f"required artifact missing: {relative_path}")
        return path.read_bytes()

    @staticmethod
    def _decode_ndjson(relative_path: str, content: bytes) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for line_number, raw in enumerate(content.decode("utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise DataContractError(f"expected object at {relative_path}:{line_number}")
            records.append(record)
        return records

    def _sha256(self, relative_path: str) -> str:
        return hashlib.sha256(self._read_source_bytes(relative_path)).hexdigest()

    @staticmethod
    def _timestamp(record: dict[str, Any]) -> str | None:
        for field in (
            "generated_at",
            "run_at",
            "generated_from_run_at",
            "verified_at",
            "retrieved_at",
            "published_at",
            "report_date",
        ):
            value = record.get(field)
            if value is not None:
                return str(value)
        return None

    @staticmethod
    def _source_url(record: dict[str, Any]) -> str | None:
        value = record.get("source_url")
        return str(value) if value else None

    def _envelope(
        self,
        *,
        canonical_id: str,
        data_layer: str,
        source_path: str,
        record: dict[str, Any],
        source_type: str,
        source_id: str,
        source_doc_id: str | None = None,
        source_url: str | None = None,
        source_observed_at: str | None = None,
        data_as_of: str | None = None,
        generated_at: str | None = None,
        freshness: str | None = None,
        stale: bool | None = None,
        null_reason: str | None = None,
        derivation_method: str = "deterministic_projection",
        basis: str = "canonical_ledger",
        provenance_extra: dict[str, Any] | None = None,
        source_hash: str | None = None,
    ) -> dict[str, Any]:
        if data_layer not in {"raw/bronze", "normalized/silver", "public/gold"}:
            raise DataContractError(f"unknown data layer: {data_layer}")
        if source_hash is None:
            source_hash = self._sha256(source_path)
        observed = source_observed_at if source_observed_at is not None else self._timestamp(record)
        as_of = data_as_of if data_as_of is not None else observed
        generated = generated_at if generated_at is not None else observed
        provenance = {
            "repository": REPOSITORY,
            "source_path": source_path,
            "source_hash": source_hash,
            "projection": derivation_method,
        }
        if provenance_extra:
            provenance.update(provenance_extra)
        return {
            "canonical_id": canonical_id,
            "schema_version": STANDARD_SCHEMA_VERSION,
            "data_layer": data_layer,
            "data_as_of": as_of,
            "generated_at": generated,
            "source_type": source_type,
            "source_id": source_id,
            "source_doc_id": source_doc_id,
            "source_url": source_url,
            "source_observed_at": observed,
            "source_hash": source_hash,
            "freshness": freshness,
            "stale": stale,
            "null_reason": null_reason,
            "derivation_method": derivation_method,
            "basis": basis,
            "provenance": provenance,
            "record": record,
        }

    def _validate_query(self, query: str) -> str:
        query = query.strip()
        if len(query) > MAX_QUERY_LENGTH:
            raise ValueError(f"query exceeds {MAX_QUERY_LENGTH} characters")
        return query.casefold()

    def _earnings_projection(
        self, source_hash: str, key: str, event_count: int, *, full: bool = False,
    ) -> list[int] | None:
        index = self._safe_path(f"data/earnings_ledger/{HISTORY_ORDER_NAME}")
        if not index.is_file():
            return None
        order = json.loads(index.read_bytes())
        if order.get("source_sha256") != source_hash:
            return None
        indices = order[key] if full else order.get(key)
        if indices is None and not full:
            return None
        if (not isinstance(indices, list)
                or (full and len(indices) != event_count)
                or any(type(i) is not int or not 1 <= i <= event_count for i in indices)
                or len(set(indices)) != len(indices)):
            raise DataContractError("invalid earnings history order" if full else "invalid earnings company projection")
        return indices

    def _company_records(
        self, events: list[dict[str, Any]], ordinals: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        def project(event: dict[str, Any]) -> dict[str, Any]:
            company_id = str(event.get("company_id") or "").strip()
            if not company_id:
                raise DataContractError("canonical earnings event missing company_id")
            return {
                "company_id": company_id,
                "company_name": event.get("company_name"),
                "ticker": event.get("ticker"),
                "data_as_of": event.get("published_at") or event.get("report_date"),
                "freshness": event.get("freshness"),
                "schema_version": event.get("schema_version"),
            }

        def display_order(row: dict[str, Any]) -> tuple[str, str]:
            return str(row.get("company_name") or "").casefold(), row["company_id"]

        if ordinals is not None:
            return sorted((project(events[i - 1]) for i in ordinals), key=display_order)

        # Raw-only bundles retain the same lookup when the projection is not shipped.
        by_id: dict[str, dict[str, Any]] = {}
        for event in events:
            candidate = project(event)
            company_id = candidate["company_id"]
            current = by_id.get(company_id)
            if current is None or str(candidate.get("data_as_of") or "") > str(current.get("data_as_of") or ""):
                by_id[company_id] = candidate
        return sorted(by_id.values(), key=display_order)

    def search_companies(self, query: str = "") -> dict[str, Any]:
        needle = self._validate_query(query)
        source_path = "data/earnings_ledger/events.ndjson"
        content = self._read_source_bytes(source_path)
        source_hash = hashlib.sha256(content).hexdigest()
        records = []
        events = self._decode_ndjson(source_path, content)
        ordinals = self._earnings_projection(source_hash, "companies", len(events))
        for row in self._company_records(events, ordinals):
            haystack = " ".join(
                str(row.get(key) or "")
                for key in ("company_id", "company_name", "ticker")
            ).casefold()
            if needle and needle not in haystack:
                continue
            company_id = str(row["company_id"])
            records.append(
                self._envelope(
                    canonical_id=f"company:{company_id}",
                    data_layer="normalized/silver",
                    source_path=source_path,
                    source_hash=source_hash,
                    record=row,
                    source_type="canonical_ledger",
                    source_id=company_id,
                    data_as_of=str(row.get("data_as_of") or "") or None,
                    freshness=str(row.get("freshness") or "") or None,
                    stale=(str(row.get("freshness") or "").upper() != "PASS") if row.get("freshness") is not None else None,
                    derivation_method="deduplicate_company_identity",
                    basis="accepted_earnings_events",
                )
            )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "query": query, "count": len(records), "records": records}

    def _event_envelope(self, event: dict[str, Any], source_hash: str) -> dict[str, Any]:
        event_id = str(event.get("event_id") or "").strip()
        company_id = str(event.get("company_id") or "").strip()
        if not event_id or not company_id:
            raise DataContractError("canonical earnings event missing event_id/company_id")
        freshness = str(event.get("freshness") or "") or None
        return self._envelope(
            canonical_id=f"earnings-event:{event_id}",
            data_layer="normalized/silver",
            source_path="data/earnings_ledger/events.ndjson",
            source_hash=source_hash,
            record=event,
            source_type=str(event.get("source_adapter") or "canonical_ledger"),
            source_id=company_id,
            source_doc_id=str(event.get("accession_number") or event_id),
            source_url=self._source_url(event),
            source_observed_at=str(event.get("retrieved_at") or event.get("published_at") or "") or None,
            data_as_of=str(event.get("published_at") or event.get("report_date") or "") or None,
            generated_at=str(event.get("retrieved_at") or event.get("published_at") or "") or None,
            freshness=freshness,
            stale=(freshness.upper() != "PASS") if freshness is not None else None,
            derivation_method="identity_projection",
            basis=str(event.get("document_type") or "accepted_primary_source_event"),
            provenance_extra={"event_id": event_id},
        )

    def _company_earnings_events(self, company_id: str, *, reverse: bool = False) -> tuple[list[dict], str]:
        path = "data/earnings_ledger/events.ndjson"
        content = self._read_source_bytes(path)
        source_hash = hashlib.sha256(content).hexdigest()
        events = self._decode_ndjson(path, content)
        indices = self._earnings_projection(source_hash, "latest" if reverse else "history", len(events), full=True)
        # Raw-only checkouts and partially refreshed local ledgers still serve the same contract.
        if indices is not None:
            return [
                events[i - 1] for i in indices
                if str(events[i - 1].get("company_id") or "").casefold() == company_id
            ], source_hash
        matches = [
            event for event in events
            if str(event.get("company_id") or "").casefold() == company_id
        ]
        matches.sort(key=lambda row: (str(row.get("report_date") or ""), str(row.get("published_at") or "")), reverse=reverse)
        return matches, source_hash

    def get_company_earnings(self, company_id: str) -> dict[str, Any]:
        company_id = self._validate_query(company_id)
        matches, source_hash = self._company_earnings_events(company_id, reverse=True)
        if not matches:
            return {
                "schema_version": STANDARD_SCHEMA_VERSION,
                "company_id": company_id,
                "count": 0,
                "records": [],
                "null_reason": "NOT_FOUND",
            }
        record = self._event_envelope(matches[0], source_hash)
        return {"schema_version": STANDARD_SCHEMA_VERSION, "company_id": company_id, "count": 1, "records": [record], "null_reason": None}

    def get_earnings_history(self, company_id: str) -> dict[str, Any]:
        company_id = self._validate_query(company_id)
        matches, source_hash = self._company_earnings_events(company_id)
        records = [self._event_envelope(event, source_hash) for event in matches]
        return {
            "schema_version": STANDARD_SCHEMA_VERSION,
            "company_id": company_id,
            "count": len(records),
            "records": records,
            "null_reason": None if records else "NOT_FOUND",
        }

    def get_evidence(self, event_id: str = "") -> dict[str, Any]:
        event_id = self._validate_query(event_id)
        source_path = "data/earnings_ledger/events.ndjson"
        content = self._read_source_bytes(source_path)
        events = self._decode_ndjson(source_path, content)
        source_hash = hashlib.sha256(content).hexdigest()
        if event_id:
            events = [event for event in events if str(event.get("event_id") or "").casefold() == event_id]
        records = []
        for event in events:
            event_identifier = str(event.get("event_id") or "")
            records.append(
                self._envelope(
                    canonical_id=f"evidence:{event_identifier}",
                    data_layer="normalized/silver",
                    source_path=source_path,
                    source_hash=source_hash,
                    record={
                        "event_id": event_identifier,
                        "company_id": event.get("company_id"),
                        "document_type": event.get("document_type"),
                        "report_date": event.get("report_date"),
                        "source_url": event.get("source_url"),
                        "accession_number": event.get("accession_number"),
                    },
                    source_type=str(event.get("source_adapter") or "canonical_ledger"),
                    source_id=str(event.get("company_id") or ""),
                    source_doc_id=str(event.get("accession_number") or event_identifier),
                    source_url=self._source_url(event),
                    source_observed_at=str(event.get("retrieved_at") or event.get("published_at") or "") or None,
                    data_as_of=str(event.get("published_at") or event.get("report_date") or "") or None,
                    generated_at=str(event.get("retrieved_at") or event.get("published_at") or "") or None,
                    freshness=str(event.get("freshness") or "") or None,
                    stale=(str(event.get("freshness") or "").upper() != "PASS") if event.get("freshness") is not None else None,
                    derivation_method="evidence_projection",
                    basis="accepted_primary_source_event",
                    provenance_extra={"event_id": event_identifier},
                )
            )
        audit_path = "data/earnings_ledger/evidence_latest.json"
        audit_content = self._read_source_bytes(audit_path)
        audit = self._read_json(audit_path, audit_content)
        records.append(
            self._envelope(
                canonical_id="evidence-audit:latest",
                data_layer="normalized/silver",
                source_path=audit_path,
                source_hash=hashlib.sha256(audit_content).hexdigest(),
                record=audit,
                source_type="deterministic_audit",
                source_id="earnings-evidence-audit",
                data_as_of=self._timestamp(audit),
                generated_at=self._timestamp(audit),
                freshness="PASS" if audit.get("status") == "PASS" else "FAIL",
                stale=False if audit.get("status") == "PASS" else None,
                null_reason="NO_VERIFIED_EVIDENCE_IN_WINDOW" if not audit.get("evidence") else None,
                derivation_method="audit_passthrough",
                basis="earnings_evidence_audit",
            )
        )
        return {
            "schema_version": STANDARD_SCHEMA_VERSION,
            "event_id": event_id or None,
            "count": len(records),
            "records": records,
            "null_reason": "NOT_FOUND" if event_id and len(records) == 1 else None,
        }

    def get_lineage(self) -> dict[str, Any]:
        lineage = self._read_json("data/earnings_ledger/lineage_latest.json")
        record = self._envelope(
            canonical_id="lineage:latest",
            data_layer="normalized/silver",
            source_path="data/earnings_ledger/lineage_latest.json",
            record=lineage,
            source_type="deterministic_lineage",
            source_id="earnings-ledger-lineage",
            data_as_of=self._timestamp(lineage),
            generated_at=self._timestamp(lineage),
            freshness="PASS" if lineage.get("status") == "PASS" else "FAIL",
            stale=False if lineage.get("status") == "PASS" else None,
            derivation_method="lineage_passthrough",
            basis="sha256_bound_artifact_manifest",
        )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "records": [record]}

    def get_audit_status(self) -> dict[str, Any]:
        paths = sorted(
            str(path.relative_to(self.root)).replace("\\", "/")
            for path in self.ledger.glob("*audit_latest.json")
        )
        if not paths:
            raise DataContractError("no canonical audit artifacts found")
        records = []
        status = "PASS"
        for relative_path in paths:
            audit = self._read_json(relative_path)
            audit_status = str(audit.get("status") or "UNKNOWN").upper()
            if audit_status not in {"PASS", "SUCCESS"}:
                status = "BLOCKED"
            records.append(
                self._envelope(
                    canonical_id=f"audit:{Path(relative_path).stem}",
                    data_layer="normalized/silver",
                    source_path=relative_path,
                    record=audit,
                    source_type="deterministic_audit",
                    source_id=Path(relative_path).stem,
                    data_as_of=self._timestamp(audit),
                    generated_at=self._timestamp(audit),
                    freshness="PASS" if audit_status in {"PASS", "SUCCESS"} else audit_status,
                    stale=False if audit_status in {"PASS", "SUCCESS"} else None,
                    null_reason=None if audit_status != "UNKNOWN" else "AUDIT_STATUS_UNKNOWN",
                    derivation_method="audit_passthrough",
                    basis="canonical_ledger_audit",
                )
            )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "status": status, "count": len(records), "records": records}

    def get_publication_snapshot(self) -> dict[str, Any]:
        publication = self._read_json("data/earnings_ledger/publication_latest.json")
        audit_status = str(publication.get("audit_status") or "UNKNOWN").upper()
        record = self._envelope(
            canonical_id="publication:latest",
            data_layer="public/gold",
            source_path="data/earnings_ledger/publication_latest.json",
            record=publication,
            source_type="deterministic_publication",
            source_id="earnings-ledger-publication",
            data_as_of=self._timestamp(publication),
            generated_at=self._timestamp(publication),
            freshness="PASS" if audit_status == "PASS" else audit_status,
            stale=False if audit_status == "PASS" else None,
            null_reason="NO_FRESH_PUBLISHABLE_EVENTS" if not publication.get("events") else None,
            derivation_method="publication_projection",
            basis="audit_pass_and_freshness_gate",
        )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "records": [record]}

    def get_data_quality(self) -> dict[str, Any]:
        audit = self.get_audit_status()
        publication = self.get_publication_snapshot()["records"][0]
        lineage = self.get_lineage()["records"][0]
        lineage_record = lineage["record"]
        artifact_checks = []
        revision_changed = False
        missing_artifact = False
        for artifact in lineage_record.get("artifacts", []):
            relative_path = artifact.get("path")
            expected_hash = artifact.get("sha256")
            if not relative_path or not expected_hash:
                continue
            path = self._safe_path(str(relative_path))
            if not path.is_file():
                state = "MISSING"
                actual_hash = None
                revision_changed = True
                missing_artifact = True
            else:
                actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                state = "MATCH" if actual_hash == expected_hash else "REVISION_CHANGED"
                revision_changed = revision_changed or state != "MATCH"
            artifact_checks.append(
                {
                    "path": relative_path,
                    "expected_sha256": expected_hash,
                    "current_sha256": actual_hash,
                    "state": state,
                }
            )
        publication_status = str(publication["record"].get("audit_status") or "UNKNOWN").upper()
        reasons = []
        if audit["status"] != "PASS":
            reasons.append("CANONICAL_AUDIT_NOT_PASS")
        if publication_status != "PASS":
            reasons.append("PUBLICATION_AUDIT_NOT_PASS")
        if revision_changed:
            reasons.append("LINEAGE_REVISION_CHANGED")
        if missing_artifact:
            reasons.append("LINEAGE_ARTIFACT_MISSING")
        blocking_reasons = {"CANONICAL_AUDIT_NOT_PASS", "PUBLICATION_AUDIT_NOT_PASS", "LINEAGE_ARTIFACT_MISSING"}
        status = "BLOCKED" if blocking_reasons.intersection(reasons) else "PASS"
        quality_record = {
            "status": status,
            "reasons": reasons,
            "audit_record_count": audit["count"],
            "publication_audit_status": publication_status,
            "lineage_status": lineage_record.get("status"),
            "lineage_artifacts": artifact_checks,
            "lineage_revision_changed": revision_changed,
            "fail_closed": True,
        }
        record = self._envelope(
            canonical_id="data-quality:latest",
            data_layer="public/gold",
            source_path="data/earnings_ledger/lineage_latest.json",
            record=quality_record,
            source_type="deterministic_quality_gate",
            source_id="data-quality",
            data_as_of=self._timestamp(lineage_record),
            generated_at=self._timestamp(lineage_record),
            freshness=status,
            stale=None,
            null_reason=None,
            derivation_method="deterministic_quality_projection",
            basis="audit_publication_and_sha256_lineage",
            provenance_extra={
                "audit_status": audit["status"],
                "publication_source_hash": publication["source_hash"],
            },
        )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "status": status, "records": [record]}


    def get_ontology_definition(self) -> dict[str, Any]:
        definition = self.ontology.describe()
        record = self._envelope(
            canonical_id="ontology:semiconductor-financial-research",
            data_layer="normalized/silver",
            source_path="data/ontology/semiconductor.ontology.json",
            record=definition,
            source_type="ontology_definition",
            source_id=definition["ontology_id"],
            data_as_of=None,
            generated_at=None,
            freshness="PASS",
            stale=False,
            null_reason=None,
            derivation_method="ontology_contract_projection",
            basis="versioned_ontology_definition",
        )
        return {
            "schema_version": STANDARD_SCHEMA_VERSION,
            "records": [record],
        }

    def get_ontology_snapshot(self) -> dict[str, Any]:
        snapshot = self.ontology.build_snapshot()
        record = self._envelope(
            canonical_id="ontology-snapshot:semiconductor-financial-research",
            data_layer="normalized/silver",
            source_path="data/ontology/semiconductor.ontology.json",
            record=snapshot,
            source_type="ontology_projection",
            source_id=snapshot["ontology_id"],
            data_as_of=None,
            generated_at=None,
            freshness="PASS",
            stale=False,
            null_reason=None,
            derivation_method="deterministic_ontology_projection",
            basis="ontology_definition_plus_canonical_repository_data",
            provenance_extra={
                "definition_hash": snapshot["definition_hash"],
                "input_hashes": snapshot["input_hashes"],
            },
        )
        return {
            "schema_version": STANDARD_SCHEMA_VERSION,
            "records": [record],
        }

    def search_ontology_objects(
        self,
        object_type: str = "",
        query: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        self._validate_query(query)
        return self.ontology.search_objects(
            object_type=object_type,
            query=query,
            limit=limit,
        )

    def get_ontology_object(
        self,
        object_type: str,
        primary_key: str,
    ) -> dict[str, Any]:
        if not object_type.strip() or not primary_key.strip():
            raise ValueError("object_type and primary_key are required")
        return self.ontology.get_object(
            object_type=object_type.strip(),
            primary_key=primary_key.strip(),
        )

    def get_ontology_neighbors(
        self,
        object_type: str,
        primary_key: str,
        link_type: str = "",
    ) -> dict[str, Any]:
        if not object_type.strip() or not primary_key.strip():
            raise ValueError("object_type and primary_key are required")
        return self.ontology.get_neighbors(
            object_type=object_type.strip(),
            primary_key=primary_key.strip(),
            link_type=link_type.strip(),
        )


    def get_ontology_action_status(self) -> dict[str, Any]:
        return self.ontology_actions.status()

    def get_ontology_action_log(self, limit: int = 100) -> dict[str, Any]:
        return self.ontology_actions.log(limit=limit)

    def execute_ontology_action(
        self,
        *,
        action_type: str,
        object_type: str,
        primary_key: str,
        parameters: dict[str, Any],
        idempotency_key: str,
        expected_version: int | None = None,
        dry_run: bool = False,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        return self.ontology_actions.execute(
            action_type=action_type,
            object_type=object_type,
            primary_key=primary_key,
            parameters=parameters,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            dry_run=dry_run,
            authorization_token=authorization_token,
        )

    def rollback_ontology_action(
        self,
        *,
        action_id: str,
        idempotency_key: str,
        expected_version: int | None = None,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        return self.ontology_actions.rollback(
            action_id=action_id,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            authorization_token=authorization_token,
        )


_SERVICE: DataPlatformService | None = None


def service() -> DataPlatformService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = DataPlatformService()
    return _SERVICE


def _json_argument(argument: str) -> dict[str, Any]:
    if not argument:
        return {}
    payload = json.loads(argument)
    if not isinstance(payload, dict):
        raise ValueError("argument must be a JSON object")
    return payload


def execute(operation: str, argument: str = "") -> dict[str, Any]:
    api = service()
    if operation == "search_companies":
        return api.search_companies(argument)
    if operation == "get_company_earnings":
        return api.get_company_earnings(argument)
    if operation == "get_earnings_history":
        return api.get_earnings_history(argument)
    if operation == "get_evidence":
        return api.get_evidence(argument)
    if operation == "get_lineage":
        return api.get_lineage()
    if operation == "get_audit_status":
        return api.get_audit_status()
    if operation == "get_publication_snapshot":
        return api.get_publication_snapshot()
    if operation == "get_data_quality":
        return api.get_data_quality()
    if operation == "get_ontology_definition":
        return api.get_ontology_definition()
    if operation == "get_ontology_snapshot":
        return api.get_ontology_snapshot()
    if operation == "search_ontology_objects":
        payload = _json_argument(argument)
        return api.search_ontology_objects(
            str(payload.get("object_type") or ""),
            str(payload.get("query") or ""),
            int(payload.get("limit") or 50),
        )
    if operation == "get_ontology_object":
        payload = _json_argument(argument)
        return api.get_ontology_object(
            str(payload.get("object_type") or ""),
            str(payload.get("primary_key") or ""),
        )
    if operation == "get_ontology_neighbors":
        payload = _json_argument(argument)
        return api.get_ontology_neighbors(
            str(payload.get("object_type") or ""),
            str(payload.get("primary_key") or ""),
            str(payload.get("link_type") or ""),
        )
    if operation == "get_ontology_action_status":
        return api.get_ontology_action_status()
    if operation == "get_ontology_action_log":
        payload = _json_argument(argument)
        return api.get_ontology_action_log(int(payload.get("limit") or 100))
    if operation == "execute_ontology_action":
        payload = _json_argument(argument)
        return api.execute_ontology_action(
            action_type=str(payload.get("action_type") or ""),
            object_type=str(payload.get("object_type") or ""),
            primary_key=str(payload.get("primary_key") or ""),
            parameters=dict(payload.get("parameters") or {}),
            idempotency_key=str(payload.get("idempotency_key") or ""),
            expected_version=payload.get("expected_version"),
            dry_run=bool(payload.get("dry_run", False)),
        )
    if operation == "rollback_ontology_action":
        payload = _json_argument(argument)
        return api.rollback_ontology_action(
            action_id=str(payload.get("action_id") or ""),
            idempotency_key=str(payload.get("idempotency_key") or ""),
            expected_version=payload.get("expected_version"),
        )
    raise ValueError(f"unknown operation: {operation}")


def dispatch_rest(
    path: str,
    query_string: str = "",
    *,
    method: str = "GET",
    body: dict | None = None,
    authorization_token: str | None = None,
) -> dict:
    """Map REST requests to deterministic read or controlled action operations."""
    params = parse_qs(query_string, keep_blank_values=True)
    method = method.upper()
    if method == "POST":
        payload = body or {}
        if path == "/api/data-platform/v1/ontology/actions/execute":
            return service().execute_ontology_action(
                action_type=str(payload.get("action_type") or ""),
                object_type=str(payload.get("object_type") or ""),
                primary_key=str(payload.get("primary_key") or ""),
                parameters=dict(payload.get("parameters") or {}),
                idempotency_key=str(payload.get("idempotency_key") or ""),
                expected_version=payload.get("expected_version"),
                dry_run=bool(payload.get("dry_run", False)),
                authorization_token=authorization_token,
            )
        if path == "/api/data-platform/v1/ontology/actions/rollback":
            return service().rollback_ontology_action(
                action_id=str(payload.get("action_id") or ""),
                idempotency_key=str(payload.get("idempotency_key") or ""),
                expected_version=payload.get("expected_version"),
                authorization_token=authorization_token,
            )
        raise KeyError(path)
    if path == "/api/data-platform/v1/companies":
        return service().search_companies(params.get("q", [""])[0])
    if path.startswith("/api/data-platform/v1/companies/") and path.endswith("/earnings"):
        company_id = path[len("/api/data-platform/v1/companies/") : -len("/earnings")].strip("/")
        return service().get_company_earnings(company_id)
    if path.startswith("/api/data-platform/v1/companies/") and path.endswith("/history"):
        company_id = path[len("/api/data-platform/v1/companies/") : -len("/history")].strip("/")
        return service().get_earnings_history(company_id)
    if path == "/api/data-platform/v1/evidence":
        return service().get_evidence(params.get("event_id", [""])[0])
    if path == "/api/data-platform/v1/lineage":
        return service().get_lineage()
    if path == "/api/data-platform/v1/audit":
        return service().get_audit_status()
    if path == "/api/data-platform/v1/publication":
        return service().get_publication_snapshot()
    if path == "/api/data-platform/v1/quality":
        return service().get_data_quality()
    if path == "/api/data-platform/v1/ontology":
        return service().get_ontology_definition()
    if path == "/api/data-platform/v1/ontology/snapshot":
        return service().get_ontology_snapshot()
    if path == "/api/data-platform/v1/ontology/actions/status":
        return service().get_ontology_action_status()
    if path == "/api/data-platform/v1/ontology/actions/log":
        return service().get_ontology_action_log(
            int(params.get("limit", ["100"])[0])
        )
    if path == "/api/data-platform/v1/ontology/objects":
        return service().search_ontology_objects(
            params.get("type", [""])[0],
            params.get("q", [""])[0],
            int(params.get("limit", ["50"])[0]),
        )
    prefix = "/api/data-platform/v1/ontology/objects/"
    if path.startswith(prefix):
        remainder = path[len(prefix):].strip("/")
        parts = [unquote(part) for part in remainder.split("/") if part]
        if len(parts) == 3 and parts[2] == "neighbors":
            return service().get_ontology_neighbors(
                parts[0],
                parts[1],
                params.get("link_type", [""])[0],
            )
        if len(parts) == 2:
            return service().get_ontology_object(parts[0], parts[1])
    raise KeyError(path)


def application(environ: dict, start_response: Callable) -> list[bytes]:
    """WSGI adapter for deterministic reads and controlled ontology actions."""
    method = str(environ.get("REQUEST_METHOD") or "GET").upper()
    if method not in {"GET", "POST"}:
        payload = {"error": "METHOD_NOT_ALLOWED", "allowed": ["GET", "POST"]}
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        start_response(
            f"{HTTPStatus.METHOD_NOT_ALLOWED.value} {HTTPStatus.METHOD_NOT_ALLOWED.phrase}",
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(body))),
                ("Allow", "GET, POST"),
            ],
        )
        return [body]

    request_body: dict | None = None
    authorization_token: str | None = None
    if method == "POST":
        try:
            content_length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            content_length = 0
        if content_length < 0 or content_length > MAX_REQUEST_BODY_SIZE:
            payload = {"error": "REQUEST_TOO_LARGE"}
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            start_response(
                f"{HTTPStatus.REQUEST_ENTITY_TOO_LARGE.value} {HTTPStatus.REQUEST_ENTITY_TOO_LARGE.phrase}",
                [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))),
                ],
            )
            return [body]
        raw = environ["wsgi.input"].read(content_length) if content_length else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("body must be an object")
            request_body = parsed
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            payload = {"error": "INVALID_JSON"}
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            start_response(
                f"{HTTPStatus.BAD_REQUEST.value} {HTTPStatus.BAD_REQUEST.phrase}",
                [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))),
                ],
            )
            return [body]

        authorization = str(environ.get("HTTP_AUTHORIZATION") or "")
        if authorization.startswith("Bearer "):
            authorization_token = authorization[len("Bearer "):]
        else:
            authorization_token = ""

    try:
        payload = dispatch_rest(
            str(environ.get("PATH_INFO") or ""),
            str(environ.get("QUERY_STRING") or ""),
            method=method,
            body=request_body,
            authorization_token=authorization_token,
        )
        status = HTTPStatus.OK
    except ActionAuthorizationError as exc:
        payload = {"error": "FORBIDDEN", "detail": str(exc)}
        status = HTTPStatus.FORBIDDEN
    except ActionConflictError as exc:
        payload = {"error": "CONFLICT", "detail": str(exc)}
        status = HTTPStatus.CONFLICT
    except ActionValidationError as exc:
        payload = {"error": "INVALID_ACTION", "detail": str(exc)}
        status = HTTPStatus.BAD_REQUEST
    except ValueError as exc:
        payload = {"error": "BAD_REQUEST", "detail": str(exc)}
        status = HTTPStatus.BAD_REQUEST
    except KeyError:
        payload = {"error": "NOT_FOUND"}
        status = HTTPStatus.NOT_FOUND

    body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    start_response(
        f"{status.value} {status.phrase}",
        [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]


def serve_rest() -> None:
    from wsgiref.simple_server import make_server

    with make_server("127.0.0.1", 8080, application) as server:
        server.serve_forever()


@cache
def build_mcp_server():
    from mcp.server import MCPServer

    mcp = MCPServer(
        "semiconductor-earnings-data-platform",
        version="1.0.0",
        description="Deterministic ontology data platform with controlled overlay-only actions.",
    )

    @mcp.tool()
    def search_companies(query: str = "") -> dict[str, Any]:
        """Search canonical company identities by company id, name, or ticker."""
        return service().search_companies(query)


    @mcp.tool()
    def get_company_earnings(company_id: str) -> dict[str, Any]:
        """Return the latest canonical earnings event for one company."""
        return service().get_company_earnings(company_id)


    @mcp.tool()
    def get_earnings_history(company_id: str) -> dict[str, Any]:
        """Return the canonical earnings event history for one company."""
        return service().get_earnings_history(company_id)


    @mcp.tool()
    def get_evidence(event_id: str = "") -> dict[str, Any]:
        """Return event evidence and the latest evidence audit."""
        return service().get_evidence(event_id)


    @mcp.tool()
    def get_lineage() -> dict[str, Any]:
        """Return the SHA-256-bound canonical lineage manifest."""
        return service().get_lineage()


    @mcp.tool()
    def get_audit_status() -> dict[str, Any]:
        """Return all canonical ledger audit artifacts and aggregate status."""
        return service().get_audit_status()


    @mcp.tool()
    def get_publication_snapshot() -> dict[str, Any]:
        """Return the latest fail-closed publication snapshot."""
        return service().get_publication_snapshot()


    @mcp.tool()
    def get_data_quality() -> dict[str, Any]:
        """Return deterministic audit, publication, and lineage quality status."""
        return service().get_data_quality()


    @mcp.tool()
    def get_ontology_definition() -> dict[str, Any]:
        """Return the versioned ontology type, link, action, and interface contract."""
        return service().get_ontology_definition()


    @mcp.tool()
    def get_ontology_snapshot() -> dict[str, Any]:
        """Return deterministic ontology objects and links projected from canonical data."""
        return service().get_ontology_snapshot()


    @mcp.tool()
    def search_ontology_objects(
        object_type: str = "",
        query: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        """Search ontology objects by type and text across object properties."""
        return service().search_ontology_objects(object_type, query, limit)


    @mcp.tool()
    def get_ontology_object(
        object_type: str,
        primary_key: str,
    ) -> dict[str, Any]:
        """Get one ontology object by type and primary key."""
        return service().get_ontology_object(object_type, primary_key)


    @mcp.tool()
    def get_ontology_neighbors(
        object_type: str,
        primary_key: str,
        link_type: str = "",
    ) -> dict[str, Any]:
        """Traverse incoming and outgoing ontology links for one object."""
        return service().get_ontology_neighbors(object_type, primary_key, link_type)


    @mcp.tool()
    def get_ontology_action_status() -> dict[str, Any]:
        """Return controlled ontology action execution status."""
        return service().get_ontology_action_status()


    @mcp.tool()
    def get_ontology_action_log(limit: int = 100) -> dict[str, Any]:
        """Return the hash-chained ontology action log."""
        return service().get_ontology_action_log(limit)


    @mcp.tool()
    def execute_ontology_action(
        action_type: str,
        object_type: str,
        primary_key: str,
        parameters: dict[str, Any],
        idempotency_key: str,
        expected_version: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Execute an authorized overlay-only ontology action."""
        return service().execute_ontology_action(
            action_type=action_type,
            object_type=object_type,
            primary_key=primary_key,
            parameters=parameters,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            dry_run=dry_run,
        )


    @mcp.tool()
    def rollback_ontology_action(
        action_id: str,
        idempotency_key: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Rollback one ontology action when optimistic concurrency permits."""
        return service().rollback_ontology_action(
            action_id=action_id,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
        )

    return mcp


def _csv_env(name: str, default: tuple[str, ...]) -> list[str]:
    raw = os.getenv(name)
    if raw is None:
        return list(default)
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if not values:
        raise RuntimeError(f"{name} must not be empty when set")
    return values


def transport_security():
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_csv_env(
            "MCP_ALLOWED_HOSTS",
            ("127.0.0.1:*", "localhost:*"),
        ),
        allowed_origins=_csv_env(
            "MCP_ALLOWED_ORIGINS",
            ("http://127.0.0.1:*", "http://localhost:*"),
        ),
    )


def build_http_app():
    """Build the official stateless Streamable HTTP application at /mcp."""
    return build_mcp_server().streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=MAX_REQUEST_BODY_SIZE,
        transport_security=transport_security(),
        host="127.0.0.1",
    )


def serve_mcp() -> None:
    build_mcp_server().run(
        transport="streamable-http",
        host="127.0.0.1",
        port=8000,
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=MAX_REQUEST_BODY_SIZE,
        transport_security=transport_security(),
    )


def main_data_platform(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Canonical Data Platform Standard v1 CLI with controlled ontology actions")
    parser.add_argument(
        "operation",
        choices=[
            "serve-rest",
            "serve-mcp",
            "search_companies",
            "get_company_earnings",
            "get_earnings_history",
            "get_evidence",
            "get_lineage",
            "get_audit_status",
            "get_publication_snapshot",
            "get_data_quality",
            "get_ontology_definition",
            "get_ontology_snapshot",
            "search_ontology_objects",
            "get_ontology_object",
            "get_ontology_neighbors",
            "get_ontology_action_status",
            "get_ontology_action_log",
            "execute_ontology_action",
            "rollback_ontology_action",
        ],
    )
    parser.add_argument("argument", nargs="?", default="")
    args = parser.parse_args(argv)
    if args.operation in {"serve-rest", "serve-mcp"}:
        if args.argument:
            parser.error("server operations do not accept an argument")
        (serve_rest if args.operation == "serve-rest" else serve_mcp)()
        return 0
    print(json.dumps(execute(args.operation, args.argument), ensure_ascii=False, sort_keys=True, indent=2))
    return 0


# === Consolidated section: check_data_platform_standard ===
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))



CONFIG_PATH = ROOT / "config" / "project.json"

EXPECTED_TOOLS = {
    "search_companies",
    "get_company_earnings",
    "get_earnings_history",
    "get_evidence",
    "get_lineage",
    "get_audit_status",
    "get_publication_snapshot",
    "get_data_quality",
    "get_ontology_definition",
    "get_ontology_snapshot",
    "search_ontology_objects",
    "get_ontology_object",
    "get_ontology_neighbors",
    "get_ontology_action_status",
    "get_ontology_action_log",
    "execute_ontology_action",
    "rollback_ontology_action",
}
EXPECTED_DOCS = {
    "docs/data-sources.md",
    "docs/methodology.md",
    "docs/data-quality.md",
    "docs/mcp.md",
    "docs/ontology-runtime.md",
}
ALLOWED_LAYERS = {"raw/bronze", "normalized/silver", "public/gold"}


def canonical_json(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def assert_envelope(record: dict, required_fields: set[str], root: Path) -> None:
    missing = required_fields - set(record)
    assert not missing, f"provenance fields missing: {sorted(missing)}"
    assert record["data_layer"] in ALLOWED_LAYERS
    source_path = record["provenance"]["source_path"]
    source_file = root / source_path
    assert source_file.is_file(), source_path
    actual_hash = hashlib.sha256(source_file.read_bytes()).hexdigest()
    assert record["source_hash"] == actual_hash
    assert record["provenance"]["source_hash"] == actual_hash
    assert record["canonical_id"]



async def check_mcp(protocol_version: str, cases: tuple[tuple[str, dict, dict], ...]) -> None:
    from mcp import Client
    async with Client(build_mcp_server(), raise_exceptions=True) as client:
        assert client.protocol_version == PROTOCOL_VERSION == protocol_version
        assert client.server_capabilities.tools is not None

        listing = await client.list_tools()
        names = {tool.name for tool in listing.tools}
        assert names == EXPECTED_TOOLS, (names, EXPECTED_TOOLS)

        for tool, arguments, expected in cases:
            outcome = await client.call_tool(tool, arguments)
            assert outcome.is_error is False, tool
            assert outcome.structured_content == expected, tool


def main_check_data_platform_standard(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m src.io.api check-data-platform").parse_args(argv)
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))["data_platform_standard"]
    assert config["schema_version"] == "data-platform-standard.v1"
    assert config["protocol_version"] == "2026-07-28"
    assert config["mcp_endpoint"] == "/mcp"
    assert set(config["mcp_tools"]) == EXPECTED_TOOLS
    assert config["security"]["stateless_http"] is True
    assert config["security"]["request_body_limit_bytes"] == 65536
    assert config["security"]["read_only"] is False
    assert config["security"]["canonical_sources_read_only"] is True
    assert config["security"]["write_mode"] == "ontology_overlay_only"
    assert config["rest_api"]["read_only"] is False
    assert set(config["rest_api"]["routes"]) == EXPECTED_TOOLS
    assert config["determinism"]["llm_overwrites_primary_facts"] is False
    assert config["determinism"]["null_is_not_defaulted"] is True
    assert config["determinism"]["fail_closed"] is True

    for relative_path in EXPECTED_DOCS:
        assert (ROOT / relative_path).is_file(), relative_path

    server_source = (ROOT / "src" / "io" / "api.py").read_text(encoding="utf-8")
    assert 'streamable_http_path="/mcp"' in server_source
    assert "stateless_http=True" in server_source
    for tool in EXPECTED_TOOLS:
        assert f"def {tool}(" in server_source

    required_fields = set(config["provenance_required_fields"])
    service = DataPlatformService(ROOT)

    companies_a = service.search_companies("")
    companies_b = service.search_companies("")
    assert canonical_json(companies_a) == canonical_json(companies_b), "search must replay deterministically"
    assert companies_a["records"], "canonical events must expose at least one company"
    assert_envelope(companies_a["records"][0], required_fields, ROOT)

    company_id = companies_a["records"][0]["record"]["company_id"]
    latest = service.get_company_earnings(company_id)
    history = service.get_earnings_history(company_id)
    evidence = service.get_evidence("")
    lineage = service.get_lineage()
    audits = service.get_audit_status()
    publication = service.get_publication_snapshot()
    quality = service.get_data_quality()
    ontology_definition = service.get_ontology_definition()
    ontology_snapshot = service.get_ontology_snapshot()

    for payload in (latest, history, evidence, lineage, audits, publication, quality, ontology_definition, ontology_snapshot):
        for record in payload.get("records", []):
            assert_envelope(record, required_fields, ROOT)

    assert service.get_company_earnings("__missing__")["null_reason"] == "NOT_FOUND"
    missing_history = service.get_earnings_history("__missing__")
    assert missing_history["records"] == []
    assert missing_history["null_reason"] == "NOT_FOUND"

    earnings_mcp_cases = []
    for issuer in (company_id, "__missing__"):
        base = f"/api/data-platform/v1/companies/{issuer}"
        for operation, suffix, expected in (
            ("get_company_earnings", "earnings", service.get_company_earnings(issuer)),
            ("get_earnings_history", "history", service.get_earnings_history(issuer)),
        ):
            assert canonical_json(execute(operation, issuer)) == canonical_json(expected)
            assert canonical_json(dispatch_rest(f"{base}/{suffix}")) == canonical_json(expected)
            earnings_mcp_cases.append((operation, {"company_id": issuer}, expected))

    publication_record = publication["records"][0]
    if not publication_record["record"].get("events"):
        assert publication_record["null_reason"] == "NO_FRESH_PUBLISHABLE_EVENTS"

    assert canonical_json(execute("get_data_quality")) == canonical_json(quality)
    assert canonical_json(dispatch_rest("/api/data-platform/v1/quality")) == canonical_json(quality)
    assert canonical_json(execute("get_ontology_definition")) == canonical_json(ontology_definition)
    assert canonical_json(dispatch_rest("/api/data-platform/v1/ontology")) == canonical_json(ontology_definition)
    assert canonical_json(execute("get_ontology_snapshot")) == canonical_json(ontology_snapshot)
    assert canonical_json(dispatch_rest("/api/data-platform/v1/ontology/snapshot")) == canonical_json(ontology_snapshot)
    ontology_search = service.search_ontology_objects("Issuer", "Micron", 10)
    assert any(row["primary_key"] == "micron" for row in ontology_search["records"])
    search_argument = canonical_json({"object_type": "Issuer", "query": "Micron", "limit": 10})
    assert canonical_json(execute("search_ontology_objects", search_argument)) == canonical_json(ontology_search)
    assert canonical_json(dispatch_rest("/api/data-platform/v1/ontology/objects", "type=Issuer&q=Micron&limit=10")) == canonical_json(ontology_search)

    observation_id = "micron:2026-05-28:revenue:consolidated:actual"
    ontology_object = service.get_ontology_object("Observation", observation_id)
    object_argument = canonical_json({"object_type": "Observation", "primary_key": observation_id})
    assert canonical_json(execute("get_ontology_object", object_argument)) == canonical_json(ontology_object)
    assert canonical_json(dispatch_rest(f"/api/data-platform/v1/ontology/objects/Observation/{observation_id}")) == canonical_json(ontology_object)

    action_status = service.get_ontology_action_status()
    assert action_status["write_mode"] == "overlay_only"
    assert action_status["enabled"] is False
    action_log = service.get_ontology_action_log(limit=10)
    assert action_log["records"] == []

    ontology_neighbors = service.get_ontology_neighbors("Observation", observation_id)
    neighbors_argument = canonical_json({"object_type": "Observation", "primary_key": observation_id})
    assert canonical_json(execute("get_ontology_neighbors", neighbors_argument)) == canonical_json(ontology_neighbors)
    assert canonical_json(dispatch_rest(f"/api/data-platform/v1/ontology/objects/Observation/{observation_id}/neighbors")) == canonical_json(ontology_neighbors)
    assert {"Issuer", "NormalizedConcept", "Source", "Document"} <= {
        row["object_type"] for row in ontology_neighbors["neighbors"]
    }
    assert canonical_json(execute("search_companies", "")) == canonical_json(companies_a)
    assert canonical_json(dispatch_rest("/api/data-platform/v1/companies", "q=")) == canonical_json(companies_a)

    quality_record = quality["records"][0]["record"]
    assert quality_record["fail_closed"] is True
    assert isinstance(quality_record["lineage_artifacts"], list)

    replay_a = service.get_data_quality()
    replay_b = service.get_data_quality()
    assert canonical_json(replay_a) == canonical_json(replay_b), "quality projection must replay deterministically"

    # Reuse the same canonical results already checked through CLI and REST.
    asyncio.run(check_mcp(config["protocol_version"], (
        ("search_companies", {"query": ""}, companies_a),
        *earnings_mcp_cases,
        ("get_data_quality", {}, quality),
        ("get_ontology_snapshot", {}, ontology_snapshot),
        ("search_ontology_objects", {"object_type": "Issuer", "query": "Micron", "limit": 10}, ontology_search),
        ("get_ontology_neighbors", {"object_type": "Observation", "primary_key": observation_id, "link_type": ""}, ontology_neighbors),
        ("get_ontology_action_status", {}, action_status),
        ("get_ontology_action_log", {"limit": 10}, action_log),
    )))

    print(
        json.dumps(
            {
                "status": "PASS",
                "schema_version": config["schema_version"],
                "companies": companies_a["count"],
                "audit_records": audits["count"],
                "mcp_tools": len(EXPECTED_TOOLS),
                "data_quality": quality["status"],
            },
            sort_keys=True,
        )
    )
    return 0


# === Consolidated section: audit_investor2_yahoo_market_cache ===
MARKET_CACHE_STATS_SCHEMA = "investor2.yahoo-market-cache-stats.v1"
EXPECTED_MARKET_SCHEMA = "investor2.market-snapshot.v2"




def _safe_file(root: Path, relative: str) -> Path:
    root_resolved = root.resolve()
    path = (root / relative).resolve()
    if path == root_resolved or root_resolved not in path.parents:
        raise AssertionError(f"manifest path escapes cache root: {relative}")
    return path


def load_and_verify_manifest(
    root: Path,
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> tuple[dict[str, Any], str, int]:
    raw = manifest_path.read_bytes()
    manifest_sha = hashlib.sha256(raw).hexdigest()
    if expected_manifest_sha256 and manifest_sha != expected_manifest_sha256:
        raise AssertionError(
            f"canonical manifest SHA-256 mismatch: expected {expected_manifest_sha256}, got {manifest_sha}"
        )
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise AssertionError("market cache manifest must be a JSON object")
    if manifest.get("schema_version") != EXPECTED_MARKET_SCHEMA:
        raise AssertionError(f"unexpected market cache schema: {manifest.get('schema_version')}")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise AssertionError("market cache manifest has no files")
    for entry in files:
        if not isinstance(entry, dict):
            raise AssertionError("manifest file entry must be an object")
        relative = str(entry.get("path", ""))
        path = _safe_file(root, relative)
        if not path.is_file():
            raise AssertionError(f"readback missing manifest file: {relative}")
        actual_size = path.stat().st_size
        expected_size = int(entry.get("size_bytes", -1))
        if actual_size != expected_size:
            raise AssertionError(f"readback size mismatch for {relative}: {actual_size} != {expected_size}")
        actual_sha = sha256_file(path)
        expected_sha = str(entry.get("sha256", ""))
        if actual_sha != expected_sha:
            raise AssertionError(f"readback SHA-256 mismatch for {relative}: {actual_sha} != {expected_sha}")
    return manifest, manifest_sha, len(raw)


def _ticker_set(frame: _require_pandas().DataFrame, *, context: str) -> set[str]:
    if "Ticker" not in frame.columns:
        raise AssertionError(f"{context} has no Ticker column")
    return {value for value in frame["Ticker"].dropna().astype(str) if value}


def _require_pandas():
    import pandas as pd
    return pd

def compute_stats(
    root: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    manifest_path = root / "manifest.json"
    manifest, manifest_sha, manifest_bytes = load_and_verify_manifest(
        root,
        manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    files: list[dict[str, Any]] = manifest["files"]

    universe_path = root / "universe.parquet"
    benchmark_path = root / "benchmark.parquet"
    if not universe_path.is_file() or not benchmark_path.is_file():
        raise AssertionError("canonical universe.parquet or benchmark.parquet is missing")

    universe = _require_pandas().read_parquet(universe_path)
    requested = _ticker_set(universe, context="universe.parquet")
    declared_ticker_count = int(manifest.get("ticker_count", -1))
    if len(requested) != declared_ticker_count:
        raise AssertionError(
            f"universe ticker count disagrees with manifest: {len(requested)} != {declared_ticker_count}"
        )

    price_entries = sorted(
        (entry for entry in files if str(entry.get("path", "")).startswith("prices/") and str(entry.get("path", "")).endswith(".parquet")),
        key=lambda entry: str(entry["path"]),
    )
    if not price_entries:
        raise AssertionError("manifest has no price parquet shards")

    valid_symbols: set[str] = set()
    price_rows_total = 0
    close_observations_total = 0
    price_min_date: str | None = None
    price_max_date: str | None = None
    per_file: list[dict[str, Any]] = []

    for entry in price_entries:
        relative = str(entry["path"])
        path = _safe_file(root, relative)
        frame = _require_pandas().read_parquet(path)
        symbols = _ticker_set(frame, context=relative)
        valid_symbols.update(symbols)
        rows = len(frame)
        price_rows_total += rows
        close_observations = int(frame["Close"].notna().sum()) if "Close" in frame.columns else 0
        close_observations_total += close_observations
        shard_min: str | None = None
        shard_max: str | None = None
        if "Date" in frame.columns and not frame.empty:
            dates = _require_pandas().to_datetime(frame["Date"], errors="coerce").dropna()
            if not dates.empty:
                shard_min = dates.min().date().isoformat()
                shard_max = dates.max().date().isoformat()
                price_min_date = shard_min if price_min_date is None else min(price_min_date, shard_min)
                price_max_date = shard_max if price_max_date is None else max(price_max_date, shard_max)
        per_file.append(
            {
                "path": relative,
                "size_bytes": path.stat().st_size,
                "rows": rows,
                "symbols": len(symbols),
                "close_observations": close_observations,
                "min_date": shard_min,
                "max_date": shard_max,
            }
        )

    unexpected_symbols = sorted(valid_symbols - requested)
    if unexpected_symbols:
        raise AssertionError(f"price shards contain symbols outside universe: {unexpected_symbols[:10]}")
    missing_symbols = sorted(requested - valid_symbols)

    benchmark = _require_pandas().read_parquet(benchmark_path)
    benchmark_symbols = sorted(_ticker_set(benchmark, context="benchmark.parquet"))
    benchmark_close_observations = int(benchmark["Close"].notna().sum()) if "Close" in benchmark.columns else 0

    actual_data_bytes_total = sum(_safe_file(root, str(entry["path"])).stat().st_size for entry in files)
    declared_data_bytes_total = sum(int(entry["size_bytes"]) for entry in files)
    if actual_data_bytes_total != declared_data_bytes_total:
        raise AssertionError("actual cache bytes disagree with manifest-declared bytes")

    return {
        "schema_version": MARKET_CACHE_STATS_SCHEMA,
        "canonical_manifest_sha256": manifest_sha,
        "canonical_manifest_bytes": manifest_bytes,
        "cache_contract": {
            "source": manifest.get("source"),
            "regions": manifest.get("regions"),
            "start": manifest.get("start"),
            "end_exclusive": manifest.get("end_exclusive"),
            "benchmark": manifest.get("benchmark"),
            "storage_contract": manifest.get("storage_contract"),
        },
        "requested_symbols": len(requested),
        "valid_price_symbols": len(valid_symbols),
        "missing_symbols_count": len(missing_symbols),
        "missing_symbols": missing_symbols,
        "valid_symbol_fraction": len(valid_symbols) / len(requested) if requested else 0.0,
        "price_files_count": len(price_entries),
        "data_files_count": len(files),
        "price_rows_total": price_rows_total,
        "close_observations_total": close_observations_total,
        "price_min_date": price_min_date,
        "price_max_date": price_max_date,
        "benchmark_rows": len(benchmark),
        "benchmark_symbols": benchmark_symbols,
        "benchmark_close_observations": benchmark_close_observations,
        "data_bytes_total": actual_data_bytes_total,
        "cache_bytes_including_manifest": actual_data_bytes_total + manifest_bytes,
        "price_files": per_file,
    }


def audit_market_cache_parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit the immutable investor2 Yahoo market cache readback.")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--expected-manifest-sha256")
    parser.add_argument("--output", type=Path)
    return parser.parse_args(argv)


def main_investor2_audit_market_cache(argv: list[str] | None = None) -> int:
    args = audit_market_cache_parse_args(argv)
    stats = compute_stats(args.root, expected_manifest_sha256=args.expected_manifest_sha256)
    text = json.dumps(stats, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


# === Consolidated section: publish_investor2_yahoo_market_cache ===
MUTATING_SYNC_ACTIONS = {"upload", "download", "delete"}
MARKET_CACHE_CONFIG_SCHEMA = "investor2.yahoo-market-cache-publish.v1"


@dataclass(frozen=True)
class MarketCollectionConfig:
    page_size: int
    batch_size: int
    request_pause_seconds: float
    max_request_attempts: int
    retry_base_seconds: float
    download_timeout_seconds: float

    def manifest_contract(self) -> dict[str, object]:
        return {
            "page_size": self.page_size,
            "batch_size": self.batch_size,
            "request_pause_seconds": self.request_pause_seconds,
            "max_request_attempts": self.max_request_attempts,
            "retry_base_seconds": self.retry_base_seconds,
            "download_timeout_seconds": self.download_timeout_seconds,
            "interval": "1d",
            "auto_adjust": False,
            "actions": True,
            "repair": True,
        }


@dataclass(frozen=True)
class MarketCacheConfig:
    bucket: str
    base_prefix: str
    extensions_prefix: str
    regions: tuple[str, ...]
    start: str
    end_exclusive: str
    benchmark: str
    investor2_repository: str
    investor2_ref: str
    writer_repository: str
    collection: MarketCollectionConfig
    release_month: int
    release_day: int
    evidence_issue: int | None

    @property
    def regions_csv(self) -> str:
        return ",".join(self.regions)


def market_cache_parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Publish immutable investor2 Yahoo market-cache shards from an explicit JSON contract."
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--extension-year", type=int)
    return parser.parse_args(argv)


def _required_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"config field {key!r} must be a non-empty string")
    return value.strip()


def _required_int(payload: dict[str, Any], key: str, *, minimum: int) -> int:
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f"config field {key!r} must be an integer >= {minimum}")
    return value


def _required_number(payload: dict[str, Any], key: str, *, minimum: float, strict: bool = False) -> float:
    value = payload.get(key)
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ValueError(f"config field {key!r} must be numeric")
    number = float(value)
    valid = number > minimum if strict else number >= minimum
    if not valid:
        comparator = ">" if strict else ">="
        raise ValueError(f"config field {key!r} must be {comparator} {minimum}")
    return number


def load_market_cache_config(path: Path) -> MarketCacheConfig:
    payload = project_section(path, "investor2_yahoo_market_cache")
    if not isinstance(payload, dict):
        raise ValueError("market cache config must be a JSON object")
    if payload.get("schema_version") != MARKET_CACHE_CONFIG_SCHEMA:
        raise ValueError(f"market cache config must declare schema_version={MARKET_CACHE_CONFIG_SCHEMA!r}")

    regions_raw = payload.get("regions")
    if not isinstance(regions_raw, list) or not regions_raw:
        raise ValueError("config field 'regions' must be a non-empty array")
    regions = tuple(str(value).strip().lower() for value in regions_raw if str(value).strip())
    if len(regions) != len(regions_raw):
        raise ValueError("config field 'regions' must contain only non-empty strings")
    if "all" in regions:
        raise ValueError("region aliases are not allowed; enumerate region codes explicitly")
    if len(regions) != len(set(regions)):
        raise ValueError("config field 'regions' must not contain duplicates")

    collection_raw = payload.get("collection")
    if not isinstance(collection_raw, dict):
        raise ValueError("config field 'collection' must be an object")
    collection = MarketCollectionConfig(
        page_size=_required_int(collection_raw, "page_size", minimum=1),
        batch_size=_required_int(collection_raw, "batch_size", minimum=1),
        request_pause_seconds=_required_number(collection_raw, "request_pause_seconds", minimum=0.0),
        max_request_attempts=_required_int(collection_raw, "max_request_attempts", minimum=1),
        retry_base_seconds=_required_number(collection_raw, "retry_base_seconds", minimum=0.0),
        download_timeout_seconds=_required_number(
            collection_raw,
            "download_timeout_seconds",
            minimum=0.0,
            strict=True,
        ),
    )

    release = payload.get("annual_release")
    if not isinstance(release, dict):
        raise ValueError("config field 'annual_release' must be an object")
    month = _required_int(release, "month", minimum=1)
    day = _required_int(release, "day", minimum=1)
    if month > 12:
        raise ValueError("annual_release.month must be <= 12")
    if day > 31:
        raise ValueError("annual_release.day must be <= 31")

    evidence_issue_raw = payload.get("evidence_issue")
    if evidence_issue_raw is not None and (
        not isinstance(evidence_issue_raw, int) or isinstance(evidence_issue_raw, bool) or evidence_issue_raw < 1
    ):
        raise ValueError("evidence_issue must be null or a positive integer")

    config = MarketCacheConfig(
        bucket=_required_string(payload, "bucket"),
        base_prefix=_required_string(payload, "base_prefix").strip("/"),
        extensions_prefix=_required_string(payload, "extensions_prefix").strip("/"),
        regions=regions,
        start=_required_string(payload, "start"),
        end_exclusive=_required_string(payload, "end_exclusive"),
        benchmark=_required_string(payload, "benchmark"),
        investor2_repository=_required_string(payload, "investor2_repository"),
        investor2_ref=_required_string(payload, "investor2_ref"),
        writer_repository=_required_string(payload, "writer_repository"),
        collection=collection,
        release_month=month,
        release_day=day,
        evidence_issue=evidence_issue_raw,
    )
    if datetime.fromisoformat(config.start) >= datetime.fromisoformat(config.end_exclusive):
        raise ValueError("config start must be earlier than end_exclusive")
    return config


def latest_safe_completed_year(
    *,
    release_month: int,
    release_day: int,
    now: datetime | None = None,
) -> int:
    current = now or datetime.now(UTC)
    previous_year = current.year - 1
    if (current.month, current.day) < (release_month, release_day):
        return previous_year - 1
    return previous_year


def annual_prefix(extensions_prefix: str, year: int) -> str:
    if year < 1 or year > 9998:
        raise ValueError(f"unsupported calendar year: {year}")
    return f"{extensions_prefix.rstrip('/')}/{year}"


def run(command: list[str], *, cwd: Path | None = None, capture: bool = False) -> str:
    print("+", " ".join(command), flush=True)
    result = subprocess.run(command, cwd=cwd, check=True, text=True, capture_output=capture)
    return result.stdout.strip() if capture else ""




def load_manifest(path: Path) -> dict[str, Any]:
    payload = project_section(path, "investor2_yahoo_market_cache")
    if not isinstance(payload, dict):
        raise AssertionError("market cache manifest must be a JSON object")
    return payload


def parse_sync_changes(plan: str) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for raw in plan.splitlines():
        if not raw.strip():
            continue
        item = json.loads(raw)
        if not isinstance(item, dict):
            raise AssertionError("hf sync plan rows must be JSON objects")
        if item.get("action") in MUTATING_SYNC_ACTIONS:
            changes.append(item)
    return changes


def assert_converged_sync_plan(plan: str) -> None:
    changes = parse_sync_changes(plan)
    if changes:
        raise AssertionError(f"remote market cache is not converged after sync: {changes[:5]}")


def validate_collection_contract(
    manifest: dict[str, Any],
    *,
    config: MarketCacheConfig,
    required: bool,
) -> None:
    observed = manifest.get("collection_contract")
    if observed is None and not required:
        return
    if not isinstance(observed, dict):
        raise AssertionError("missing collection_contract")
    expected = config.collection.manifest_contract()
    if observed != expected:
        raise AssertionError(f"market snapshot collection contract mismatch: expected={expected} observed={observed}")


def validate_contract_fields(
    manifest: dict[str, Any],
    *,
    config: MarketCacheConfig,
    prefix: str,
    start: str,
    end: str,
    require_collection_contract: bool = False,
) -> None:
    if manifest.get("schema_version") != "investor2.market-snapshot.v2":
        raise AssertionError("unexpected market snapshot schema")
    if manifest.get("source") != "Yahoo Finance via yfinance":
        raise AssertionError("unexpected market snapshot source")
    if manifest.get("immutable") is not True:
        raise AssertionError("market snapshot must be immutable")
    if manifest.get("regions") != list(config.regions):
        raise AssertionError("market snapshot region contract mismatch")
    if manifest.get("start") != start or manifest.get("end_exclusive") != end:
        raise AssertionError("market snapshot date contract mismatch")
    if manifest.get("benchmark") != config.benchmark:
        raise AssertionError("market snapshot benchmark contract mismatch")

    storage = manifest.get("storage_contract")
    if not isinstance(storage, dict):
        raise AssertionError("missing storage_contract")
    if storage.get("writer_repository") != config.writer_repository:
        raise AssertionError("writer authority mismatch")
    if storage.get("bucket") != config.bucket or storage.get("prefix") != prefix:
        raise AssertionError("bucket contract mismatch")
    validate_collection_contract(manifest, config=config, required=require_collection_contract)


def validate_manifest(
    manifest: dict[str, Any],
    root: Path,
    *,
    config: MarketCacheConfig,
    prefix: str,
    start: str,
    end: str,
    require_collection_contract: bool = True,
) -> None:
    validate_contract_fields(
        manifest,
        config=config,
        prefix=prefix,
        start=start,
        end=end,
        require_collection_contract=require_collection_contract,
    )
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise AssertionError("snapshot manifest has no files")
    for entry in files:
        if not isinstance(entry, dict):
            raise AssertionError("snapshot file entry must be an object")
        relative = str(entry.get("path", ""))
        path = (root / relative).resolve()
        if root.resolve() not in path.parents:
            raise AssertionError(f"snapshot file escapes root: {relative}")
        if not path.is_file():
            raise AssertionError(f"missing snapshot file: {relative}")
        if path.stat().st_size != int(entry.get("size_bytes", -1)):
            raise AssertionError(f"size mismatch: {relative}")
        if sha256_file(path) != str(entry.get("sha256", "")):
            raise AssertionError(f"SHA-256 mismatch: {relative}")


def validate_extension_contract(
    manifest: dict[str, Any],
    *,
    config: MarketCacheConfig,
    year: int,
    prefix: str,
    require_collection_contract: bool = False,
) -> None:
    start = f"{year:04d}-01-01"
    end = f"{year + 1:04d}-01-01"
    validate_contract_fields(
        manifest,
        config=config,
        prefix=prefix,
        start=start,
        end=end,
        require_collection_contract=require_collection_contract,
    )
    extension = manifest.get("extension_contract")
    if not isinstance(extension, dict):
        raise AssertionError("missing extension_contract")
    if extension.get("calendar_year") != year:
        raise AssertionError("extension calendar_year mismatch")
    if extension.get("base_prefix") != config.base_prefix:
        raise AssertionError("extension base_prefix mismatch")
    if extension.get("append_only") is not True:
        raise AssertionError("extension must be append-only")


def verify_readback(manifest: dict[str, Any], readback_root: Path) -> None:
    for entry in manifest["files"]:
        relative = str(entry["path"])
        path = readback_root / relative
        if not path.is_file():
            raise AssertionError(f"remote readback missing: {relative}")
        if path.stat().st_size != int(entry["size_bytes"]):
            raise AssertionError(f"remote size mismatch: {relative}")
        if sha256_file(path) != str(entry["sha256"]):
            raise AssertionError(f"remote SHA-256 mismatch: {relative}")


def remote_manifest(bucket: str, prefix: str, destination: Path) -> bool:
    remote = f"hf://buckets/{bucket}/{prefix}/manifest.json"
    result = subprocess.run(
        ["hf", "buckets", "cp", remote, str(destination)],
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def clone_investor2(destination: Path, *, repository: str, ref: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
        }
    )
    subprocess.run(
        ["git", "clone", "--filter=blob:none", "--no-checkout", repository, str(destination)],
        check=True,
        env=env,
    )
    subprocess.run(["git", "-C", str(destination), "fetch", "--depth=1", "origin", ref], check=True, env=env)
    revision = run(["git", "-C", str(destination), "rev-parse", "FETCH_HEAD"], capture=True)
    if len(revision) != 40:
        raise AssertionError(f"invalid investor2 revision: {revision}")
    subprocess.run(["git", "-C", str(destination), "checkout", "--detach", revision], check=True, env=env)
    return revision


def publish_snapshot(root: Path, manifest: dict[str, Any], *, bucket: str, prefix: str) -> None:
    manifest_path = root / "manifest.json"
    staged_manifest = root.parent / "manifest.json"
    shutil.move(manifest_path, staged_manifest)
    remote_root = f"hf://buckets/{bucket}/{prefix}"
    try:
        run(["hf", "buckets", "sync", str(root), remote_root, "--delete", "--dry-run"])
        run(["hf", "buckets", "sync", str(root), remote_root, "--delete"])
        post_plan = run(
            ["hf", "buckets", "sync", str(root), remote_root, "--delete", "--ignore-times", "--dry-run"],
            capture=True,
        )
        assert_converged_sync_plan(post_plan)

        readback = root.parent / "readback"
        run(["hf", "buckets", "sync", remote_root, str(readback)])
        verify_readback(manifest, readback)

        remote_manifest_path = f"{remote_root}/manifest.json"
        run(["hf", "buckets", "cp", str(staged_manifest), remote_manifest_path])
        manifest_readback = root.parent / "manifest-readback.json"
        run(["hf", "buckets", "cp", remote_manifest_path, str(manifest_readback)])
        if sha256_file(staged_manifest) != sha256_file(manifest_readback):
            raise AssertionError("remote manifest SHA-256 mismatch")
    finally:
        if staged_manifest.exists() and not manifest_path.exists():
            shutil.move(staged_manifest, manifest_path)


def _provenance(revision: str, config: MarketCacheConfig) -> dict[str, str]:
    return {
        "repository": config.investor2_repository,
        "ref": config.investor2_ref,
        "revision": revision,
        "publisher_repository": config.writer_repository,
        "publisher_revision": os.environ.get("GITHUB_SHA", "local"),
        "publisher_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "publisher_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "local"),
    }


def build_snapshot(
    temp_dir: Path,
    *,
    config: MarketCacheConfig,
    prefix: str,
    start: str,
    end: str,
    extension_year: int | None = None,
) -> tuple[Path, dict[str, Any], str]:
    investor2 = temp_dir / "investor2"
    revision = clone_investor2(
        investor2,
        repository=config.investor2_repository,
        ref=config.investor2_ref,
    )
    output = temp_dir / "snapshot"
    collection = config.collection
    run(
        [
            sys.executable,
            str(investor2 / "scripts/alphazerobeta_build_market_snapshot.py"),
            "--output-dir",
            str(output),
            "--regions",
            config.regions_csv,
            "--start",
            start,
            "--end",
            end,
            "--benchmark",
            config.benchmark,
            "--storage-prefix",
            prefix,
            "--storage-bucket",
            config.bucket,
            "--writer-repository",
            config.writer_repository,
            "--page-size",
            str(collection.page_size),
            "--batch-size",
            str(collection.batch_size),
            "--request-pause",
            str(collection.request_pause_seconds),
            "--max-request-attempts",
            str(collection.max_request_attempts),
            "--retry-base-seconds",
            str(collection.retry_base_seconds),
            "--download-timeout",
            str(collection.download_timeout_seconds),
        ],
        cwd=investor2,
    )
    manifest_path = output / "manifest.json"
    manifest = load_manifest(manifest_path)
    manifest["provenance"] = _provenance(revision, config)
    if extension_year is not None:
        manifest["extension_contract"] = {
            "calendar_year": extension_year,
            "base_prefix": config.base_prefix,
            "append_only": True,
        }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    validate_manifest(
        manifest,
        output,
        config=config,
        prefix=prefix,
        start=start,
        end=end,
        require_collection_contract=True,
    )
    if extension_year is not None:
        validate_extension_contract(
            manifest,
            config=config,
            year=extension_year,
            prefix=prefix,
            require_collection_contract=True,
        )
    return output, manifest, revision


def publish_base(config: MarketCacheConfig) -> None:
    with tempfile.TemporaryDirectory(prefix="investor2-yahoo-market-cache-base-") as temp_dir_raw:
        temp_dir = Path(temp_dir_raw)
        existing = temp_dir / "existing-manifest.json"
        if remote_manifest(config.bucket, config.base_prefix, existing):
            manifest = load_manifest(existing)
            validate_contract_fields(
                manifest,
                config=config,
                prefix=config.base_prefix,
                start=config.start,
                end=config.end_exclusive,
                require_collection_contract=False,
            )
            files = manifest.get("files")
            if not isinstance(files, list) or not files:
                raise AssertionError("existing remote market cache manifest has no files")
            print("YAHOO_MARKET_CACHE_RESULT=SKIP_ALREADY_PUBLISHED")
            print(f"YAHOO_MARKET_CACHE_TICKERS={manifest.get('ticker_count')}")
            print(f"YAHOO_MARKET_CACHE_FILES={len(files)}")
            print(f"YAHOO_MARKET_CACHE_PREFIX={config.base_prefix}")
            return

        output, manifest, revision = build_snapshot(
            temp_dir,
            config=config,
            prefix=config.base_prefix,
            start=config.start,
            end=config.end_exclusive,
        )
        publish_snapshot(output, manifest, bucket=config.bucket, prefix=config.base_prefix)
        print("YAHOO_MARKET_CACHE_RESULT=PUBLISHED")
        print(f"YAHOO_MARKET_CACHE_SOURCE_REVISION={revision}")
        print(f"YAHOO_MARKET_CACHE_TICKERS={manifest['ticker_count']}")
        print(f"YAHOO_MARKET_CACHE_FILES={len(manifest['files'])}")
        print(f"YAHOO_MARKET_CACHE_PREFIX={config.base_prefix}")


def publish_extension(config: MarketCacheConfig, year: int) -> None:
    prefix = annual_prefix(config.extensions_prefix, year)
    start = f"{year:04d}-01-01"
    end = f"{year + 1:04d}-01-01"
    with tempfile.TemporaryDirectory(prefix=f"investor2-yahoo-market-cache-{year}-") as temp_dir_raw:
        temp_dir = Path(temp_dir_raw)
        existing = temp_dir / "existing-manifest.json"
        if remote_manifest(config.bucket, prefix, existing):
            manifest = load_manifest(existing)
            validate_extension_contract(
                manifest,
                config=config,
                year=year,
                prefix=prefix,
                require_collection_contract=False,
            )
            files = manifest.get("files")
            if not isinstance(files, list) or not files:
                raise AssertionError("existing yearly extension manifest has no files")
            print("YAHOO_MARKET_CACHE_EXTENSION_RESULT=SKIP_ALREADY_PUBLISHED")
            print(f"YAHOO_MARKET_CACHE_EXTENSION_YEAR={year}")
            print(f"YAHOO_MARKET_CACHE_EXTENSION_FILES={len(files)}")
            print(f"YAHOO_MARKET_CACHE_EXTENSION_PREFIX={prefix}")
            return

        output, manifest, revision = build_snapshot(
            temp_dir,
            config=config,
            prefix=prefix,
            start=start,
            end=end,
            extension_year=year,
        )
        publish_snapshot(output, manifest, bucket=config.bucket, prefix=prefix)
        print("YAHOO_MARKET_CACHE_EXTENSION_RESULT=PUBLISHED")
        print(f"YAHOO_MARKET_CACHE_EXTENSION_YEAR={year}")
        print(f"YAHOO_MARKET_CACHE_EXTENSION_SOURCE_REVISION={revision}")
        print(f"YAHOO_MARKET_CACHE_EXTENSION_TICKERS={manifest['ticker_count']}")
        print(f"YAHOO_MARKET_CACHE_EXTENSION_FILES={len(manifest['files'])}")
        print(f"YAHOO_MARKET_CACHE_EXTENSION_PREFIX={prefix}")


def run_post_publishers(config_path: Path) -> None:
    payload = project_section(config_path, "investor2_yahoo_market_cache")
    raw = payload.get("post_publishers", [])
    if not isinstance(raw, list):
        raise ValueError("post_publishers must be an array")
    repo_root = ROOT
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"post_publishers[{index}] must be an object")
        script_raw = item.get("script")
        config_raw = item.get("config")
        if not isinstance(script_raw, str) or not script_raw.strip():
            raise ValueError(f"post_publishers[{index}].script must be a non-empty string")
        if not isinstance(config_raw, str) or not config_raw.strip():
            raise ValueError(f"post_publishers[{index}].config must be a non-empty string")
        script = (repo_root / script_raw).resolve()
        child_config = (repo_root / config_raw).resolve()
        if repo_root not in script.parents or script.suffix != ".py" or not script.is_file():
            raise ValueError(f"post publisher script must be a repository Python file: {script_raw}")
        if repo_root not in child_config.parents or child_config.suffix != ".json" or not child_config.is_file():
            raise ValueError(f"post publisher config must be a repository JSON file: {config_raw}")
        print(f"YAHOO_POST_PUBLISHER_START={script.relative_to(repo_root).as_posix()}")
        subcommand = item.get("subcommand")
        module = ".".join(script.relative_to(repo_root).with_suffix("").parts)
        cmd = [sys.executable, "-m", module]
        if isinstance(subcommand, str) and subcommand.strip():
            cmd.append(subcommand.strip())
        cmd.extend(["--config", str(child_config)])
        run(cmd, cwd=repo_root)
        print(f"YAHOO_POST_PUBLISHER_RESULT=PASS:{script.relative_to(repo_root).as_posix()}")


def main_investor2_publish_market_cache(argv: list[str] | None = None) -> int:
    args = market_cache_parse_args(argv)
    config = load_market_cache_config(args.config)
    safe_year = latest_safe_completed_year(
        release_month=config.release_month,
        release_day=config.release_day,
    )
    extension_year = safe_year if args.extension_year is None else args.extension_year
    if extension_year > safe_year:
        raise AssertionError(
            f"refusing to freeze incomplete calendar year {extension_year}; latest safe year is {safe_year}"
        )

    publish_base(config)
    publish_extension(config, extension_year)
    run_post_publishers(args.config)
    return 0


# === Consolidated section: publish_investor2_jquants_private ===
CONTENTS_API = "https://api.github.com/repos/KAFKA2306/investor2/contents/data/market_snapshots"
BARS_ENDPOINT = "https://api.jquants.com/v2/equities/bars/daily"
TERMS_URL = "https://jpx-jquants.com/"
USER_AGENT = "KAFKA2306 investor2 private J-Quants collector"


def number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(str(value).replace(",", "").strip())
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def first_number(record: Mapping[str, Any], *names: str) -> float | None:
    for name in names:
        value = number(record.get(name))
        if value is not None:
            return value
    return None


def normalize_bar(record: Mapping[str, Any]) -> dict[str, Any] | None:
    day = str(record.get("Date") or "").strip()
    code = str(record.get("Code") or "").strip()
    close = first_number(record, "AdjC", "C", "AdjustmentClose", "Close")
    if not day or not code or close is None:
        return None
    return {
        "date": day,
        "code": code,
        "open": first_number(record, "AdjO", "O", "AdjustmentOpen", "Open"),
        "high": first_number(record, "AdjH", "H", "AdjustmentHigh", "High"),
        "low": first_number(record, "AdjL", "L", "AdjustmentLow", "Low"),
        "close": close,
        "volume": first_number(record, "AdjVo", "Vo", "AdjustmentVolume", "Volume"),
    }


def analyze_bars(bars: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    ordered = sorted(bars, key=lambda row: str(row["date"]))
    closes = [float(row["close"]) for row in ordered]
    if not closes:
        raise ValueError("empty bar series")
    log_returns = [
        math.log(current / previous)
        for previous, current in zip(closes, closes[1:])
        if previous > 0 and current > 0
    ]
    peak = closes[0]
    max_drawdown = 0.0
    for close in closes:
        peak = max(peak, close)
        if peak > 0:
            max_drawdown = min(max_drawdown, close / peak - 1)

    def trailing(n: int) -> float | None:
        if len(closes) <= n or closes[-(n + 1)] <= 0:
            return None
        return (closes[-1] / closes[-(n + 1)] - 1) * 100

    volatility = None
    if len(log_returns) >= 2:
        volatility = statistics.stdev(log_returns) * math.sqrt(252) * 100
    return {
        "row_count": len(ordered),
        "first_date": str(ordered[0]["date"]),
        "last_date": str(ordered[-1]["date"]),
        "first_adjusted_close": closes[0],
        "last_adjusted_close": closes[-1],
        "period_return_pct": (closes[-1] / closes[0] - 1) * 100 if closes[0] > 0 else None,
        "return_63_observations_pct": trailing(63),
        "return_252_observations_pct": trailing(252),
        "return_504_observations_pct": trailing(504),
        "annualized_volatility_pct": volatility,
        "max_drawdown_pct": max_drawdown * 100,
    }


class Pacer:
    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.last: float | None = None

    def wait(self) -> None:
        if self.last is not None:
            remaining = self.interval - (time.monotonic() - self.last)
            if remaining > 0:
                time.sleep(remaining)
        self.last = time.monotonic()


def get_json(url: str, *, headers: dict[str, str] | None = None) -> Any:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        return json.loads(response.read().decode("utf-8"))


def latest_snapshot() -> tuple[dict[str, Any], str]:
    entries = get_json(CONTENTS_API)
    if not isinstance(entries, list):
        raise ValueError("investor2 snapshot listing is not an array")
    candidates = sorted(
        [
            item for item in entries
            if isinstance(item, dict)
            and str(item.get("name", "")).startswith("edinet_top10_filing_marketcap_")
            and str(item.get("name", "")).endswith(".json")
            and item.get("download_url") and item.get("html_url")
        ],
        key=lambda item: str(item["name"]),
    )
    if not candidates:
        raise ValueError("no EDINET top-10 snapshot in investor2")
    selected = candidates[-1]
    payload = get_json(str(selected["download_url"]))
    if not isinstance(payload, dict):
        raise ValueError("investor2 snapshot is not an object")
    return payload, str(selected["html_url"])


def jquants_page(
    *, api_key: str, params: dict[str, Any], pacer: Pacer, attempts: int = 5
) -> tuple[dict[str, Any], str]:
    target = f"{BARS_ENDPOINT}?{urllib.parse.urlencode(params)}"
    for attempt in range(attempts):
        pacer.wait()
        try:
            request = urllib.request.Request(
                target,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json", "x-api-key": api_key},
            )
            with urllib.request.urlopen(request, timeout=45) as response:
                payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("J-Quants response is not an object")
                return payload, response.geturl()
        except urllib.error.HTTPError as exc:
            if exc.code not in {429, 500, 502, 503, 504} or attempt + 1 >= attempts:
                raise
            retry_after = exc.headers.get("Retry-After")
            time.sleep(float(retry_after) if retry_after and retry_after.isdigit() else 15 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError):
            if attempt + 1 >= attempts:
                raise
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("unreachable retry state")


def fetch_bars(code: str, *, api_key: str, start: date, end: date, pacer: Pacer) -> tuple[list[dict[str, Any]], list[str]]:
    params: dict[str, Any] = {"code": code, "from": start.isoformat(), "to": end.isoformat()}
    bars: list[dict[str, Any]] = []
    urls: list[str] = []
    seen: set[str] = set()
    while True:
        payload, response_url = jquants_page(api_key=api_key, params=params, pacer=pacer)
        urls.append(response_url)
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise ValueError(f"J-Quants {code} response has no data array")
        bars.extend(
            bar for row in rows if isinstance(row, dict) and (bar := normalize_bar(row)) is not None
        )
        key = str(payload.get("pagination_key") or "")
        if not key:
            break
        if key in seen:
            raise ValueError(f"repeated pagination key for {code}")
        seen.add(key)
        params["pagination_key"] = key
    unique = {(bar["date"], bar["code"]): bar for bar in bars}
    return sorted(unique.values(), key=lambda row: (row["date"], row["code"])), urls


def build_dataset(*, lookback_days: int, interval: float) -> dict[str, Any]:
    api_key = os.environ.get("JQUANTS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("JQUANTS_API_KEY is required; fail-closed")
    snapshot, snapshot_url = latest_snapshot()
    records = snapshot.get("records")
    if not isinstance(records, list) or len(records) != 10:
        raise ValueError("EDINET universe must contain exactly 10 records")
    universe: list[tuple[str, str, str]] = []
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("non-object universe record")
        code = str(row.get("secCode") or "").strip()
        edinet_code = str(row.get("edinetCode") or "").strip()
        name = str(row.get("name") or "").strip()
        if len(code) != 5 or not code.isdigit() or not edinet_code or not name:
            raise ValueError(f"invalid universe record: {row}")
        universe.append((code, edinet_code, name))
    if len({item[0] for item in universe}) != 10:
        raise ValueError("duplicate security codes")

    end = date.today()
    start = end - timedelta(days=lookback_days)
    pacer = Pacer(interval)
    series: list[dict[str, Any]] = []
    for code, edinet_code, name in universe:
        bars, urls = fetch_bars(code, api_key=api_key, start=start, end=end, pacer=pacer)
        if not bars:
            raise ValueError(f"no J-Quants bars for {code} {name}")
        series.append({
            "security_code": code,
            "edinet_code": edinet_code,
            "name": name,
            "analysis": analyze_bars(bars),
            "bars": bars,
            "response_url_sha256": [content_hash(url) for url in urls],
        })

    payload: dict[str, Any] = {
        "schema_version": "investor2.jquants-private-bars.v1",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "visibility_contract": {
            "storage": "private_only",
            "redistribution": "prohibited",
            "public_git_storage": False,
            "source_terms_url": TERMS_URL,
        },
        "source": {
            "provider": "J-Quants API V2",
            "endpoint": BARS_ENDPOINT,
            "requested_from": start.isoformat(),
            "requested_to": end.isoformat(),
            "authentication": "GitHub Actions secret only",
        },
        "universe": {
            "provider": "EDINET DB MCP via KAFKA2306/investor2",
            "snapshot_url": snapshot_url,
            "snapshot_schema_version": snapshot.get("schema_version"),
            "snapshot_observed_at": snapshot.get("observed_at"),
            "company_count": len(series),
        },
        "record_count": sum(len(item["bars"]) for item in series),
        "series": series,
    }
    payload["series_sha256"] = content_hash(series)
    return payload


def main_investor2_jquants_private(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--lookback-days", type=int, default=730)
    parser.add_argument("--minimum-interval-seconds", type=float, default=13.0)
    args = parser.parse_args(argv)
    if args.lookback_days < 30 or args.minimum_interval_seconds < 0:
        raise SystemExit("invalid collection bounds")
    payload = build_dataset(lookback_days=args.lookback_days, interval=args.minimum_interval_seconds)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({
        "result": "PASS",
        "company_count": payload["universe"]["company_count"],
        "record_count": payload["record_count"],
        "series_sha256": payload["series_sha256"],
    }, ensure_ascii=False))
    return 0


# === Consolidated section: publish_investor2_session_state_research ===
SESSION_STATE_CONFIG_SCHEMA = "investor2.session-state-phase-a-publish.v1"
EVIDENCE_SCHEMA = "investor2.session-state-phase-a-evidence.v1"
OOS_SCHEMA = "investor2.session-state-oos.v2"
UNRESOLVED_CLAIM_STATUSES = {
    "NOT_REPRODUCIBLE_FROM_PUBLISHED_SPEC",
    "NOT_REPRODUCED",
    "REPRODUCED",
}


@dataclass(frozen=True)
class CollectionConfig:
    batch_size: int
    request_pause_seconds: float
    download_timeout_seconds: float


@dataclass(frozen=True)
class AnalysisConfig:
    start: str
    end: str
    train_start: str
    test_start: str
    adjustment: str
    primary_half_life: int
    sensitivity_half_lives: tuple[int, ...]
    min_periods: int
    trading_days: int
    costs_bps_per_side: tuple[float, ...]
    primary_cost_bps_per_side: float
    stress_cost_bps_per_side: float
    one_way_turnover_per_asset_day: float
    minimum_ic: float
    minimum_mse_improvement: float
    minimum_positive_ic_tickers: int
    minimum_primary_ann_return: float
    minimum_primary_sharpe: float
    minimum_stress_ann_return: float
    minimum_stress_sharpe: float
    raw_robustness: bool
    recent_descriptive_start: str

    @property
    def all_half_lives(self) -> tuple[int, ...]:
        return (self.primary_half_life, *self.sensitivity_half_lives)


@dataclass(frozen=True)
class ClaimAnalog:
    claim: str
    ticker: str


@dataclass(frozen=True)
class ClaimAuditConfig:
    unresolved_claims: tuple[str, ...]
    descriptive_analogs: tuple[ClaimAnalog, ...]
    unresolved_status: str


@dataclass(frozen=True)
class EvidenceTarget:
    repository: str
    issue: int


@dataclass(frozen=True)
class ResearchConfig:
    bucket: str
    snapshot_prefix: str
    evidence_prefix: str
    region: str
    tickers: tuple[str, ...]
    benchmark: str
    start: str
    end_exclusive: str
    investor2_repository: str
    investor2_ref: str
    writer_repository: str
    future_phase_status: str
    evidence_target: EvidenceTarget
    collection: CollectionConfig
    analysis: AnalysisConfig
    claim_audit: ClaimAuditConfig

    @property
    def tickers_csv(self) -> str:
        return ",".join(self.tickers)


def session_state_parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Publish one immutable explicit-universe session-state research package."
    )
    parser.add_argument("--config", required=True, type=Path)
    return parser.parse_args(argv)


def _string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"config field {key!r} must be a non-empty string")
    return value.strip()


def _int(payload: dict[str, Any], key: str, *, minimum: int = 1) -> int:
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f"config field {key!r} must be an integer >= {minimum}")
    return value


def _number(payload: dict[str, Any], key: str, *, minimum: float | None = None, strict: bool = False) -> float:
    value = payload.get(key)
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ValueError(f"config field {key!r} must be numeric")
    result = float(value)
    if minimum is not None:
        invalid = result <= minimum if strict else result < minimum
        if invalid:
            operator = ">" if strict else ">="
            raise ValueError(f"config field {key!r} must be {operator} {minimum}")
    return result


def _iso_date(value: str, label: str) -> str:
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be YYYY-MM-DD") from exc
    return value


def _object(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"config field {key!r} must be an object")
    return value


def _string_tuple(raw: object, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{label} must be a non-empty array")
    values = tuple(str(value).strip() for value in raw)
    if any(not value for value in values) or len(values) != len(set(values)):
        raise ValueError(f"{label} must contain unique non-empty strings")
    return values


def load_session_state_config(path: Path) -> ResearchConfig:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != SESSION_STATE_CONFIG_SCHEMA:
        raise ValueError(f"config must declare schema_version={SESSION_STATE_CONFIG_SCHEMA!r}")

    tickers = tuple(value.upper() for value in _string_tuple(payload.get("tickers"), "tickers"))
    if len(tickers) != len(set(tickers)):
        raise ValueError("tickers must be unique after normalization")

    collection_raw = _object(payload, "collection")
    analysis_raw = _object(payload, "analysis")
    target_raw = _object(payload, "evidence_target")
    claim_raw = _object(payload, "claim_audit")

    sensitivity_raw = analysis_raw.get("sensitivity_half_lives")
    if not isinstance(sensitivity_raw, list):
        raise ValueError("sensitivity_half_lives must be an array")
    sensitivity = tuple(int(value) for value in sensitivity_raw)
    if any(value <= 0 for value in sensitivity) or len(sensitivity) != len(set(sensitivity)):
        raise ValueError("sensitivity_half_lives must contain unique positive integers")

    costs_raw = analysis_raw.get("costs_bps_per_side")
    if not isinstance(costs_raw, list) or not costs_raw:
        raise ValueError("costs_bps_per_side must be a non-empty array")
    costs = tuple(float(value) for value in costs_raw)
    if any(value < 0 for value in costs) or len(costs) != len(set(costs)):
        raise ValueError("costs_bps_per_side must contain unique non-negative values")

    adjustment = _string(analysis_raw, "adjustment")
    if adjustment not in {"adjusted", "raw"}:
        raise ValueError("analysis.adjustment must be adjusted or raw")
    raw_robustness = analysis_raw.get("raw_robustness")
    if not isinstance(raw_robustness, bool):
        raise ValueError("analysis.raw_robustness must be boolean")

    analogs_raw = claim_raw.get("descriptive_analogs")
    if not isinstance(analogs_raw, list):
        raise ValueError("claim_audit.descriptive_analogs must be an array")
    analogs: list[ClaimAnalog] = []
    for item in analogs_raw:
        if not isinstance(item, dict):
            raise ValueError("claim_audit.descriptive_analogs entries must be objects")
        analogs.append(ClaimAnalog(claim=_string(item, "claim"), ticker=_string(item, "ticker").upper()))
    if len({item.claim for item in analogs}) != len(analogs):
        raise ValueError("claim_audit descriptive claim names must be unique")

    unresolved_claims_raw = claim_raw.get("unresolved_claims")
    unresolved_claims = (
        tuple()
        if unresolved_claims_raw == []
        else _string_tuple(unresolved_claims_raw, "claim_audit.unresolved_claims")
    )
    unresolved_status = _string(claim_raw, "unresolved_status")
    if unresolved_status not in UNRESOLVED_CLAIM_STATUSES:
        raise ValueError("unsupported claim_audit.unresolved_status")

    future_status = _string(payload, "future_phase_status")
    if future_status not in {"PENDING_FUTURE_DATA", "READY_FOR_POST_LAUNCH", "COMPLETE"}:
        raise ValueError("unsupported future_phase_status")

    analysis = AnalysisConfig(
        start=_iso_date(_string(analysis_raw, "start"), "analysis.start"),
        end=_iso_date(_string(analysis_raw, "end"), "analysis.end"),
        train_start=_iso_date(_string(analysis_raw, "train_start"), "analysis.train_start"),
        test_start=_iso_date(_string(analysis_raw, "test_start"), "analysis.test_start"),
        adjustment=adjustment,
        primary_half_life=_int(analysis_raw, "primary_half_life"),
        sensitivity_half_lives=sensitivity,
        min_periods=_int(analysis_raw, "min_periods", minimum=2),
        trading_days=_int(analysis_raw, "trading_days"),
        costs_bps_per_side=costs,
        primary_cost_bps_per_side=_number(analysis_raw, "primary_cost_bps_per_side", minimum=0.0),
        stress_cost_bps_per_side=_number(analysis_raw, "stress_cost_bps_per_side", minimum=0.0),
        one_way_turnover_per_asset_day=_number(
            analysis_raw, "one_way_turnover_per_asset_day", minimum=0.0
        ),
        minimum_ic=_number(analysis_raw, "minimum_ic"),
        minimum_mse_improvement=_number(analysis_raw, "minimum_mse_improvement"),
        minimum_positive_ic_tickers=_int(analysis_raw, "minimum_positive_ic_tickers", minimum=0),
        minimum_primary_ann_return=_number(analysis_raw, "minimum_primary_ann_return"),
        minimum_primary_sharpe=_number(analysis_raw, "minimum_primary_sharpe"),
        minimum_stress_ann_return=_number(analysis_raw, "minimum_stress_ann_return"),
        minimum_stress_sharpe=_number(analysis_raw, "minimum_stress_sharpe"),
        raw_robustness=raw_robustness,
        recent_descriptive_start=_iso_date(
            _string(analysis_raw, "recent_descriptive_start"), "analysis.recent_descriptive_start"
        ),
    )

    config = ResearchConfig(
        bucket=_string(payload, "bucket"),
        snapshot_prefix=_string(payload, "snapshot_prefix").strip("/"),
        evidence_prefix=_string(payload, "evidence_prefix").strip("/"),
        region=_string(payload, "region").lower(),
        tickers=tickers,
        benchmark=_string(payload, "benchmark").upper(),
        start=_iso_date(_string(payload, "start"), "start"),
        end_exclusive=_iso_date(_string(payload, "end_exclusive"), "end_exclusive"),
        investor2_repository=_string(payload, "investor2_repository"),
        investor2_ref=_string(payload, "investor2_ref"),
        writer_repository=_string(payload, "writer_repository"),
        future_phase_status=future_status,
        evidence_target=EvidenceTarget(
            repository=_string(target_raw, "repository"),
            issue=_int(target_raw, "issue"),
        ),
        collection=CollectionConfig(
            batch_size=_int(collection_raw, "batch_size"),
            request_pause_seconds=_number(collection_raw, "request_pause_seconds", minimum=0.0),
            download_timeout_seconds=_number(
                collection_raw, "download_timeout_seconds", minimum=0.0, strict=True
            ),
        ),
        analysis=analysis,
        claim_audit=ClaimAuditConfig(
            unresolved_claims=unresolved_claims,
            descriptive_analogs=tuple(analogs),
            unresolved_status=unresolved_status,
        ),
    )

    snapshot_start = date.fromisoformat(config.start)
    snapshot_end = date.fromisoformat(config.end_exclusive)
    analysis_start = date.fromisoformat(analysis.start)
    train_start = date.fromisoformat(analysis.train_start)
    test_start = date.fromisoformat(analysis.test_start)
    analysis_end = date.fromisoformat(analysis.end)
    recent_start = date.fromisoformat(analysis.recent_descriptive_start)
    if snapshot_start >= snapshot_end:
        raise ValueError("snapshot start must be earlier than end_exclusive")
    if not (snapshot_start <= analysis_start <= train_start < test_start <= analysis_end < snapshot_end):
        raise ValueError("analysis dates violate snapshot/train/test ordering")
    if not (analysis_start <= recent_start <= analysis_end):
        raise ValueError("recent_descriptive_start must lie inside the analysis range")
    if analysis.primary_half_life in analysis.sensitivity_half_lives:
        raise ValueError("primary_half_life must not be duplicated in sensitivity_half_lives")
    if analysis.primary_cost_bps_per_side not in analysis.costs_bps_per_side:
        raise ValueError("primary cost must be included in costs_bps_per_side")
    if analysis.stress_cost_bps_per_side not in analysis.costs_bps_per_side:
        raise ValueError("stress cost must be included in costs_bps_per_side")
    if analysis.minimum_positive_ic_tickers > len(config.tickers):
        raise ValueError("minimum_positive_ic_tickers exceeds ticker universe size")
    if config.benchmark not in config.tickers:
        raise ValueError("benchmark must be included in the explicit ticker universe")
    for analog in config.claim_audit.descriptive_analogs:
        if analog.ticker not in config.tickers:
            raise ValueError(f"claim analog ticker is outside the explicit universe: {analog.ticker}")
    return config


def config_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_file_manifest(root: Path) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            entries.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "size_bytes": path.stat().st_size,
                    "sha256": sha256_file(path),
                }
            )
    return entries


def verify_local_files(root: Path, manifest: dict[str, Any]) -> None:
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise AssertionError("manifest must declare at least one file")
    resolved_root = root.resolve()
    for entry in files:
        if not isinstance(entry, dict):
            raise AssertionError("manifest file entries must be objects")
        relative = str(entry.get("path", ""))
        path = (root / relative).resolve()
        if resolved_root not in path.parents or not path.is_file():
            raise AssertionError(f"invalid or missing manifest file: {relative}")
        if path.stat().st_size != int(entry.get("size_bytes", -1)):
            raise AssertionError(f"size mismatch: {relative}")
        if sha256_file(path) != str(entry.get("sha256", "")):
            raise AssertionError(f"SHA-256 mismatch: {relative}")


def validate_snapshot_manifest(manifest: dict[str, Any], config: ResearchConfig) -> None:
    expected_collection = {
        "batch_size": config.collection.batch_size,
        "request_pause_seconds": config.collection.request_pause_seconds,
        "download_timeout_seconds": config.collection.download_timeout_seconds,
        "interval": "1d",
        "auto_adjust": False,
        "actions": True,
        "repair": True,
    }
    if manifest.get("schema_version") != "investor2.market-snapshot.v2":
        raise AssertionError("unexpected snapshot schema")
    if manifest.get("source") != "Yahoo Finance via yfinance" or manifest.get("immutable") is not True:
        raise AssertionError("unexpected snapshot source or mutability")
    if manifest.get("start") != config.start or manifest.get("end_exclusive") != config.end_exclusive:
        raise AssertionError("snapshot date contract mismatch")
    if manifest.get("regions") != [config.region] or manifest.get("benchmark") != config.benchmark:
        raise AssertionError("snapshot market contract mismatch")
    if manifest.get("ticker_count") != len(config.tickers):
        raise AssertionError("snapshot ticker count mismatch")
    if manifest.get("universe_contract") != {"mode": "explicit_tickers", "tickers": list(config.tickers)}:
        raise AssertionError("explicit universe contract mismatch")
    if manifest.get("collection_contract") != expected_collection:
        raise AssertionError("snapshot collection contract mismatch")
    storage = manifest.get("storage_contract")
    if not isinstance(storage, dict):
        raise AssertionError("missing snapshot storage contract")
    if storage.get("writer_repository") != config.writer_repository:
        raise AssertionError("snapshot writer mismatch")
    if storage.get("bucket") != config.bucket or storage.get("prefix") != config.snapshot_prefix:
        raise AssertionError("snapshot storage location mismatch")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise AssertionError("snapshot manifest has no files")


def expected_oos_spec(config: ResearchConfig, *, half_life: int, adjustment: str) -> dict[str, Any]:
    analysis = config.analysis
    return {
        "tickers": list(config.tickers),
        "benchmark_ticker": config.benchmark,
        "start": analysis.start,
        "end": analysis.end,
        "train_start": analysis.train_start,
        "test_start": analysis.test_start,
        "test_end": analysis.end,
        "adjustment": adjustment,
        "half_life": half_life,
        "min_periods": analysis.min_periods,
        "trading_days": analysis.trading_days,
        "costs_bps_per_side": list(analysis.costs_bps_per_side),
        "primary_cost_bps_per_side": analysis.primary_cost_bps_per_side,
        "stress_cost_bps_per_side": analysis.stress_cost_bps_per_side,
        "one_way_turnover_per_asset_day": analysis.one_way_turnover_per_asset_day,
        "minimum_ic": analysis.minimum_ic,
        "minimum_mse_improvement": analysis.minimum_mse_improvement,
        "minimum_positive_ic_tickers": analysis.minimum_positive_ic_tickers,
        "minimum_primary_ann_return": analysis.minimum_primary_ann_return,
        "minimum_primary_sharpe": analysis.minimum_primary_sharpe,
        "minimum_stress_ann_return": analysis.minimum_stress_ann_return,
        "minimum_stress_sharpe": analysis.minimum_stress_sharpe,
    }


def validate_oos_payload(
    payload: dict[str, Any], config: ResearchConfig, *, half_life: int, adjustment: str
) -> None:
    if payload.get("schema_version") != OOS_SCHEMA:
        raise AssertionError("unexpected OOS schema")
    if payload.get("decision") not in {"USE", "CONDITION", "REJECT"}:
        raise AssertionError("unexpected OOS decision")
    spec = payload.get("specification")
    if not isinstance(spec, dict):
        raise AssertionError("missing OOS specification")
    for key, value in expected_oos_spec(config, half_life=half_life, adjustment=adjustment).items():
        if spec.get(key) != value:
            raise AssertionError(
                f"OOS specification mismatch for {key}: expected={value!r} observed={spec.get(key)!r}"
            )
    predictive = payload.get("predictive")
    strategies = payload.get("strategies")
    tests = payload.get("decision_tests")
    if not isinstance(predictive, dict) or not isinstance(strategies, list) or not strategies:
        raise AssertionError("OOS payload missing predictive or strategy evidence")
    if not isinstance(tests, dict):
        raise AssertionError("OOS payload missing decision tests")
    if predictive.get("ticker_count") != len(config.tickers):
        raise AssertionError("OOS ticker count mismatch")


def verified_remote_root(config: ResearchConfig, prefix: str, destination: Path) -> tuple[Path, dict[str, Any]]:
    remote = f"hf://buckets/{config.bucket}/{prefix}"
    run(["hf", "buckets", "sync", remote, str(destination)])
    manifest_path = destination / "manifest.json"
    manifest = load_manifest(manifest_path)
    verify_readback(manifest, destination)
    return destination, manifest


def ensure_snapshot(
    config: ResearchConfig,
    *,
    investor2: Path,
    revision: str,
    temp_dir: Path,
) -> tuple[Path, dict[str, Any], str]:
    existing = temp_dir / "snapshot-existing-manifest.json"
    if remote_manifest(config.bucket, config.snapshot_prefix, existing):
        manifest = load_manifest(existing)
        validate_snapshot_manifest(manifest, config)
        root, verified = verified_remote_root(config, config.snapshot_prefix, temp_dir / "snapshot-readback")
        validate_snapshot_manifest(verified, config)
        print("SESSION_STATE_SNAPSHOT_RESULT=SKIP_ALREADY_PUBLISHED")
        return root, verified, "SKIP_ALREADY_PUBLISHED"

    output = temp_dir / "snapshot-build"
    run(
        [
            sys.executable,
            "-m",
            "scripts.build_explicit_market_snapshot",
            "--start",
            config.start,
            "--end",
            config.end_exclusive,
            "--region",
            config.region,
            "--tickers",
            config.tickers_csv,
            "--benchmark",
            config.benchmark,
            "--storage-prefix",
            config.snapshot_prefix,
            "--storage-bucket",
            config.bucket,
            "--writer-repository",
            config.writer_repository,
            "--batch-size",
            str(config.collection.batch_size),
            "--request-pause",
            str(config.collection.request_pause_seconds),
            "--download-timeout",
            str(config.collection.download_timeout_seconds),
            "--output-dir",
            str(output),
        ],
        cwd=investor2,
    )
    manifest_path = output / "manifest.json"
    manifest = load_manifest(manifest_path)
    manifest["provenance"] = {
        "repository": config.investor2_repository,
        "ref": config.investor2_ref,
        "revision": revision,
        "publisher_repository": config.writer_repository,
        "publisher_revision": os.environ.get("GITHUB_SHA", "local"),
        "publisher_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "publisher_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "local"),
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    validate_snapshot_manifest(manifest, config)
    verify_local_files(output, manifest)
    publish_snapshot(output, manifest, bucket=config.bucket, prefix=config.snapshot_prefix)
    root, verified = verified_remote_root(config, config.snapshot_prefix, temp_dir / "snapshot-readback")
    validate_snapshot_manifest(verified, config)
    print("SESSION_STATE_SNAPSHOT_RESULT=PUBLISHED")
    return root, verified, "PUBLISHED"


def run_baseline(
    investor2: Path,
    snapshot_root: Path,
    config: ResearchConfig,
    *,
    start: str,
    adjustment: str,
    output: Path,
) -> dict[str, Any]:
    run(
        [
            sys.executable,
            "-m",
            "scripts.session_state_baseline",
            "--market-snapshot-dir",
            str(snapshot_root),
            "--market-regions",
            config.region,
            "--tickers",
            config.tickers_csv,
            "--start",
            start,
            "--end",
            config.analysis.end,
            "--half-life",
            str(config.analysis.primary_half_life),
            "--min-periods",
            str(config.analysis.min_periods),
            "--trading-days",
            str(config.analysis.trading_days),
            "--adjustment",
            adjustment,
            "--output",
            str(output),
        ],
        cwd=investor2,
    )
    return load_manifest(output)


def run_oos(
    investor2: Path,
    snapshot_root: Path,
    config: ResearchConfig,
    *,
    half_life: int,
    adjustment: str,
    output: Path,
) -> dict[str, Any]:
    analysis = config.analysis
    run(
        [
            sys.executable,
            "-m",
            "scripts.session_state_oos",
            "--market-snapshot-dir",
            str(snapshot_root),
            "--market-regions",
            config.region,
            "--tickers",
            config.tickers_csv,
            "--benchmark-ticker",
            config.benchmark,
            "--start",
            analysis.start,
            "--end",
            analysis.end,
            "--train-start",
            analysis.train_start,
            "--test-start",
            analysis.test_start,
            "--adjustment",
            adjustment,
            "--half-life",
            str(half_life),
            "--min-periods",
            str(analysis.min_periods),
            "--trading-days",
            str(analysis.trading_days),
            "--costs-bps-per-side",
            ",".join(str(value) for value in analysis.costs_bps_per_side),
            "--primary-cost-bps-per-side",
            str(analysis.primary_cost_bps_per_side),
            "--stress-cost-bps-per-side",
            str(analysis.stress_cost_bps_per_side),
            "--one-way-turnover-per-asset-day",
            str(analysis.one_way_turnover_per_asset_day),
            "--minimum-ic",
            str(analysis.minimum_ic),
            "--minimum-mse-improvement",
            str(analysis.minimum_mse_improvement),
            "--minimum-positive-ic-tickers",
            str(analysis.minimum_positive_ic_tickers),
            "--minimum-primary-ann-return",
            str(analysis.minimum_primary_ann_return),
            "--minimum-primary-sharpe",
            str(analysis.minimum_primary_sharpe),
            "--minimum-stress-ann-return",
            str(analysis.minimum_stress_ann_return),
            "--minimum-stress-sharpe",
            str(analysis.minimum_stress_sharpe),
            "--output",
            str(output),
        ],
        cwd=investor2,
    )
    payload = load_manifest(output)
    validate_oos_payload(payload, config, half_life=half_life, adjustment=adjustment)
    return payload


def build_claim_audit(config: ResearchConfig, baseline: dict[str, Any]) -> dict[str, Any]:
    results = baseline.get("results")
    if not isinstance(results, list):
        raise AssertionError("baseline results are missing")
    by_ticker = {
        str(item.get("Ticker")): item
        for item in results
        if isinstance(item, dict) and isinstance(item.get("Ticker"), str)
    }
    claims: dict[str, Any] = {
        claim: {"status": config.claim_audit.unresolved_status}
        for claim in config.claim_audit.unresolved_claims
    }
    for analog in config.claim_audit.descriptive_analogs:
        result = by_ticker.get(analog.ticker)
        if result is None:
            raise AssertionError(f"baseline missing configured claim analog ticker: {analog.ticker}")
        claims[analog.claim] = {
            "status": config.claim_audit.unresolved_status,
            "ticker": analog.ticker,
            "independent_yahoo_adjusted_analog": result,
        }
    return {
        "schema_version": "investor2.session-state-claim-audit.v1",
        "policy": "published numeric claims are not reconstructed from undocumented assumptions",
        "claims": claims,
    }


def validate_existing_evidence(manifest: dict[str, Any], config: ResearchConfig, *, config_hash: str) -> None:
    if manifest.get("schema_version") != EVIDENCE_SCHEMA or manifest.get("immutable") is not True:
        raise AssertionError("unexpected evidence manifest schema or mutability")
    if manifest.get("config_sha256") != config_hash:
        raise AssertionError("research config changed after immutable evidence publication")
    if manifest.get("snapshot_prefix") != config.snapshot_prefix or manifest.get("evidence_prefix") != config.evidence_prefix:
        raise AssertionError("evidence prefix contract mismatch")
    if manifest.get("primary_result") != f"oos_{config.analysis.adjustment}_h{config.analysis.primary_half_life}.json":
        raise AssertionError("primary result contract mismatch")
    if manifest.get("claim_audit") != "article_claim_audit.json":
        raise AssertionError("claim audit contract mismatch")
    if manifest.get("final_decision") not in {"USE", "CONDITION", "REJECT"}:
        raise AssertionError("invalid final decision")
    if manifest.get("future_phase_status") != config.future_phase_status:
        raise AssertionError("future phase status mismatch")
    target = manifest.get("evidence_target")
    if target != {
        "repository": config.evidence_target.repository,
        "issue": config.evidence_target.issue,
    }:
        raise AssertionError("evidence target mismatch")


def publish_evidence(
    config: ResearchConfig,
    *,
    config_path: Path,
    investor2: Path,
    revision: str,
    snapshot_root: Path,
    snapshot_manifest: dict[str, Any],
    temp_dir: Path,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    root = temp_dir / "evidence-build"
    root.mkdir(parents=True)

    adjusted_full = run_baseline(
        investor2,
        snapshot_root,
        config,
        start=config.analysis.start,
        adjustment=config.analysis.adjustment,
        output=root / f"baseline_{config.analysis.adjustment}_full.json",
    )
    run_baseline(
        investor2,
        snapshot_root,
        config,
        start=config.analysis.recent_descriptive_start,
        adjustment=config.analysis.adjustment,
        output=root / f"baseline_{config.analysis.adjustment}_recent.json",
    )
    if config.analysis.raw_robustness:
        run_baseline(
            investor2,
            snapshot_root,
            config,
            start=config.analysis.start,
            adjustment="raw",
            output=root / "baseline_raw_full.json",
        )

    claim_audit = build_claim_audit(config, adjusted_full)
    (root / "article_claim_audit.json").write_text(
        json.dumps(claim_audit, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    primary: dict[str, Any] | None = None
    for half_life in config.analysis.all_half_lives:
        output = root / f"oos_{config.analysis.adjustment}_h{half_life}.json"
        payload = run_oos(
            investor2,
            snapshot_root,
            config,
            half_life=half_life,
            adjustment=config.analysis.adjustment,
            output=output,
        )
        if half_life == config.analysis.primary_half_life:
            primary = payload
    if config.analysis.raw_robustness:
        run_oos(
            investor2,
            snapshot_root,
            config,
            half_life=config.analysis.primary_half_life,
            adjustment="raw",
            output=root / f"oos_raw_h{config.analysis.primary_half_life}.json",
        )
    if primary is None:
        raise AssertionError("primary OOS payload was not produced")

    snapshot_manifest_path = snapshot_root / "manifest.json"
    manifest = {
        "schema_version": EVIDENCE_SCHEMA,
        "immutable": True,
        "config_sha256": config_sha256(config_path),
        "snapshot_prefix": config.snapshot_prefix,
        "snapshot_manifest_sha256": sha256_file(snapshot_manifest_path),
        "snapshot_source_revision": snapshot_manifest.get("provenance", {}).get("revision", "unknown"),
        "evidence_prefix": config.evidence_prefix,
        "analysis_revision": revision,
        "publisher_repository": config.writer_repository,
        "publisher_revision": os.environ.get("GITHUB_SHA", "local"),
        "publisher_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "primary_result": f"oos_{config.analysis.adjustment}_h{config.analysis.primary_half_life}.json",
        "claim_audit": "article_claim_audit.json",
        "final_decision": primary["decision"],
        "future_phase_status": config.future_phase_status,
        "evidence_target": {
            "repository": config.evidence_target.repository,
            "issue": config.evidence_target.issue,
        },
        "files": build_file_manifest(root),
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    verify_local_files(root, manifest)
    publish_snapshot(root, manifest, bucket=config.bucket, prefix=config.evidence_prefix)

    verified_root, verified_manifest = verified_remote_root(
        config, config.evidence_prefix, temp_dir / "evidence-readback"
    )
    validate_existing_evidence(verified_manifest, config, config_hash=config_sha256(config_path))
    verified_primary = load_manifest(verified_root / str(verified_manifest["primary_result"]))
    validate_oos_payload(
        verified_primary,
        config,
        half_life=config.analysis.primary_half_life,
        adjustment=config.analysis.adjustment,
    )
    claim = load_manifest(verified_root / str(verified_manifest["claim_audit"]))
    if claim.get("schema_version") != "investor2.session-state-claim-audit.v1":
        raise AssertionError("remote claim-audit readback mismatch")
    return verified_root, verified_manifest, verified_primary


def strategy_for_cost(primary: dict[str, Any], cost: float) -> dict[str, Any]:
    strategies = primary.get("strategies")
    if not isinstance(strategies, list):
        raise AssertionError("primary result has no strategies")
    for row in strategies:
        if isinstance(row, dict) and row.get("cost_bps_per_side") == cost:
            strategy = row.get("session_tilt")
            if isinstance(strategy, dict):
                return strategy
    raise AssertionError(f"strategy cost row is missing: {cost}")


def print_result(
    manifest_path: Path,
    manifest: dict[str, Any],
    primary: dict[str, Any],
    *,
    result: str,
) -> None:
    predictive = primary["predictive"]
    spec = primary["specification"]
    primary_cost = float(spec["primary_cost_bps_per_side"])
    stress_cost = float(spec["stress_cost_bps_per_side"])
    primary_strategy = strategy_for_cost(primary, primary_cost)
    stress_strategy = strategy_for_cost(primary, stress_cost)

    print(f"SESSION_STATE_PHASE_A_RESULT={result}")
    print(f"SESSION_STATE_PHASE_A_DECISION={primary['decision']}")
    print(f"SESSION_STATE_PHASE_A_IC={predictive['information_coefficient']}")
    print(
        "SESSION_STATE_PHASE_A_MSE_IMPROVEMENT_VS_INTERCEPT="
        f"{predictive['mse_improvement_vs_intercept']}"
    )
    print(
        "SESSION_STATE_PHASE_A_MSE_IMPROVEMENT_VS_LAG="
        f"{predictive['mse_improvement_vs_lag_session_spread']}"
    )
    print(f"SESSION_STATE_PHASE_A_POSITIVE_IC_TICKERS={predictive['positive_ic_tickers']}")
    print(f"SESSION_STATE_PHASE_A_PRIMARY_COST_BPS_PER_SIDE={primary_cost}")
    print(f"SESSION_STATE_PHASE_A_AFTER_COST_TOTAL_RETURN={primary_strategy['total_return']}")
    print(
        "SESSION_STATE_PHASE_A_AFTER_COST_ANNUALIZED_RETURN="
        f"{primary_strategy['annualized_arithmetic_return']}"
    )
    print(f"SESSION_STATE_PHASE_A_AFTER_COST_SHARPE={primary_strategy['sharpe']}")
    print(f"SESSION_STATE_PHASE_A_MAX_DRAWDOWN={primary_strategy['max_drawdown']}")
    print(f"SESSION_STATE_PHASE_A_BETA_TO_BENCHMARK={primary_strategy['beta_to_benchmark_close_to_close']}")
    print(
        "SESSION_STATE_PHASE_A_CORRELATION_TO_BENCHMARK="
        f"{primary_strategy['correlation_to_benchmark_close_to_close']}"
    )
    print(f"SESSION_STATE_PHASE_A_STRESS_COST_BPS_PER_SIDE={stress_cost}")
    print(
        "SESSION_STATE_PHASE_A_STRESS_ANNUALIZED_RETURN="
        f"{stress_strategy['annualized_arithmetic_return']}"
    )
    print(f"SESSION_STATE_PHASE_A_STRESS_SHARPE={stress_strategy['sharpe']}")
    print(f"SESSION_STATE_PHASE_A_SNAPSHOT_PREFIX={manifest['snapshot_prefix']}")
    print(f"SESSION_STATE_PHASE_A_SNAPSHOT_MANIFEST_SHA256={manifest['snapshot_manifest_sha256']}")
    print(f"SESSION_STATE_PHASE_A_EVIDENCE_PREFIX={manifest['evidence_prefix']}")
    print(f"SESSION_STATE_PHASE_A_EVIDENCE_MANIFEST_SHA256={sha256_file(manifest_path)}")
    print(f"SESSION_STATE_PHASE_A_SOURCE_REVISION={manifest['snapshot_source_revision']}")
    print(f"SESSION_STATE_PHASE_A_ANALYSIS_REVISION={manifest['analysis_revision']}")
    print(f"SESSION_STATE_PHASE_A_FUTURE_STATUS={manifest['future_phase_status']}")


def publish_from_config(config_path: Path) -> None:
    config = load_session_state_config(config_path)
    config_hash = config_sha256(config_path)

    with tempfile.TemporaryDirectory(prefix="investor2-session-state-phase-a-") as temp_raw:
        temp_dir = Path(temp_raw)
        existing_evidence = temp_dir / "evidence-existing-manifest.json"
        if remote_manifest(config.bucket, config.evidence_prefix, existing_evidence):
            manifest = load_manifest(existing_evidence)
            validate_existing_evidence(manifest, config, config_hash=config_hash)
            root, verified_manifest = verified_remote_root(
                config, config.evidence_prefix, temp_dir / "evidence-readback"
            )
            validate_existing_evidence(verified_manifest, config, config_hash=config_hash)
            primary = load_manifest(root / str(verified_manifest["primary_result"]))
            validate_oos_payload(
                primary,
                config,
                half_life=config.analysis.primary_half_life,
                adjustment=config.analysis.adjustment,
            )
            print_result(root / "manifest.json", verified_manifest, primary, result="SKIP_ALREADY_PUBLISHED")
            return

        investor2 = temp_dir / "investor2"
        revision = clone_investor2(
            investor2,
            repository=config.investor2_repository,
            ref=config.investor2_ref,
        )
        snapshot_root, snapshot_manifest, _ = ensure_snapshot(
            config,
            investor2=investor2,
            revision=revision,
            temp_dir=temp_dir,
        )
        evidence_root, manifest, primary = publish_evidence(
            config,
            config_path=config_path,
            investor2=investor2,
            revision=revision,
            snapshot_root=snapshot_root,
            snapshot_manifest=snapshot_manifest,
            temp_dir=temp_dir,
        )
        print_result(evidence_root / "manifest.json", manifest, primary, result="PUBLISHED")


def main_investor2_session_state(argv: list[str] | None = None) -> int:
    args = session_state_parse_args(argv)
    publish_from_config(args.config)
    return 0



def main() -> int | None:
    new_commands = {
        "earnings-publication": main_earnings_publication,
        "check-page-boundary": main_check_page_boundary,
        "factor-lab": main_factor_lab,
        "data-lake-bundle": main_data_lake_bundle,
        "ontology-runtime": main_ontology_runtime,
        "data-platform": main_data_platform,
        "check-data-platform": main_check_data_platform_standard,
        "investor2-audit-market-cache": main_investor2_audit_market_cache,
        "investor2-publish-market-cache": main_investor2_publish_market_cache,
        "investor2-publish-jquants": main_investor2_jquants_private,
        "investor2-session-state": main_investor2_session_state,
    }
    argv = sys.argv[1:]
    if argv and argv[0] in new_commands:
        return new_commands[argv[0]](argv[1:])
    return _main_core_datasets(argv)


if __name__ == "__main__":
    raise SystemExit(main())
