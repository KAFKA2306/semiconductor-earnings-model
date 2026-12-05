#!/usr/bin/env python3
"""Build a deterministic analytical star schema from Financial Database v3."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).parents[1]
INPUT_PATH = ROOT / "site/public/api/v3/financial-database/index.json"
OUTPUT_PATH = ROOT / "site/public/api/v3/financial-database/star-schema.json"
SQLITE_PATH = ROOT / "site/public/api/v3/financial-database/financial.db"
SCHEMA_VERSION = "financial-star-schema.v1"


def canonical_hash(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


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


def write_sqlite(star: dict[str, Any]) -> None:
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


def main() -> None:
    financial = json.loads(INPUT_PATH.read_text(encoding="utf-8"))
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

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(star, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    write_sqlite(star)
    print(
        "financial_star_schema="
        f"observations={counts['fact_observations']} "
        f"derived_metrics={counts['fact_derived_metrics']} "
        f"evaluations={counts['fact_evaluations']} "
        f"hash={star['content_hash']}"
    )


if __name__ == "__main__":
    main()
