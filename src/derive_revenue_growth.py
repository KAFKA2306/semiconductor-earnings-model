#!/usr/bin/env python3
"""Collect verified SEC revenue actuals and publish dbt-derived growth."""

from __future__ import annotations

import argparse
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
DURATION_OUTPUT = LEDGER_DIR / "verified_revenue_growth_duration_audit_latest.json"
GROWTH_OUTPUTS = {
    "persisted": LEDGER_DIR / "verified_revenue_persisted_growth_latest.json",
    "yoy": LEDGER_DIR / "verified_revenue_growth_latest.json",
    "qoq": LEDGER_DIR / "verified_revenue_qoq_latest.json",
}


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_ndjson(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def select_duration_rows(metrics: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    if not metrics:
        return []
    with TemporaryDirectory(prefix="verified-revenue-") as temp:
        work = Path(temp)
        source, output = work / "candidates.ndjson", work / "actuals.json"
        with source.open("w", encoding="utf-8") as sink:
            for metric_ordinal, (metric, rows) in enumerate(metrics):
                for row_ordinal, row in enumerate(rows):
                    value = row.get("val")
                    if not isinstance(value, (int, float)):
                        continue
                    start, end = sec_fact_date(row.get("start")), sec_fact_date(row.get("end"))
                    value_key = value.as_integer_ratio() if isinstance(value, float) else (int(value), 1)
                    sink.write(json.dumps({
                        "metric_ordinal": metric_ordinal, "row_ordinal": row_ordinal,
                        "company_id": metric.get("company_id"), "concept": metric.get("concept"),
                        "start_raw": row.get("start"), "end_raw": row.get("end"),
                        "start_date": start.isoformat() if start else None,
                        "end_date": end.isoformat() if end else None, "value_key": str(value_key),
                        "accession": row.get("accn"), "form": row.get("form"),
                    }) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "int_sec_verified_revenue_durations", "--vars", json.dumps({
                 "verified_revenue_duration_input": str(source), "verified_revenue_duration_export": str(output),
             })],
            cwd=ROOT / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "actuals.duckdb")},
            stdout=sys.stderr,
        )
        return json.loads(output.read_text(encoding="utf-8"))


def build_actuals(metrics_doc: dict[str, Any], lineage_doc: dict[str, Any], payloads_by_url: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    eligible: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    metrics = metrics_doc.get("metrics", [])
    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues") or metrics_doc.get("verified_metrics_total") != len(metrics):
        return [], [{"code": "VERIFIED_REVENUE_NOT_PASS"}]
    if lineage_doc.get("status") != "PASS" or lineage_doc.get("issues") or lineage_doc.get("checked_metrics_total") != len(metrics):
        return [], [{"code": "VERIFIED_REVENUE_LINEAGE_NOT_PASS"}]

    for metric in metrics:
        source_url = str(metric.get("source_url") or "")
        parsed = urlparse(source_url)
        if metric.get("metric") != "revenue" or metric.get("unit") != "USD" or metric.get("taxonomy") != "us-gaap" or parsed.scheme != "https" or parsed.netloc != "data.sec.gov" or not parsed.path.startswith("/api/xbrl/companyfacts/CIK"):
            issues.append({"code": "UNSAFE_CURRENT_METRIC", "event_id": metric.get("event_id")})
            continue
        payload = payloads_by_url.get(source_url)
        if payload is None:
            issues.append({"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": metric.get("event_id")})
            continue
        concept = metric.get("concept")
        rows = payload.get("facts", {}).get("us-gaap", {}).get(concept, {}).get("units", {}).get("USD", [])
        if not isinstance(rows, list):
            issues.append({"code": "MISSING_REVENUE_FACTS", "event_id": metric.get("event_id")})
            continue
        eligible.append((metric, rows))

    actuals = []
    for selected in select_duration_rows(eligible):
        metric, rows = eligible[selected["metric_ordinal"]]
        row = rows[selected["row_ordinal"]]
        actuals.append({
            "schema_version": "verified-revenue-actual.v1",
            "company_id": metric.get("company_id"), "ticker": metric.get("ticker"),
            "metric": "revenue", "value": row["val"], "unit": "USD", "taxonomy": "us-gaap", "concept": metric.get("concept"),
            "period_start": row.get("start"), "period_end": row.get("end"), "duration_days": selected["duration_days"],
            "accession_number": row.get("accn"), "document_type": row.get("form"), "fiscal_year": row.get("fy"),
            "fiscal_period": row.get("fp"), "filed": row.get("filed"), "frame": row.get("frame"),
            "source": "SEC Company Facts API", "source_url": str(metric.get("source_url") or ""),
        })
    return actuals, issues


def select_periods(metrics: list[dict[str, Any]], actuals: list[dict[str, Any]], *, live_sec: bool = False) -> list[dict[str, Any]]:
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
                 "revenue_growth_live_sec": live_sec,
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
                    "fiscal_period": row.get("fp"),
                    "value": val, "raw": row,
                })
        available.append({**metric, "source_group": groups[key], "requested_growth_type": growth_type, "input_index": index})
    return {row["metric_record"]["input_index"]: row for row in select_periods(available, facts, live_sec=True)} if available else {}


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


