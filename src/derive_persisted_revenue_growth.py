#!/usr/bin/env python3
"""Derive deterministic QoQ/YoY using only the persisted verified revenue actual ledger."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
LEDGER_DIR = ROOT / "data" / "earnings_ledger"
METRICS_PATH = LEDGER_DIR / "verified_revenue_latest.json"
LINEAGE_PATH = LEDGER_DIR / "verified_revenue_lineage_audit_latest.json"
ACTUALS_PATH = LEDGER_DIR / "verified_revenue_actuals.ndjson"
MANIFEST_PATH = LEDGER_DIR / "verified_revenue_actuals_manifest.json"
OUTPUT_PATH = LEDGER_DIR / "verified_revenue_persisted_growth_latest.json"


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_ndjson(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def select_periods(metrics: list[dict[str, Any]], actuals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    with TemporaryDirectory(prefix="revenue-growth-") as temp:
        root = Path(temp)
        source = root / "input.ndjson"
        output = root / "growth.json"
        with source.open("w", encoding="utf-8") as port:
            for kind, rows in (("metric", metrics), ("actual", actuals)):
                for ordinal, record in enumerate(rows):
                    port.write(json.dumps({"kind": kind, "ordinal": ordinal, "record": record}) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(root), "--log-path", str(root),
             "--select", "int_persisted_revenue_growth", "--vars", json.dumps({
                 "persisted_revenue_growth_input": str(source),
                 "persisted_revenue_growth_export": str(output),
             })],
            cwd=ROOT / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(root / "growth.duckdb")},
            stdout=sys.stderr,
        )
        return json.loads(output.read_text(encoding="utf-8"))


def sec_fact_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def sec_metric_is_eligible(metric: dict[str, Any], growth_type: str) -> bool:
    source_url = metric.get("source_url")
    if not isinstance(source_url, str):
        return False
    parsed = urlparse(source_url)
    return (metric.get("metric") == "revenue" and metric.get("unit") == "USD"
            and metric.get("taxonomy") == "us-gaap" and isinstance(metric.get("value"), (int, float))
            and (growth_type != "QoQ" or metric.get("document_type") in {"10-Q", "10-K"})
            and parsed.scheme == "https" and parsed.netloc == "data.sec.gov"
            and parsed.path.startswith("/api/xbrl/companyfacts/CIK"))


def select_sec_periods(metrics: list[dict[str, Any]], payloads: dict[str, dict[str, Any]], growth_type: str) -> dict[int, dict[str, Any]]:
    available = []
    facts = []
    groups: dict[tuple[Any, Any, Any], str] = {}
    for index, metric in enumerate(metrics):
        source_url = metric.get("source_url")
        if not sec_metric_is_eligible(metric, growth_type):
            continue
        payload = payloads.get(source_url)
        if payload is None:
            continue
        company, concept = metric.get("company_id"), metric.get("concept")
        key = (source_url, company, concept)
        if key not in groups:
            group = groups[key] = str(len(groups))
            units = payload.get("facts", {}).get("us-gaap", {}).get(concept, {}).get("units", {}).get("USD", [])
            for row in units if isinstance(units, list) else ():
                start, end = sec_fact_date(row.get("start")), sec_fact_date(row.get("end"))
                val = row.get("val")
                if start is None or end is None or not isinstance(val, (int, float)):
                    continue
                facts.append({
                    "company_id": company, "concept": concept, "unit": "USD", "source_group": group,
                    "accession_number": row.get("accn"), "document_type": row.get("form"),
                    "period_start": start.isoformat(), "period_end": end.isoformat(),
                    "duration_days": (end - start).days, "fiscal_period": row.get("fp"),
                    "value": val, "raw": row,
                })
        available.append({**metric, "source_group": groups[key], "requested_growth_type": growth_type, "input_index": index})
    return {row["metric_record"]["input_index"]: row for row in select_periods(available, facts)} if available else {}


def derive_persisted_growth(metrics_doc: dict[str, Any], lineage_doc: dict[str, Any], manifest: dict[str, Any], actuals: list[dict[str, Any]]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    growth: list[dict[str, Any]] = []
    not_calculated: list[dict[str, Any]] = []
    metrics = metrics_doc.get("metrics", [])
    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues") or metrics_doc.get("verified_metrics_total") != len(metrics):
        issues.append({"code": "VERIFIED_REVENUE_NOT_PASS"})
    if lineage_doc.get("status") != "PASS" or lineage_doc.get("issues") or lineage_doc.get("checked_metrics_total") != len(metrics):
        issues.append({"code": "VERIFIED_REVENUE_LINEAGE_NOT_PASS"})
    if manifest.get("status") != "PASS" or manifest.get("issues") or manifest.get("actuals_total") != len(actuals):
        issues.append({"code": "PERSISTED_ACTUALS_NOT_PASS"})

    for row in actuals:
        parsed = urlparse(str(row.get("source_url") or ""))
        if row.get("schema_version") != "verified-revenue-actual.v1" or row.get("metric") != "revenue" or row.get("unit") != "USD" or row.get("taxonomy") != "us-gaap" or parsed.scheme != "https" or parsed.netloc != "data.sec.gov" or not parsed.path.startswith("/api/xbrl/companyfacts/CIK") or not isinstance(row.get("value"), (int, float)) or not isinstance(row.get("duration_days"), int):
            issues.append({"code": "UNSAFE_PERSISTED_ACTUAL", "company_id": row.get("company_id"), "period_end": row.get("period_end")})

    for row in select_periods(metrics, actuals):
        metric = row["metric_record"]
        event_id, growth_type = metric.get("event_id"), row["growth_type"]
        if row["issue_code"]:
            issue = {"code": row["issue_code"], "event_id": event_id}
            if row["issue_count"] is not None:
                issue["count"] = row["issue_count"]
            elif row["issue_code"] == "ZERO_OR_INVALID_PRIOR_VALUE":
                issue["growth_type"] = growth_type
            issues.append(issue)
        elif row["gap_reason"]:
            not_calculated.append({"event_id": event_id, "growth_type": growth_type, "reason": row["gap_reason"]})
        else:
            cur, prior = row["current_fact"], row["prior_fact"]
            item = {"event_id": event_id, "company_id": metric.get("company_id"), "ticker": metric.get("ticker"), "metric": "revenue", "growth_type": growth_type, "current_value": cur["value"], "prior_value": prior["value"], "unit": "USD", "current_period_start": cur["period_start"], "current_period_end": cur["period_end"], "prior_period_start": prior["period_start"], "prior_period_end": prior["period_end"], "taxonomy": "us-gaap", "concept": metric.get("concept"), "source_url": cur["source_url"], "actuals_ledger": "data/earnings_ledger/verified_revenue_actuals.ndjson", "verification": "current and prior values were joined from the persisted verified revenue actual ledger; this comparator performs no network access"}
            item["qoq_percent" if growth_type == "QoQ" else "yoy_percent"] = row["percent"]
            growth.append(item)

    return {"schema_version": "verified-revenue-persisted-growth.v1", "run_at": iso_now(), "eligible_metrics_total": len(metrics), "calculated_growth_total": len(growth), "growth": growth, "not_calculated": not_calculated, "issues": issues, "status": "PASS" if not issues else "FAIL", "contract": "QoQ/YoY compares persisted verified actuals only. The comparator has no HTTP client and missing/ambiguous comparables produce no fabricated value."}


def main() -> int:
    result = derive_persisted_growth(load_json(METRICS_PATH), load_json(LINEAGE_PATH), load_json(MANIFEST_PATH), load_ndjson(ACTUALS_PATH))
    OUTPUT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
