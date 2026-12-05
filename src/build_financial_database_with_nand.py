#!/usr/bin/env python3
"""Build a source-traceable financial database as JSON and SQLite."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).parents[1]
PRIMARY_PATH = ROOT / "site/public/api/v1/index.json"
RESEARCH_PATH = ROOT / "site/public/api/v2/semiconductor-research/index.json"
CATALOG_PATH = ROOT / "data/financial_db/metric_catalog.json"
MANUAL_PATH = ROOT / "data/financial_db/manual_observations.json"
OUTPUT_DIR = ROOT / "site/public/api/v3/financial-database"
JSON_PATH = OUTPUT_DIR / "index.json"
SQLITE_PATH = OUTPUT_DIR / "financial.db"
STAR_PATH = OUTPUT_DIR / "star-schema.json"
SCHEMA_VERSION = "financial-star-schema.v1"
INDUSTRY=ROOT/"data/financial_db/industry_entities.json"
NAND=ROOT/"data/financial_db/nand_kpi_observations.json"
STATE=ROOT/"data/financial_db/nand_kpi_collection_state.json"
MICRON_BU=ROOT/"data/financial_db/micron_business_unit_revenue_fy2026.json"
MICRON_BU_MARGIN=ROOT/"data/financial_db/micron_business_unit_operating_margin_fy2026.json"
NAND_QOQ = {"nand_asp_change_qoq", "nand_bit_shipments_change_qoq"}


ANNUAL_INPUT = ROOT / "data" / "edinetdb_projections" / "KAFKA2306__semiconductor-earnings-model" / "semiconductor-kioxia-financials.json"
ANNUAL_OUTPUT = ROOT / "data" / "financial_analysis" / "kioxia-annual-analysis.json"

ANNUAL_METRICS = {
    "revenue_yoy": "(revenue_t / revenue_t-1) - 1; only when adjacent records share accounting_standard and basis",
    "operating_margin": "operating_income / revenue",
    "net_margin": "net_income / revenue",
    "free_cash_flow": "cf_operating + cf_investing",
}


def build_annual_analysis(source: dict[str, Any], source_path: str) -> dict[str, Any]:
    with TemporaryDirectory(prefix="annual-financial-analysis-") as temp:
        work = Path(temp)
        origin, output = work / "input.json", work / "records.json"
        origin.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_kioxia_annual_financial_analysis",
             "--vars", json.dumps({"annual_financial_analysis_input": str(origin), "annual_financial_analysis_export": str(output)})],
            cwd=ROOT / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "analysis.duckdb")},
            check=True,
        )
        out = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "financial-analysis.v1", "entity": "Kioxia Holdings Corporation", "frequency": "annual", "currency": "JPY", "ratio_unit": "decimal",
        "source": {"projection_path": source_path, "provider": source.get("provider"), "source_endpoint": source.get("source_endpoint"), "request_fingerprint": source.get("request_fingerprint"), "response_sha256": source.get("response_sha256"), "fetched_at": source.get("fetched_at")},
        "metric_definitions": ANNUAL_METRICS, "records": out,
    }



def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_hash(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def blank_observation() -> dict[str, Any]:
    return {
        "value": None,
        "value_low": None,
        "value_high": None,
        "currency": None,
        "period_start": None,
        "period_end": None,
        "period_type": "unknown",
        "fiscal_year": None,
        "fiscal_period": None,
        "scope": "consolidated",
        "segment": None,
        "geography": None,
        "as_of": None,
        "observed_at": None,
        "filed_at": None,
        "revision": 0,
        "source_name": None,
        "source_api_url": None,
        "document_form": None,
        "accession": None,
        "source_tag": None,
        "model_id": None,
        "formula": None,
        "assumptions": [],
        "evidence_ids": [],
        "supersedes_id": None,
        "quality_flags": [],
    }


def research_facts(research: dict[str, Any]) -> list[dict[str, Any]]:
    return research.get("database", {}).get("reported_facts", [])


def manual_facts(
    manual: dict[str, Any], catalog: dict[str, Any], entity_ids: set[str]
) -> list[dict[str, Any]]:
    required = set(manual["policy"]["required_fields"])
    allowed_types = set(catalog["value_types"])
    allowed_tiers = set(catalog["source_tiers"])
    concept_ids = {item["id"] for item in catalog["concepts"]}
    rows: list[dict[str, Any]] = []
    for raw in manual.get("observations", []):
        missing = sorted(field for field in required if raw.get(field) in (None, ""))
        if missing:
            raise ValueError(f"Manual observation {raw.get('id')} missing {missing}")
        if raw["entity_id"] not in entity_ids:
            raise ValueError(f"Unknown entity_id: {raw['entity_id']}")
        if raw["concept_id"] not in concept_ids:
            raise ValueError(f"Unknown concept_id: {raw['concept_id']}")
        if raw["value_type"] not in allowed_types:
            raise ValueError(f"Invalid value_type: {raw['value_type']}")
        if raw["source_tier"] not in allowed_tiers:
            raise ValueError(f"Invalid source_tier: {raw['source_tier']}")
        if not str(raw["source_url"]).startswith("https://"):
            raise ValueError(f"source_url must be HTTPS: {raw['source_url']}")
        has_value = any(raw.get(field) is not None for field in ("value", "value_low", "value_high"))
        if not has_value:
            raise ValueError(f"Manual observation requires a point or range: {raw['id']}")
        if raw["value_type"] in {"internal_estimate", "scenario"} and not raw.get("model_id"):
            raise ValueError(f"{raw['value_type']} requires model_id: {raw['id']}")
        if raw["value_type"] == "analyst_consensus" and not raw.get("source_name"):
            raise ValueError(f"analyst_consensus requires source_name: {raw['id']}")
        rows.append(raw)
    return rows


def observation_records(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records = [row["record"] for row in rows if row["kind"] == "observation"]
    ids = [row["id"] for row in records]
    if len(ids) != len(set(ids)):
        raise ValueError("Observation IDs are not unique")
    return records


def build_audit(
    entities: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    catalog: dict[str, Any],
    coverage: list[dict[str, Any]],
    summary: dict[str, Any],
) -> dict[str, Any]:
    entity_ids = {item["id"] for item in entities}
    concept_ids = {item["id"] for item in catalog["concepts"]}
    issues: list[dict[str, Any]] = []
    for row in observations:
        if row["entity_id"] not in entity_ids:
            issues.append({"severity": "error", "code": "unknown_entity", "record_id": row["id"]})
        if row["concept_id"] not in concept_ids:
            issues.append(
                {
                    "severity": "warning",
                    "code": "uncatalogued_concept",
                    "record_id": row["id"],
                    "concept_id": row["concept_id"],
                }
            )
        if not row.get("source_url"):
            issues.append({"severity": "error", "code": "missing_source_url", "record_id": row["id"]})
    for entity, row in zip(entities, coverage, strict=True):
        if row["status"] == "stale" and entity.get("class") == "public":
            issues.append(
                {
                    "severity": "warning",
                    "code": "stale_or_missing_public_entity",
                    "entity_id": entity["id"],
                    "age_days": row["age_days"],
                }
            )

    error_count = sum(item["severity"] == "error" for item in issues)
    return {
        "status": "PASS" if error_count == 0 else "FAIL",
        "generated_date": summary["generated_date"],
        "entity_coverage": coverage,
        "issues": issues,
        "counts": {
            **{key: value for key, value in summary.items() if key != "generated_date"},
            "concepts_catalogued": len(concept_ids),
            "errors": error_count,
            "warnings": sum(item["severity"] == "warning" for item in issues),
        },
    }


def run_financial_models(
    inputs: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    with TemporaryDirectory(prefix="financial-views-") as temp:
        root = Path(temp)
        source = root / "input.ndjson"
        output = root / "views.json"
        with source.open("w", encoding="utf-8") as port:
            for kind, records in inputs.items():
                for ordinal, record in enumerate(records):
                    port.write(json.dumps({"kind": kind, "ordinal": ordinal, "record": record}, ensure_ascii=False) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(root), "--log-path", str(root),
             "--select", "+mart_financial_database_latest",
             "--vars", json.dumps({
                 "financial_views_input": str(source),
                 "financial_views_export": str(output),
             })],
            cwd=ROOT.resolve() / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(root / "views.duckdb")},
        )
        return json.loads(output.read_text(encoding="utf-8"))


def build_financial_views(
    inputs: dict[str, list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int, dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    r = run_financial_models(inputs)
    records = observation_records(r)
    by_id = {record["id"]: record for record in records}
    sources = [row["record"] for row in r if row["kind"] == "source"]
    entities = [row["record"] for row in r if row["kind"] == "entity"]
    evidence = [row["record"] for row in r if row["kind"] == "nand_evidence"]
    nand_count, = [row["record"]["count"] for row in r if row["kind"] == "nand_count"]
    coverage = [row["record"] for row in r if row["kind"] == "audit_coverage"]
    summary, = [row["record"] for row in r if row["kind"] == "audit_summary"]
    return entities, records, sources, evidence, nand_count, {
        "latest_actuals": [by_id[row["record"]["id"]] for row in r if row["kind"] == "latest_actuals"],
        "workbench_history": [row["record"] for row in r if row["kind"] == "workbench_history"],
        "latest_metrics": [row["record"] for row in r if row["kind"] == "latest_metrics"],
        "nand_kpi_comparisons": [row["record"] for row in r if row["kind"] == "nand_kpi_comparisons"],
        "entity_lookup": {
            row["record"]["id"]: {key: row["record"][key] for key in ("name", "ticker", "role")}
            for row in r if row["kind"] == "entity_lookup"
        },
        "recipes": [
            {
                "id": "latest_company_snapshot",
                "inputs": ["entity_id"],
                "uses": ["latest_actuals", "latest_metrics", "evaluations"],
            },
            {
                "id": "earnings_comparison",
                "inputs": ["entity_id", "period_end"],
                "comparisons": [
                    "yoy",
                    "qoq",
                    "vs_company_guidance",
                    "vs_analyst_consensus",
                ],
            },
            {
                "id": "capex_roi_review",
                "inputs": ["entity_id"],
                "uses": [
                    "capital_expenditures",
                    "operating_cash_flow",
                    "free_cash_flow",
                    "revenue",
                    "depreciation_amortization",
                    "remaining_performance_obligations",
                ],
            },
            {
                "id": "semiconductor_cycle_review",
                "inputs": ["entity_id"],
                "uses": [
                    "revenue",
                    "operating_margin",
                    "inventory",
                    "memory_asp_change",
                    "bit_shipments_change",
                    "fab_utilization",
                    "backlog",
                ],
            },
            {
                "id": "downside_resilience",
                "inputs": ["entity_id", "scenario_id"],
                "uses": ["liquid_reserve", "total_debt", "free_cash_flow", "evaluations"],
            },
        ],
    }, coverage, summary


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


def extra_audit(rows,view):
    issues=[]; actual=[r for r in rows if r.get("value_type")=="actual" and r.get("concept_id") in NAND_QOQ]
    if not actual: issues.append({"severity":"error","code":"nand_kpi_actuals_missing"})
    for r in actual:
        if not r.get("reported_text"): issues.append({"severity":"error","code":"nand_reported_text_missing","record_id":r["id"]})
        if "normalized_qualitative_band" in r.get("quality_flags",[]) and not r.get("normalization_method"): issues.append({"severity":"error","code":"nand_normalization_policy_missing","record_id":r["id"]})
    for item in view:
        if item["asp"]["qoq_actual"] and not item["asp"]["company_guidance"]: issues.append({"severity":"warning","code":"nand_asp_guidance_not_disclosed","entity_id":item["entity_id"],"period_end":item["period_end"]})
        if item["bit_shipments"]["qoq_actual"] and not item["bit_shipments"]["company_guidance"]: issues.append({"severity":"warning","code":"nand_bit_guidance_not_disclosed","entity_id":item["entity_id"],"period_end":item["period_end"]})
    return issues

def publish_database() -> dict[str, Any]:
    primary=load(PRIMARY_PATH); research=load(RESEARCH_PATH); catalog=load(CATALOG_PATH); manual=load(MANUAL_PATH); micron_bu=load(MICRON_BU); micron_bu_margin=load(MICRON_BU_MARGIN); industry=load(INDUSTRY); ledger=load(NAND); state=load(STATE) if STATE.exists() else {"schema_version":"nand-kpi-collection-state.v1","generated_at":None,"issues":[]}
    entity_inputs = {
        "primary_entity": primary.get("companies", []),
        "research_entity": research.get("database", {}).get("entities", []),
        "industry_entity": industry.get("entities", []),
    }
    ids = {row["id"] for records in entity_inputs.values() for row in records}
    validated_manual_facts = [
        fact
        for dataset in (manual, micron_bu, micron_bu_margin, ledger)
        for fact in manual_facts(dataset, catalog, ids)
    ]
    metrics = research.get("database", {}).get("derived_metrics", [])
    evaluations = research.get("database", {}).get("evaluations", [])
    entities, observations, sources, nand_edges, nand_count, views, coverage, summary = build_financial_views({
        **entity_inputs,
        "research_fact": research_facts(research),
        "manual_fact": validated_manual_facts,
        "observation_defaults": [blank_observation()],
        "metric": metrics,
        "audit_context": [{"generated_date": datetime.now(timezone.utc).date().isoformat()}],
    })
    edges = research.get("database", {}).get("evidence_edges", []) + nand_edges
    audit=build_audit(entities, observations, catalog, coverage, summary); audit["issues"].extend(extra_audit(observations,views["nand_kpi_comparisons"]))
    audit["counts"].update({"nand_actual_observations":sum(r.get("value_type")=="actual" and r.get("concept_id") in NAND_QOQ for r in observations),"nand_derived_observations":nand_count,"nand_comparison_periods":len(views["nand_kpi_comparisons"])}); audit["counts"]["errors"]=sum(x["severity"]=="error" for x in audit["issues"]); audit["counts"]["warnings"]=sum(x["severity"]=="warning" for x in audit["issues"]); audit["status"]="PASS" if audit["counts"]["errors"]==0 else "FAIL"
    core={"schema_version":"financial-database.v3","extensions":["nand-operating-kpis.v1"],"source_api_hashes":{"primary":primary.get("snapshot_hash") or primary.get("content_hash"),"semiconductor_research":research.get("content_hash"),"metric_catalog":canonical_hash(catalog),"manual_observations":canonical_hash(manual),"micron_business_unit_revenue_fy2026":canonical_hash(micron_bu),"micron_business_unit_operating_margin_fy2026":canonical_hash(micron_bu_margin),"industry_entities":canonical_hash(industry),"nand_kpi_observations":canonical_hash(ledger),"nand_kpi_collection_state":canonical_hash(state)},"catalog":catalog,"entities":entities,"sources":sources,"observations":observations,"derived_metrics":metrics,"evaluations":evaluations,"evidence_edges":edges,"views":views,"collection_state":{"nand_kpi":state},"audit":audit}
    payload={**core,"generated_at":datetime.now(timezone.utc).isoformat(),"content_hash":canonical_hash(core),"sqlite_path":"financial.db"}
    if audit["status"]!="PASS": raise AssertionError(f"Financial database NAND audit failed: {audit['issues']}")
    OUTPUT_DIR.mkdir(parents=True,exist_ok=True); JSON_PATH.write_text(json.dumps(payload,ensure_ascii=False,sort_keys=True,indent=2)+"\n",encoding="utf-8"); write_sqlite(payload)
    print(f"financial_database_v3_nand=entities={len(entities)} observations={len(observations)} nand_actuals={audit['counts']['nand_actual_observations']} nand_derived={nand_count} periods={len(views['nand_kpi_comparisons'])} hash={payload['content_hash']}")
    return payload


def build_star(financial: dict[str, Any]) -> dict[str, Any]:
    if financial.get("schema_version") != "financial-database.v3":
        raise ValueError(f"unsupported source schema: {financial.get('schema_version')!r}")

    dimensions: dict[str, list[dict[str, Any]]] = {
        f"dim_{name}": [] for name in ("company", "metric", "period", "source", "value_type", "scope", "rule")
    }
    facts: dict[str, list[dict[str, Any]]] = {
        f"fact_{name}": [] for name in ("observation", "derived_metric", "evaluation", "evidence_edge")
    }
    relations = {**dimensions, **facts}
    with TemporaryDirectory(prefix="financial-star-") as temp:
        work = Path(temp)
        source, export = work / "input.json", work / "relations.json"
        source.write_text(json.dumps(financial, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_financial_star_schema",
             "--vars", json.dumps({"financial_star_input": str(source), "financial_star_export": str(export)})],
            cwd=ROOT.resolve() / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "star.duckdb")},
            check=True,
        )
        for row in json.loads(export.read_text(encoding="utf-8")):
            relations[row["relation"]].append(row["record"])

    core = {
        "schema_version": SCHEMA_VERSION,
        "source_schema_version": financial["schema_version"],
        "source_content_hash": financial.get("content_hash"),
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
            "counts": {
                "source_observations": len(financial.get("observations", [])),
                "fact_observations": len(facts["fact_observation"]),
                "source_derived_metrics": len(financial.get("derived_metrics", [])),
                "fact_derived_metrics": len(facts["fact_derived_metric"]),
                "source_evaluations": len(financial.get("evaluations", [])),
                "fact_evaluations": len(facts["fact_evaluation"]),
                "source_evidence_edges": len(financial.get("evidence_edges", [])),
                "fact_evidence_edges": len(facts["fact_evidence_edge"]),
                **{name: len(rows) for name, rows in dimensions.items()},
            },
        },
    }
    return {**core, "content_hash": canonical_hash(core)}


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


def publish_star(financial: dict[str, Any]) -> None:
    star = build_star(financial)

    counts = star["audit"]["counts"]
    parity = (
        counts["source_observations"] == counts["fact_observations"]
        and counts["source_derived_metrics"] == counts["fact_derived_metrics"]
        and counts["source_evaluations"] == counts["fact_evaluations"]
        and counts["source_evidence_edges"] == counts["fact_evidence_edges"]
    )
    if not parity:
        raise AssertionError(f"star schema source/fact parity failed: {counts}")

    STAR_PATH.parent.mkdir(parents=True, exist_ok=True)
    STAR_PATH.write_text(
        json.dumps(star, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    write_star_sqlite(star)
    print(
        "financial_star_schema="
        f"observations={counts['fact_observations']} "
        f"derived_metrics={counts['fact_derived_metrics']} "
        f"evaluations={counts['fact_evaluations']} "
        f"hash={star['content_hash']}"
    )

def main() -> None:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--with-star", action="store_true", help="Publish the database and its analysis tables")
    mode.add_argument("--star-only", action="store_true", help="Rebuild analysis tables from a saved financial database")
    mode.add_argument("--annual-analysis", action="store_true", help="Publish the Kioxia annual EDINET DB analysis")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.annual_analysis:
        input_path, output_path = args.input or ANNUAL_INPUT, args.output or ANNUAL_OUTPUT
        source_path = str(input_path.relative_to(ROOT)) if input_path.is_relative_to(ROOT) else str(input_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(build_annual_analysis(load(input_path), source_path), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return
    if args.input is not None or args.output is not None:
        parser.error("--input and --output require --annual-analysis")
    if args.star_only:
        publish_star(load(JSON_PATH))
        return
    payload = publish_database()
    if args.with_star:
        publish_star(payload)


if __name__ == "__main__":
    main()