def derive_yoy(
    metrics_doc: dict[str, Any],
    lineage_doc: dict[str, Any],
    payloads_by_url: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    growth: list[dict[str, Any]] = []
    not_calculated: list[dict[str, Any]] = []
    metrics = metrics_doc.get("metrics", [])

    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues"):
        issues.append({"code": "VERIFIED_REVENUE_NOT_PASS"})
    if lineage_doc.get("status") != "PASS" or lineage_doc.get("issues"):
        issues.append({"code": "VERIFIED_REVENUE_LINEAGE_NOT_PASS"})
    if metrics_doc.get("verified_metrics_total") != len(metrics):
        issues.append({"code": "VERIFIED_REVENUE_COUNT_MISMATCH"})
    if lineage_doc.get("checked_metrics_total") != len(metrics):
        issues.append({"code": "LINEAGE_COUNT_MISMATCH"})

    selections = select_sec_periods(metrics, payloads_by_url, "YoY")
    for metric_index, metric in enumerate(metrics):
        event_id = metric.get("event_id")
        source_url = metric.get("source_url")
        if not sec_metric_is_eligible(metric, "YoY"):
            issues.append({"code": "UNSAFE_CURRENT_METRIC", "event_id": event_id})
            continue
        payload = payloads_by_url.get(source_url)
        if payload is None:
            issues.append({"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": event_id})
            continue

        choice = selections[metric_index]
        if choice["issue_code"] == "AMBIGUOUS_CURRENT_PERSISTED_ACTUAL":
            issues.append({"code": "AMBIGUOUS_CURRENT_DURATION_FACT", "event_id": event_id, "count": choice["issue_count"]})
            continue
        if choice["gap_reason"]:
            reason = choice["gap_reason"] if choice["gap_reason"] == "CURRENT_FACT_NOT_STANDALONE_QUARTER" else "NO_COMPARABLE_PRIOR_YEAR_FACT_IN_SAME_FILING"
            not_calculated.append({"event_id": event_id, "growth_type": "YoY", "reason": reason})
            continue
        if choice["issue_count"] is not None:
            issues.append({"code": "AMBIGUOUS_PRIOR_YEAR_FACT", "event_id": event_id, "count": choice["issue_count"]})
            continue
        if choice["percent"] is None:
            issues.append({"code": "ZERO_PRIOR_VALUE", "event_id": event_id})
            continue

        current = choice["current_fact"]["raw"]
        prior = choice["prior_fact"]["raw"]
        yoy = choice["percent"]
        growth.append({
            "event_id": event_id,
            "company_id": metric.get("company_id"),
            "ticker": metric.get("ticker"),
            "metric": "revenue",
            "growth_type": "YoY",
            "current_value": metric.get("value"),
            "prior_value": prior["val"],
            "unit": "USD",
            "current_period_start": current.get("start"),
            "current_period_end": current.get("end"),
            "prior_period_start": prior.get("start"),
            "prior_period_end": prior.get("end"),
            "yoy_percent": float(yoy),
            "accession_number": metric.get("accession_number"),
            "document_type": metric.get("document_type"),
            "taxonomy": "us-gaap",
            "concept": metric.get("concept"),
            "source_url": source_url,
            "verification": "current and prior-year revenue are duration facts in the same SEC filing accession, same form/concept/unit, with period ends 350-380 days apart and durations within 7 days",
        })

    return {
        "schema_version": "verified-revenue-growth.v1",
        "run_at": iso_now(),
        "eligible_metrics_total": len(metrics),
        "calculated_yoy_total": len(growth),
        "growth": growth,
        "not_calculated": not_calculated,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "YoY is persisted only from comparable revenue duration facts contained in the same SEC filing accession; missing comparables produce no value, ambiguity fails closed, and QoQ remains uncomputed until an equally strict quarter-duration contract is implemented.",
    }


def derive_qoq(
    metrics_doc: dict[str, Any],
    lineage_doc: dict[str, Any],
    payloads_by_url: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    growth: list[dict[str, Any]] = []
    not_calculated: list[dict[str, Any]] = []
    metrics = metrics_doc.get("metrics", [])

    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues"):
        issues.append({"code": "VERIFIED_REVENUE_NOT_PASS"})
    if lineage_doc.get("status") != "PASS" or lineage_doc.get("issues"):
        issues.append({"code": "VERIFIED_REVENUE_LINEAGE_NOT_PASS"})
    if metrics_doc.get("verified_metrics_total") != len(metrics):
        issues.append({"code": "VERIFIED_REVENUE_COUNT_MISMATCH"})
    if lineage_doc.get("checked_metrics_total") != len(metrics):
        issues.append({"code": "LINEAGE_COUNT_MISMATCH"})

    selections = select_sec_periods(metrics, payloads_by_url, "QoQ")
    for metric_index, metric in enumerate(metrics):
        event_id = metric.get("event_id")
        source_url = metric.get("source_url")
        if not sec_metric_is_eligible(metric, "QoQ"):
            issues.append({"code": "UNSAFE_CURRENT_METRIC", "event_id": event_id})
            continue

        payload = payloads_by_url.get(source_url)
        if payload is None:
            issues.append({"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": event_id})
            continue

        choice = selections[metric_index]
        if choice["issue_code"] == "AMBIGUOUS_CURRENT_PERSISTED_ACTUAL":
            issues.append({"code": "AMBIGUOUS_CURRENT_DURATION_FACT", "event_id": event_id, "count": choice["issue_count"]})
            continue
        if choice["gap_reason"]:
            reason = choice["gap_reason"] if choice["gap_reason"] == "CURRENT_FACT_NOT_STANDALONE_QUARTER" else "NO_COMPARABLE_PRIOR_QUARTER_FACT"
            not_calculated.append({"event_id": event_id, "growth_type": "QoQ", "reason": reason})
            continue
        if choice["issue_count"] is not None:
            issues.append({"code": "AMBIGUOUS_PRIOR_QUARTER_FACT", "event_id": event_id, "count": choice["issue_count"]})
            continue
        if choice["percent"] is None:
            issues.append({"code": "ZERO_PRIOR_VALUE", "event_id": event_id})
            continue

        current = choice["current_fact"]["raw"]
        prior = choice["prior_fact"]["raw"]
        qoq = choice["percent"]
        growth.append(
            {
                "event_id": event_id,
                "company_id": metric.get("company_id"),
                "ticker": metric.get("ticker"),
                "metric": "revenue",
                "growth_type": "QoQ",
                "current_value": metric.get("value"),
                "prior_value": prior["val"],
                "unit": "USD",
                "current_period_start": current.get("start"),
                "current_period_end": current.get("end"),
                "prior_period_start": prior.get("start"),
                "prior_period_end": prior.get("end"),
                "qoq_percent": float(qoq),
                "accession_number": metric.get("accession_number"),
                "document_type": metric.get("document_type"),
                "taxonomy": "us-gaap",
                "concept": metric.get("concept"),
                "source_url": source_url,
                "verification": "current and prior revenue are standalone quarter-duration facts from SEC Company Facts using the same us-gaap concept and USD unit; period ends are 70-110 days apart and durations differ by at most 7 days",
            }
        )

    return {
        "schema_version": "verified-revenue-qoq.v1",
        "run_at": iso_now(),
        "eligible_metrics_total": len(metrics),
        "calculated_qoq_total": len(growth),
        "growth": growth,
        "not_calculated": not_calculated,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "QoQ is persisted only for comparable standalone quarter-duration us-gaap revenue facts from the primary SEC Company Facts payload; missing comparables produce no value and ambiguity fails closed.",
    }


def audit_growth(doc: dict[str, Any]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    growth = doc.get("growth")
    if not isinstance(growth, list):
        growth = []
        issues.append({"code": "GROWTH_NOT_LIST"})

    if doc.get("status") != "PASS" or doc.get("issues"):
        issues.append({"code": "GROWTH_ARTIFACT_NOT_PASS"})
    if doc.get("schema_version") != "verified-revenue-growth.v1":
        issues.append({"code": "UNEXPECTED_SCHEMA_VERSION"})
    if doc.get("calculated_yoy_total") != len(growth):
        issues.append({"code": "CALCULATED_COUNT_MISMATCH"})

    candidates: list[dict[str, Any]] = []
    for ordinal, row in enumerate(growth):
        item = {"ordinal": ordinal, "event_id": row.get("event_id") if isinstance(row, dict) else None}
        candidates.append(item)
        if not isinstance(row, dict):
            item["guard_code"] = "GROWTH_ROW_NOT_OBJECT"
            continue

        parsed = urlparse(str(row.get("source_url") or ""))
        if (
            row.get("growth_type") != "YoY"
            or row.get("metric") != "revenue"
            or row.get("unit") != "USD"
            or row.get("taxonomy") != "us-gaap"
            or row.get("document_type") not in {"10-K", "10-Q"}
            or not row.get("accession_number")
            or parsed.scheme != "https"
            or parsed.netloc != "data.sec.gov"
            or not parsed.path.startswith("/api/xbrl/companyfacts/CIK")
        ):
            item["guard_code"] = "UNSAFE_GROWTH_PROVENANCE"
            continue

        for slot in ("current_start", "current_end", "prior_start", "prior_end"):
            side, bound = slot.split("_")
            parsed_date = sec_fact_date(row.get(f"{side}_period_{bound}"))
            item[slot] = parsed_date.isoformat() if parsed_date else None

    if candidates:
        if __package__:
            from .build_earnings_ledger_publication import _dbt_export
        else:
            from build_earnings_ledger_publication import _dbt_export
        with TemporaryDirectory(prefix="revenue-yoy-duration-") as directory:
            work = Path(directory)
            source, output = work / "growth.ndjson", work / "report.json"
            source.write_text("".join(json.dumps(row) + "\n" for row in candidates), encoding="utf-8")
            _dbt_export("mart_verified_revenue_yoy_duration_audit", work,
                        verified_growth_audit_input=str(source), verified_growth_audit_export=str(output))
            report, = load_json(output)
        checked = report["checked"]
        issues.extend(report["issues"])
    else:
        checked = 0

    for row in doc.get("not_calculated", []):
        if isinstance(row, dict) and any(key in row for key in ("yoy_percent", "current_value", "prior_value")):
            issues.append({"code": "UNCALCULATED_ROW_CONTAINS_GROWTH_VALUE", "event_id": row.get("event_id")})

    return {
        "schema_version": "verified-revenue-growth-duration-audit.v1",
        "run_at": iso_now(),
        "growth_rows_total": len(growth),
        "checked_growth_rows_total": checked,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": {
            "same_primary_sec_companyfacts_provenance_required": True,
            "yoy_period_end_gap_days": [350, 380],
            "maximum_duration_difference_days": 7,
            "non_positive_durations_rejected": True,
            "uncalculated_rows_must_not_contain_values": True,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("actuals", "audit-yoy-duration", *GROWTH_OUTPUTS))
    mode = parser.parse_args().mode
    if mode == "audit-yoy-duration":
        result = audit_growth(load_json(GROWTH_OUTPUTS["yoy"]))
        DURATION_OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] == "PASS" else 1
    metrics_doc = load_json(METRICS_PATH)
    lineage_doc = load_json(LINEAGE_PATH)
    if mode == "persisted":
        result = derive_persisted_growth(
            metrics_doc, lineage_doc, load_json(MANIFEST_PATH), load_ndjson(ACTUALS_PATH),
        )
    else:
        if __package__:
            from .extract_verified_sec import request_json
        else:
            from extract_verified_sec import request_json

        user_agent = os.environ.get("SEC_USER_AGENT", "")
        payloads: dict[str, dict[str, Any]] = {}
        for metric in metrics_doc.get("metrics", []):
            source_url = str(metric.get("source_url") or "")
            if source_url and source_url not in payloads:
                if not user_agent.strip():
                    raise RuntimeError("SEC_USER_AGENT must not be empty")
                parsed = urlparse(source_url)
                if parsed.scheme != "https" or parsed.netloc != "data.sec.gov" or not parsed.path.startswith("/api/xbrl/companyfacts/CIK"):
                    raise RuntimeError(f"non-primary SEC Company Facts URL rejected: {source_url}")
                payloads[source_url] = request_json(source_url, user_agent)
        if mode == "actuals":
            actuals, issues = build_actuals(metrics_doc, lineage_doc, payloads)
            ACTUALS_PATH.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in actuals), encoding="utf-8")
            manifest = {"schema_version": "verified-revenue-actuals-manifest.v1", "run_at": iso_now(), "actuals_total": len(actuals), "issues": issues, "status": "PASS" if not issues else "FAIL", "contract": "Growth calculations consume this persisted multi-period actual ledger; SEC Company Facts is fetched only by the ledger builder."}
            MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(manifest, ensure_ascii=False))
            return 0 if manifest["status"] == "PASS" else 1
        derive = derive_yoy if mode == "yoy" else derive_qoq
        result = derive(metrics_doc, lineage_doc, payloads)
    GROWTH_OUTPUTS[mode].write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
