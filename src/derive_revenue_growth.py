#!/usr/bin/env python3
"""Collect verified SEC revenue actuals and publish dbt-derived growth."""

from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlparse

if __package__:
    from .build_earnings_ledger_publication import _dbt_export
else:
    from build_earnings_ledger_publication import _dbt_export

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


def project_actuals(metrics: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> list[dict[str, Any]]:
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
                    value_key = value.as_integer_ratio() if isinstance(value, float) else (int(value), 1)
                    sink.write(json.dumps({
                        "metric_ordinal": metric_ordinal, "row_ordinal": row_ordinal,
                        "company_id": metric.get("company_id"),
                        "entity_id": metric.get("entity_id"),
                        "concept": metric.get("concept"),
                        "ticker": metric.get("ticker"),
                        "unit": metric.get("unit") or "USD",
                        "taxonomy": metric.get("taxonomy") or "us-gaap",
                        "source_url": str(metric.get("source_url") or ""),
                        "value_key": str(value_key),
                        "fact": row,
                    }) + "\n")
        _dbt_export(
            "int_sec_verified_revenue_durations", work,
            verified_revenue_duration_input=str(source),
            verified_revenue_duration_export=str(output),
        )
        return [item["record"] for item in json.loads(output.read_text(encoding="utf-8"))]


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

    return project_actuals(eligible), issues


def merge_actuals(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Preserve verified historical Company Facts rows across incremental event runs."""
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    issues: list[dict[str, Any]] = []
    for row in [*existing, *incoming]:
        key = (
            row.get("company_id"), row.get("concept"), row.get("accession_number"),
            row.get("period_start"), row.get("period_end"), row.get("unit"),
        )
        if any(value in (None, "") for value in key):
            issues.append({"code": "ACTUAL_MISSING_MERGE_KEY", "company_id": row.get("company_id")})
            continue
        previous = merged.get(key)
        if previous is not None and previous.get("value") != row.get("value"):
            issues.append({
                "code": "ACTUAL_CONFLICTING_VALUES",
                "company_id": row.get("company_id"),
                "accession_number": row.get("accession_number"),
                "period_end": row.get("period_end"),
                "concept": row.get("concept"),
            })
            continue
        # Preserve the canonical row on replay, but enrich older rows when a verified
        # backfill supplies the Company Facts payload hash and evidence identifier.
        if previous is None:
            merged[key] = row
        elif row.get("source_payload_sha256") and not previous.get("source_payload_sha256"):
            merged[key] = {**previous, **row}
    return sorted(merged.values(), key=lambda row: (
        str(row.get("company_id", "")), str(row.get("period_end", "")),
        str(row.get("accession_number", "")), str(row.get("concept", "")),
    )), issues


def select_periods(metrics: list[dict[str, Any]], actuals: list[dict[str, Any]], *, live_sec: bool = False) -> list[dict[str, Any]]:
    with TemporaryDirectory(prefix="revenue-growth-") as temp:
        root = Path(temp)
        source = root / "input.ndjson"
        output = root / "growth.json"
        with source.open("w", encoding="utf-8") as port:
            for kind, rows in (("metric", metrics), ("actual", actuals)):
                for ordinal, record in enumerate(rows):
                    port.write(json.dumps({"kind": kind, "ordinal": ordinal, "record": record}) + "\n")
        _dbt_export(
            "int_persisted_revenue_growth", root,
            persisted_revenue_growth_input=str(source),
            persisted_revenue_growth_export=str(output),
            revenue_growth_live_sec=live_sec,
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


def select_sec_periods(
    metrics: list[dict[str, Any]], payloads: dict[str, dict[str, Any]], growth_types: tuple[str, ...],
) -> dict[str, dict[int, dict[str, Any]]]:
    available = []
    facts = []
    results: dict[str, dict[int, dict[str, Any]]] = {growth_type: {} for growth_type in growth_types}
    result_slots: list[tuple[str, int]] = []
    seen: set[tuple[str, Any, Any]] = set()
    for index, metric in enumerate(metrics):
        source_url = metric.get("source_url")
        accepted = False
        for growth_type in growth_types:
            if not sec_metric_is_eligible(metric, growth_type):
                code = "UNSAFE_CURRENT_METRIC"
            elif payloads.get(source_url) is None:
                code = "MISSING_COMPANYFACTS_PAYLOAD"
            else:
                accepted = True
                available.append({**metric, "requested_growth_type": growth_type, "input_index": len(result_slots)})
                result_slots.append((growth_type, index))
                continue
            results[growth_type][index] = {"kind": "issues", "record": {"code": code, "event_id": metric.get("event_id")}}
        if not accepted:
            continue
        payload = payloads[source_url]
        company, concept = metric.get("company_id"), metric.get("concept")
        key = (source_url, company, concept)
        if key not in seen:
            seen.add(key)
            units = payload.get("facts", {}).get("us-gaap", {}).get(concept, {}).get("units", {}).get("USD", [])
            for row in units if isinstance(units, list) else ():
                facts.append({
                    "company_id": company, "concept": concept, "unit": "USD", "source_url": source_url,
                    "raw": row,
                })
    if available:
        for row in select_periods(available, facts, live_sec=True):
            growth_type, index = result_slots[row["input_index"]]
            results[growth_type][index] = row
    return results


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
        if (
            row.get("schema_version") != "verified-revenue-actual.v1"
            or row.get("metric") != "revenue"
            or row.get("unit") not in {"USD", "EUR", "TWD"}
            or row.get("taxonomy") not in {"us-gaap", "ifrs-full"}
            or parsed.scheme != "https"
            or parsed.netloc != "data.sec.gov"
            or not parsed.path.startswith("/api/xbrl/companyfacts/CIK")
            or not isinstance(row.get("value"), (int, float))
            or not isinstance(row.get("duration_days"), int)
        ):
            issues.append({"code": "UNSAFE_PERSISTED_ACTUAL", "company_id": row.get("company_id"), "period_end": row.get("period_end")})

    output = {"issues": issues, "not_calculated": not_calculated, "growth": growth}
    for row in select_periods(metrics, actuals):
        output[row["kind"]].append(row["record"])

    return {"schema_version": "verified-revenue-persisted-growth.v1", "run_at": iso_now(), "eligible_metrics_total": len(metrics), "calculated_growth_total": len(growth), "growth": growth, "not_calculated": not_calculated, "issues": issues, "status": "PASS" if not issues else "FAIL", "contract": "QoQ/YoY compares persisted verified actuals only. The comparator has no HTTP client and missing/ambiguous comparables produce no fabricated value."}


def derive_live_growth(
    metrics_doc: dict[str, Any],
    lineage_doc: dict[str, Any],
    payloads_by_url: dict[str, dict[str, Any]],
    growth_type: str,
    *,
    selections: dict[int, dict[str, Any]] | None = None,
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

    output = {"issues": issues, "not_calculated": not_calculated, "growth": growth}
    if selections is None:
        selections = select_sec_periods(metrics, payloads_by_url, (growth_type,))[growth_type]
    for index in range(len(metrics)):
        row = selections[index]
        output[row["kind"]].append(row["record"])

    if growth_type == "YoY":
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


def derive_yoy(
    metrics_doc: dict[str, Any],
    lineage_doc: dict[str, Any],
    payloads_by_url: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return derive_live_growth(metrics_doc, lineage_doc, payloads_by_url, "YoY")


def derive_qoq(
    metrics_doc: dict[str, Any],
    lineage_doc: dict[str, Any],
    payloads_by_url: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return derive_live_growth(metrics_doc, lineage_doc, payloads_by_url, "QoQ")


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

    candidates.extend(
        {"ordinal": ordinal, "not_calculated": True, "uncomputed": row}
        for ordinal, row in enumerate(doc.get("not_calculated", []), start=len(growth))
    )
    if candidates:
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


def collect_companyfacts(metrics_doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    from src.io.get import request_json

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
    return payloads


def run_mode(
    mode: str,
    inputs: tuple[dict[str, Any], dict[str, Any]] | None = None,
    payloads: dict[str, dict[str, Any]] | None = None,
    *,
    live_selections: dict[int, dict[str, Any]] | None = None,
) -> int:
    if mode == "audit-yoy-duration":
        result = audit_growth(load_json(GROWTH_OUTPUTS["yoy"]))
        DURATION_OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] == "PASS" else 1
    metrics_doc, lineage_doc = inputs if inputs is not None else (load_json(METRICS_PATH), load_json(LINEAGE_PATH))
    if mode == "persisted":
        result = derive_persisted_growth(
            metrics_doc, lineage_doc, load_json(MANIFEST_PATH), load_ndjson(ACTUALS_PATH),
        )
    else:
        if payloads is None:
            payloads = collect_companyfacts(metrics_doc)
        if mode == "actuals":
            actuals, issues = build_actuals(metrics_doc, lineage_doc, payloads)
            previous_manifest = load_json(MANIFEST_PATH) if MANIFEST_PATH.exists() else {}
            actuals, merge_issues = merge_actuals(load_ndjson(ACTUALS_PATH), actuals)
            issues.extend(merge_issues)
            ACTUALS_PATH.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in actuals), encoding="utf-8")
            manifest = {"schema_version": "verified-revenue-actuals-manifest.v1", "run_at": iso_now(), "actuals_total": len(actuals), "issues": issues, "backfill_sources": previous_manifest.get("backfill_sources", []), "status": "PASS" if not issues else "FAIL", "contract": "Growth calculations consume this persisted multi-period actual ledger; SEC Company Facts is fetched only by the ledger builder."}
            MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(manifest, ensure_ascii=False))
            return 0 if manifest["status"] == "PASS" else 1
        result = derive_live_growth(metrics_doc, lineage_doc, payloads,
                                    "YoY" if mode == "yoy" else "QoQ", selections=live_selections)
    GROWTH_OUTPUTS[mode].write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("batch", "actuals", "audit-yoy-duration", *GROWTH_OUTPUTS))
    mode = parser.parse_args().mode
    if mode != "batch":
        return run_mode(mode)
    inputs = (load_json(METRICS_PATH), load_json(LINEAGE_PATH))
    payloads = collect_companyfacts(inputs[0])
    for step in ("actuals", "persisted"):
        if code := run_mode(step, inputs, payloads):
            return code
    selections = select_sec_periods(inputs[0].get("metrics", []), payloads, ("YoY", "QoQ"))
    for step, growth_type in (("yoy", "YoY"), ("audit-yoy-duration", None), ("qoq", "QoQ")):
        if code := run_mode(step, inputs, payloads,
                            live_selections=selections[growth_type] if growth_type else None):
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
