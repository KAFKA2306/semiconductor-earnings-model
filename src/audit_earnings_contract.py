"""Fail-closed checks for the official earnings ledger and its public outputs."""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.parse
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import parse_qs, urlparse

try:
    from src.sec_bulk import API_URLS as SEC_API_URLS, request_json
except ModuleNotFoundError as exc:
    if exc.name != "src":
        raise
    from sec_bulk import API_URLS as SEC_API_URLS, request_json

ROOT = Path(__file__).resolve().parents[1]
LEDGER_DIR = ROOT / "data" / "earnings_ledger"
EVENTS_PATH = LEDGER_DIR / "events.ndjson"
PUBLISHED_AT_OUTPUT = LEDGER_DIR / "published_at_audit_latest.json"
REJECTED_PATH = LEDGER_DIR / "rejected.ndjson"
METRIC_BASIS_OUTPUT = LEDGER_DIR / "metric_accounting_basis_audit_latest.json"
RAW_METRIC_ARTIFACTS = {
    "verified_revenue_latest.json": "revenue",
    "verified_capex_latest.json": "capital_expenditures",
    "verified_inventory_latest.json": "inventory_net",
}
DERIVED_METRIC_ARTIFACTS = {"verified_fcf_latest.json": "free_cash_flow"}


BASIS_OUTPUT = LEDGER_DIR / "accounting_basis_audit_latest.json"
PERIOD_OUTPUT = LEDGER_DIR / "period_normalization_latest.json"
ELIGIBLE_SEC_FORMS = {"10-K", "10-Q"}
DUPLICATES_OUTPUT = LEDGER_DIR / "semantic_duplicate_audit_latest.json"
REJECTION_OUTPUT = LEDGER_DIR / "rejection_reason_audit_latest.json"
REGISTRY_PATH = LEDGER_DIR / "source_registry.json"
REGISTRY_OUTPUT = LEDGER_DIR / "source_registry_audit_latest.json"
CONSENSUS_OUTPUT = LEDGER_DIR / "consensus_separation_audit_latest.json"
PUBLIC = ROOT / "site" / "public" / "api" / "v1" / "earnings-ledger" / "index.json"


def classify_event(row: dict[str, Any]) -> dict[str, Any]:
    """Classify only what the primary filing type can support without inference.

    This is deliberately an event-level gate, not a metric classifier. Form 10-K and
    10-Q contain primary US-GAAP financial statements, but other sections can discuss
    non-GAAP measures. Item 2.02 earnings materials can contain both GAAP and non-GAAP
    measures under Regulation G. Form 20-F filers may use IFRS as issued by the IASB or
    US GAAP, so the form alone cannot determine the accounting basis.
    """

    event_id = str(row.get("event_id") or "")
    if not event_id:
        raise ValueError("missing event_id")

    adapter = row.get("source_adapter")
    document_type = str(row.get("document_type") or "")

    base = {
        "event_id": event_id,
        "company_id": row.get("company_id"),
        "document_type": document_type,
        "source_adapter": adapter,
        "metric_level_basis_required": True,
    }

    if adapter != "sec_edgar":
        return {
            **base,
            "event_accounting_context": "UNVERIFIED_PRIMARY_SOURCE_BASIS",
            "automatic_gaap_metric_use": False,
            "reason": "No deterministic accounting-basis rule is implemented for this source adapter.",
        }

    if document_type in {"10-K", "10-Q"}:
        return {
            **base,
            "event_accounting_context": "US_GAAP_PRIMARY_FINANCIAL_STATEMENTS_PRESENT",
            "automatic_gaap_metric_use": False,
            "reason": "The filing contains primary US-GAAP financial statements, but individual extracted metrics still require statement/XBRL provenance before being labeled GAAP.",
        }

    if document_type in {"8-K", "6-K"}:
        return {
            **base,
            "event_accounting_context": "MIXED_OR_UNVERIFIED_EARNINGS_MATERIAL",
            "automatic_gaap_metric_use": False,
            "reason": "Earnings materials may contain both GAAP and non-GAAP measures; classify each metric only from explicit primary-source labeling or reconciliation.",
        }

    if document_type == "20-F":
        return {
            **base,
            "event_accounting_context": "ACCOUNTING_BASIS_UNVERIFIED_FROM_FORM",
            "automatic_gaap_metric_use": False,
            "reason": "Form 20-F alone does not establish whether the financial statements use IFRS as issued by the IASB or US GAAP.",
        }

    raise ValueError(f"unsupported SEC earnings document_type: {document_type!r}")


def audit_accounting_basis(events: list[dict[str, Any]]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    seen: set[str] = set()

    for row in events:
        try:
            item = classify_event(row)
        except ValueError as exc:
            issues.append({"code": "UNCLASSIFIED_ACCOUNTING_BASIS", "event_id": row.get("event_id"), "detail": str(exc)})
            continue

        event_id = item["event_id"]
        if event_id in seen:
            issues.append({"code": "DUPLICATE_ACCOUNTING_BASIS_EVENT", "event_id": event_id})
            continue
        seen.add(event_id)
        items.append(item)

    items.sort(key=lambda item: item["event_id"])
    return {
        "schema_version": "earnings-accounting-basis-audit.v1",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "events_total": len(events),
        "classified_events_total": len(items),
        "items": items,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "Never infer GAAP/non-GAAP at metric level from filing type alone; explicit primary-source metric provenance is required.",
        "primary_rules": [
            "SEC Regulation G / non-GAAP financial measures",
            "SEC Form 8-K Item 2.02 earnings materials",
        ],
    }


def _export_ledger_model(model: str, work: Path, **variables: str) -> None:
    if __package__:
        from .build_earnings_ledger_publication import _dbt_export
    else:
        from build_earnings_ledger_publication import _dbt_export

    _dbt_export(model, work, **variables)


def audit_semantic_duplicates(events: list[dict[str, Any]]) -> dict[str, Any]:
    with TemporaryDirectory(prefix="earnings-semantic-") as directory:
        work = Path(directory)
        source, output = work / "events.ndjson", work / "report.json"
        with source.open("w", encoding="utf-8") as stream:
            for ordinal, event in enumerate(events):
                row = {
                    "ordinal": ordinal,
                    "event_id": str(event.get("event_id") or ""),
                    **{field: str(event[field]) if event.get(field) else None
                       for field in ("source_adapter", "company_id", "report_date", "document_type")},
                }
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        variables = {"earnings_semantic_export": str(output)}
        if events:
            variables["earnings_semantic_input"] = str(source)
        _export_ledger_model("mart_earnings_semantic_duplicates", work, **variables)
        report, = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "earnings-semantic-duplicate-audit.v2",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        **report,
        "key_contract": (
            "Every accepted SEC event must have company_id + primary-source report_date + "
            "document_type; missing identity fields fail closed and no fiscal-period inference is allowed"
        ),
    }


def parse_utc_timestamp(value: Any, *, event_id: Any) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"missing SEC published_at for {event_id}")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid SEC published_at for {event_id}: {value}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"timezone-naive SEC published_at for {event_id}: {value}")
    return parsed.astimezone(timezone.utc)


def _checked_period_candidate(row: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize only verified primary-source SEC reporting-period facts.

    SEC submissions exposes reportDate as filing metadata. We preserve that date as
    period_end and use the primary SEC form only to distinguish an annual report
    period end (10-K) from an interim report period end (10-Q). We deliberately do
    not infer fiscal year or fiscal quarter numbers from calendar dates or form type.
    Only accepted 10-K/10-Q events that still carry the collector's strict freshness
    PASS are eligible. The period end must not be later than the SEC publication
    timestamp already verified elsewhere in the ledger pipeline.
    """

    if row.get("source_adapter") != "sec_edgar":
        return None
    document_type = row.get("document_type")
    if document_type not in ELIGIBLE_SEC_FORMS:
        return None

    event_id = row.get("event_id")
    if row.get("freshness") != "PASS":
        raise ValueError(f"SEC freshness is not PASS for {event_id}")

    report_date = row.get("report_date")
    if not report_date:
        raise ValueError(f"missing SEC report_date for {event_id}")
    try:
        parsed = date.fromisoformat(str(report_date))
    except ValueError as exc:
        raise ValueError(f"invalid SEC report_date for {event_id}: {report_date}") from exc

    published_at = parse_utc_timestamp(row.get("published_at"), event_id=event_id)
    if parsed > published_at.date():
        raise ValueError(
            f"SEC report_date is after published_at for {event_id}: "
            f"{parsed.isoformat()} > {published_at.date().isoformat()}"
        )

    accession_number = str(row.get("accession_number") or "").strip()
    if not accession_number:
        raise ValueError(f"missing SEC accession_number for {event_id}")

    return {
        "event_id": event_id, "company_id": row.get("company_id"), "document_type": document_type,
        "accession_number": accession_number, "period_end": parsed.isoformat(),
    }


def _normalized_period_rows(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not candidates:
        return []
    with TemporaryDirectory(prefix="earnings-periods-") as temp:
        work = Path(temp)
        source, output = work / "events.ndjson", work / "periods.json"
        source.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in candidates), encoding="utf-8")
        _export_ledger_model("int_earnings_ledger_reporting_periods", work,
                             earnings_reporting_periods_input=str(source),
                             earnings_reporting_periods_export=str(output))
        return json.loads(output.read_text(encoding="utf-8"))


def audit_reporting_periods(events: list[dict[str, Any]]) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    guarded_issues: list[tuple[int, dict[str, Any]]] = []
    for ordinal, row in enumerate(events):
        try:
            item = _checked_period_candidate(row)
        except ValueError as exc:
            guarded_issues.append((ordinal, {"code": "INVALID_PRIMARY_PERIOD", "event_id": row.get("event_id"),
                                             "detail": str(exc)}))
            continue
        if item is not None:
            candidates.append({"ordinal": ordinal, "record": item, "event_key": str(item["event_id"] or "")})

    rows = _normalized_period_rows(candidates)
    normalized = [row["record"] for row in rows if row["kind"] == "period"]
    guarded_issues.extend((row["ordinal"], row["record"]) for row in rows if row["kind"] == "issue")
    issues = [item for _, item in sorted(guarded_issues, key=lambda pair: pair[0])]
    return {
        "schema_version": "earnings-period-normalization.v2",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "events_total": len(events),
        "normalized_events_total": len(normalized),
        "items": normalized,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": (
            "period_end equals SEC submissions reportDate for freshness-PASS 10-K/10-Q events; "
            "10-K/10-Q only distinguish annual versus interim report period kind; period_end cannot be "
            "after verified publication time; fiscal year/quarter numbers are never inferred"
        ),
    }


def _artifact_issue(path: str, code: str, detail: str | None = None, event_id: Any = None) -> dict[str, Any]:
    issue: dict[str, Any] = {"code": code, "artifact": path}
    if event_id is not None:
        issue["event_id"] = event_id
    if detail is not None:
        issue["detail"] = detail
    return issue


def _metric_basis_item(artifact: str, event_id: str, metric: dict[str, Any]) -> tuple[dict | None, dict | None]:
    def reject(code: str, detail: str | None = None) -> tuple[None, dict]:
        return None, _artifact_issue(artifact, code, detail=detail, event_id=event_id)

    item = {"artifact": artifact, "event_id": event_id, "metric": metric["metric"]}
    if artifact in RAW_METRIC_ARTIFACTS:
        taxonomy, concept = metric.get("taxonomy"), metric.get("concept")
        if taxonomy != "us-gaap" or not isinstance(concept, str) or not concept.strip():
            return reject("RAW_METRIC_NOT_BOUND_TO_US_GAAP_XBRL")
        declared = metric.get("accounting_basis")
        if declared not in (None, "us-gaap-xbrl-fact"):
            return reject("RAW_METRIC_ACCOUNTING_BASIS_CONFLICT", f"unexpected accounting_basis={declared!r}")
        return {**item, "accounting_basis": "us-gaap-xbrl-fact", "taxonomy": taxonomy, "concept": concept}, None

    if metric.get("accounting_basis") != "derived-non-gaap":
        return reject("DERIVED_METRIC_MISSING_NON_GAAP_LABEL")
    inputs = metric.get("inputs")
    if (not isinstance(inputs, dict) or set(inputs) != {"operating_cash_flow", "capital_expenditures"}
        or any(not isinstance(source, dict) or source.get("taxonomy") != "us-gaap"
               or not str(source.get("concept") or "").strip() for source in inputs.values())):
        return reject("DERIVED_METRIC_INPUT_PROVENANCE_INCOMPLETE")
    if not str(metric.get("derivation") or "").strip():
        return reject("DERIVED_METRIC_DERIVATION_MISSING")
    return {**item, "accounting_basis": "derived-non-gaap", "inputs": sorted(inputs)}, None


def audit_metric_basis(payloads: dict[str, dict[str, Any]]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    expected = {**RAW_METRIC_ARTIFACTS, **DERIVED_METRIC_ARTIFACTS}
    for artifact, expected_metric in expected.items():
        payload = payloads.get(artifact)
        if payload is None:
            rows.append({"issue": _artifact_issue(artifact, "MISSING_VERIFIED_METRIC_ARTIFACT")})
            continue
        if payload.get("status") != "PASS" or payload.get("issues") not in ([], None):
            rows.append({"issue": _artifact_issue(artifact, "UPSTREAM_METRIC_ARTIFACT_NOT_PASS")})
            continue
        metrics = payload.get("metrics")
        if not isinstance(metrics, list):
            rows.append({"issue": _artifact_issue(artifact, "INVALID_METRICS_COLLECTION")})
            continue
        if payload.get("verified_metrics_total") != len(metrics):
            rows.append({"issue": _artifact_issue(artifact, "VERIFIED_METRIC_COUNT_MISMATCH")})

        for metric in metrics:
            if not isinstance(metric, dict):
                rows.append({"issue": _artifact_issue(artifact, "INVALID_METRIC_ROW")})
                continue
            event_id, metric_name = str(metric.get("event_id") or ""), str(metric.get("metric") or "")
            if not event_id or metric_name != expected_metric:
                rows.append({"issue": _artifact_issue(artifact, "INVALID_METRIC_IDENTITY",
                    detail=f"expected metric={expected_metric!r}, got {metric_name!r}", event_id=event_id or None)})
                continue
            item, issue = _metric_basis_item(artifact, event_id, metric)
            rows.append({"artifact": artifact, "event_id": event_id, "metric": metric_name, "item": item, "issue": issue})

    report: dict[str, Any] = {"metrics_audited_total": 0, "items": [], "issues": []}
    if rows:
        with TemporaryDirectory(prefix="earnings-metric-basis-") as directory:
            work = Path(directory)
            source, output = work / "metrics.ndjson", work / "report.json"
            source.write_text("".join(json.dumps({"ordinal": n, **row}) + "\n"
                                      for n, row in enumerate(rows)), encoding="utf-8")
            _export_ledger_model("mart_verified_metric_accounting_basis", work,
                                 metric_basis_input=str(source), metric_basis_export=str(output))
            report, = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "verified-metric-accounting-basis-audit.v1",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "artifacts_expected_total": len(expected),
        **report,
        "status": "FAIL" if report["issues"] else "PASS",
        "contract": "Persisted raw metrics may be classified as GAAP only when bound to a standard us-gaap XBRL concept; derived FCF must remain explicitly derived-non-gaap with both us-gaap input provenances and an explicit derivation.",
    }


def write_metric_basis() -> int:
    payloads = {}
    for artifact in {**RAW_METRIC_ARTIFACTS, **DERIVED_METRIC_ARTIFACTS}:
        path = LEDGER_DIR / artifact
        if path.exists():
            payloads[artifact] = json.loads(path.read_text(encoding="utf-8"))
    result = audit_metric_basis(payloads)
    METRIC_BASIS_OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


CANONICAL_REJECTION_REASONS = frozenset(
    {
        "OUTSIDE_TIME_WINDOW",
        "UNKNOWN_PUBLISHED_TIME",
        "STALE_FISCAL_PERIOD",
        "DUPLICATE",
        "NOT_PRIMARY_SOURCE",
        "FUTURE_EARNINGS_EVENT",
        "REPOST",
        "MISMATCHED_COMPANY",
        "UNVERIFIED_NUMBER",
    }
)

DISCOVERY_DETAIL_REASONS = frozenset(
    {
        "NOT_EARNINGS_RELATED",
        "UNVERIFIED_6K",
        "SOURCE_FETCH_FAILED",
    }
)


def classify_rejection(row: dict[str, Any]) -> dict[str, Any]:
    """Return the semantic rejection contract without rewriting immutable evidence.

    earnings-event.v1 historically stored discovery/filter diagnostics in the
    ``rejection_reason`` field. Those values are not canonical validator reasons
    and must never be silently relabelled. A row that already carries a
    canonical reason is classified separately.
    """

    raw_reason = row.get("rejection_reason")
    if raw_reason in DISCOVERY_DETAIL_REASONS:
        return {
            "rejection_stage": "DISCOVERY_FILTER",
            "canonical_rejection_reason": None,
            "detail_reason": raw_reason,
        }
    if raw_reason in CANONICAL_REJECTION_REASONS:
        return {
            "rejection_stage": "CANONICAL_VALIDATION",
            "canonical_rejection_reason": raw_reason,
            "detail_reason": row.get("detail_reason"),
        }
    return {
        "rejection_stage": "UNKNOWN",
        "canonical_rejection_reason": None,
        "detail_reason": raw_reason,
    }


ADAPTER_CONTRACTS = {
    "sec_edgar": {
        "domains": {"www.sec.gov"},
        "identity_fields": ("accession_number", "cik"),
        "published_timezones": {"UTC"},
    },
    "tdnet_public": {
        "domains": {"www.release.tdnet.info"},
        "identity_fields": ("security_code",),
        "published_timezones": {"Asia/Tokyo"},
    },
}

REQUIRED_REJECTED_FIELDS = (
    "schema_version",
    "event_id",
    "company_id",
    "company_name",
    "document_type",
    "published_at",
    "published_timezone",
    "retrieved_at",
    "source_adapter",
    "source_url",
)


def load_ndjson(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def audit_rejections(
    accepted: list[dict[str, Any]], rejected: list[dict[str, Any]]
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    accepted_ids = [str(row.get("event_id") or "") for row in accepted]
    rejected_ids = [str(row.get("event_id") or "") for row in rejected]

    accepted_nonempty = {event_id for event_id in accepted_ids if event_id}
    rejected_nonempty = {event_id for event_id in rejected_ids if event_id}

    for event_id, count in Counter(rejected_ids).items():
        if not event_id:
            issues.append({"code": "MISSING_REJECTED_EVENT_ID"})
        elif count > 1:
            issues.append({"code": "DUPLICATE_REJECTED_EVENT_ID", "event_id": event_id, "count": count})

    for event_id in sorted(accepted_nonempty & rejected_nonempty):
        issues.append({"code": "EVENT_ACCEPTED_AND_REJECTED", "event_id": event_id})

    raw_reason_counts: Counter[str] = Counter()
    canonical_reason_counts: Counter[str] = Counter()
    detail_reason_counts: Counter[str] = Counter()
    stage_counts: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()
    document_type_counts: Counter[str] = Counter()

    for row in rejected:
        event_id = str(row.get("event_id") or "")
        reason = row.get("rejection_reason")
        document_type = str(row.get("document_type") or "")
        source_adapter = str(row.get("source_adapter") or "")
        semantic = classify_rejection(row)
        stage = semantic["rejection_stage"]

        missing_fields = [field for field in REQUIRED_REJECTED_FIELDS if not row.get(field)]
        if missing_fields:
            issues.append({
                "code": "MISSING_REJECTION_PROVENANCE_FIELD",
                "event_id": event_id,
                "fields": missing_fields,
            })

        if row.get("schema_version") != "earnings-event.v1":
            issues.append({
                "code": "INVALID_REJECTED_SCHEMA_VERSION",
                "event_id": event_id,
                "schema_version": row.get("schema_version"),
            })

        published_at = parse_timestamp(row.get("published_at"))
        retrieved_at = parse_timestamp(row.get("retrieved_at"))
        if published_at is None:
            issues.append({"code": "INVALID_REJECTED_PUBLISHED_AT", "event_id": event_id})
        if retrieved_at is None:
            issues.append({"code": "INVALID_REJECTED_RETRIEVED_AT", "event_id": event_id})
        if published_at is not None and retrieved_at is not None and retrieved_at < published_at:
            issues.append({
                "code": "REJECTED_RETRIEVED_BEFORE_PUBLISHED",
                "event_id": event_id,
                "published_at": row.get("published_at"),
                "retrieved_at": row.get("retrieved_at"),
            })

        adapter_contract = ADAPTER_CONTRACTS.get(source_adapter)
        if adapter_contract is None:
            issues.append({
                "code": "UNKNOWN_REJECTION_SOURCE_ADAPTER",
                "event_id": event_id,
                "source_adapter": source_adapter,
            })
        else:
            source_url = str(row.get("source_url") or "")
            parsed_url = urllib.parse.urlparse(source_url)
            if parsed_url.scheme != "https" or parsed_url.netloc not in adapter_contract["domains"]:
                issues.append({
                    "code": "REJECTION_SOURCE_DOMAIN_MISMATCH",
                    "event_id": event_id,
                    "source_adapter": source_adapter,
                    "source_url": source_url,
                })
            missing_identity = [
                field for field in adapter_contract["identity_fields"] if row.get(field) in (None, "")
            ]
            if missing_identity:
                issues.append({
                    "code": "MISSING_REJECTION_SOURCE_IDENTITY",
                    "event_id": event_id,
                    "source_adapter": source_adapter,
                    "fields": missing_identity,
                })
            published_timezone = row.get("published_timezone")
            if published_timezone not in adapter_contract["published_timezones"]:
                issues.append({
                    "code": "REJECTION_PUBLISHED_TIMEZONE_MISMATCH",
                    "event_id": event_id,
                    "source_adapter": source_adapter,
                    "published_timezone": published_timezone,
                    "allowed_timezones": sorted(adapter_contract["published_timezones"]),
                })

        if row.get("freshness") != "REJECTED":
            issues.append({
                "code": "REJECTED_ROW_NOT_MARKED_REJECTED",
                "event_id": event_id,
                "freshness": row.get("freshness"),
            })
        if not isinstance(reason, str) or not reason:
            issues.append({"code": "MISSING_REJECTION_REASON", "event_id": event_id})
            continue
        if stage == "UNKNOWN":
            issues.append({
                "code": "UNKNOWN_REJECTION_REASON",
                "event_id": event_id,
                "rejection_reason": reason,
            })
            continue

        raw_reason_counts[reason] += 1
        stage_counts[stage] += 1
        source_counts[source_adapter] += 1
        document_type_counts[document_type] += 1
        if semantic["canonical_rejection_reason"]:
            canonical_reason_counts[str(semantic["canonical_rejection_reason"])] += 1
        if semantic["detail_reason"]:
            detail_reason_counts[str(semantic["detail_reason"])] += 1

        if stage == "DISCOVERY_FILTER" and reason == "UNVERIFIED_6K" and document_type != "6-K":
            issues.append({
                "code": "UNVERIFIED_6K_REASON_FORM_MISMATCH",
                "event_id": event_id,
                "document_type": document_type,
            })
        if stage == "DISCOVERY_FILTER" and reason == "SOURCE_FETCH_FAILED" and document_type != "6-K":
            issues.append({
                "code": "SOURCE_FETCH_FAILED_REASON_FORM_MISMATCH",
                "event_id": event_id,
                "document_type": document_type,
            })
        if stage == "DISCOVERY_FILTER" and reason == "NOT_EARNINGS_RELATED" and document_type == "6-K":
            if source_adapter != "sec_edgar":
                issues.append({
                    "code": "SIX_K_CONTENT_REJECTION_NON_SEC_SOURCE",
                    "event_id": event_id,
                    "source_adapter": source_adapter,
                })

    return {
        "schema_version": "earnings-rejection-reason-audit.v3",
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "canonical_rejection_reasons": sorted(CANONICAL_REJECTION_REASONS),
        "discovery_detail_reasons": sorted(DISCOVERY_DETAIL_REASONS),
        "accepted_events_total": len(accepted),
        "rejected_events_total": len(rejected),
        "raw_reason_counts": dict(sorted(raw_reason_counts.items())),
        "canonical_reason_counts": dict(sorted(canonical_reason_counts.items())),
        "detail_reason_counts": dict(sorted(detail_reason_counts.items())),
        "rejection_stage_counts": dict(sorted(stage_counts.items())),
        "source_adapter_counts": dict(sorted(source_counts.items())),
        "document_type_counts": dict(sorted(document_type_counts.items())),
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "policy": {
            "immutable_legacy_evidence_preserved": True,
            "discovery_detail_not_relabelled_as_canonical": True,
            "canonical_reason_enum_fixed": True,
            "unknown_reason_fails_closed": True,
            "accepted_rejected_collision_fails_closed": True,
            "reason_form_consistency_required": True,
            "rejection_provenance_required": True,
            "source_adapter_domain_binding_required": True,
            "source_adapter_timezone_binding_required": True,
            "retrieved_at_not_before_published_at": True,
        },
    }


def run_rejections() -> None:
    accepted = load_ndjson(EVENTS_PATH)
    rejected = load_ndjson(REJECTED_PATH)
    result = audit_rejections(accepted, rejected)
    REJECTION_OUTPUT.write_text(
        json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"rejection_reason_audit={result['status']} "
        f"rejected={result['rejected_events_total']} issues={len(result['issues'])}"
    )
    if result["status"] != "PASS":
        raise SystemExit(1)


EXPECTED_POLICY = {
    "primary_only": True,
    "freshness_window_hours": 24,
    "fail_closed": True,
    "no_search_snippet_dates": True,
    "dedupe_key": "event_id",
    "require_explicit_sec_cik": True,
}

ADAPTER_URL_RULES = {
    "sec_edgar": ("www.sec.gov", "/edgar/browse/"),
    "tdnet_public": ("www.release.tdnet.info", "/inbs/"),
    "opendart": ("englishdart.fss.or.kr", "/"),
}


def _issue(issues: list[dict[str, str]], code: str, source_id: str, detail: str) -> None:
    issues.append({"code": code, "source_id": source_id, "detail": detail})


def _valid_official_url(adapter: str, value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    rule = ADAPTER_URL_RULES.get(adapter)
    if rule is None:
        return False
    host, path_prefix = rule
    return parsed.scheme == "https" and parsed.hostname == host and parsed.path.startswith(path_prefix)


def _sec_url_cik(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlparse(value)
        values = parse_qs(parsed.query, keep_blank_values=True).get("CIK", [])
    except (ValueError, TypeError):
        return None
    if len(values) != 1 or not re.fullmatch(r"\d{1,10}", values[0]):
        return None
    cik = int(values[0])
    return cik if cik > 0 else None


def audit_registry(registry: dict) -> dict:
    issues: list[dict[str, str]] = []

    if registry.get("schema_version") != "earnings-source-registry.v1":
        _issue(issues, "INVALID_SCHEMA_VERSION", "<registry>", "schema_version must be earnings-source-registry.v1")

    policy = registry.get("policy")
    if not isinstance(policy, dict):
        _issue(issues, "MISSING_POLICY", "<registry>", "policy must be an object")
        policy = {}
    for key, expected in EXPECTED_POLICY.items():
        if policy.get(key) != expected:
            _issue(issues, "UNSAFE_POLICY", "<registry>", f"policy.{key} must equal {expected!r}")

    sources = registry.get("sources")
    if not isinstance(sources, list) or not sources:
        _issue(issues, "MISSING_SOURCES", "<registry>", "sources must be a non-empty array")
        sources = []

    seen_ids: set[str] = set()
    seen_sec_ciks: set[int] = set()
    seen_company_ids: set[str] = set()
    adapter_counts: dict[str, int] = {}
    enabled_count = 0
    disabled_count = 0

    for index, source in enumerate(sources):
        if not isinstance(source, dict):
            _issue(issues, "INVALID_SOURCE", f"<index:{index}>", "source must be an object")
            continue

        source_id = source.get("id")
        sid = source_id if isinstance(source_id, str) and source_id else f"<index:{index}>"
        if not isinstance(source_id, str) or not source_id:
            _issue(issues, "MISSING_SOURCE_ID", sid, "id must be a non-empty string")
        elif source_id in seen_ids:
            _issue(issues, "DUPLICATE_SOURCE_ID", sid, "source id must be unique")
        else:
            seen_ids.add(source_id)

        adapter = source.get("adapter")
        if adapter not in ADAPTER_URL_RULES:
            _issue(issues, "UNSUPPORTED_ADAPTER", sid, f"unsupported adapter: {adapter!r}")
            adapter_name = str(adapter)
        else:
            adapter_name = adapter
        adapter_counts[adapter_name] = adapter_counts.get(adapter_name, 0) + 1

        enabled = source.get("enabled")
        if not isinstance(enabled, bool):
            _issue(issues, "INVALID_ENABLED_FLAG", sid, "enabled must be boolean")
            enabled = False
        if enabled:
            enabled_count += 1
        else:
            disabled_count += 1
            reason = source.get("disabled_reason")
            if not isinstance(reason, str) or not reason.strip():
                _issue(issues, "MISSING_DISABLED_REASON", sid, "disabled sources require disabled_reason")

        if not _valid_official_url(adapter_name, source.get("official_source")):
            _issue(
                issues,
                "NON_PRIMARY_OFFICIAL_SOURCE",
                sid,
                "official_source must use the adapter's allow-listed HTTPS primary domain/path",
            )

        for field in ("name",):
            if not isinstance(source.get(field), str) or not source[field].strip():
                _issue(issues, "MISSING_REQUIRED_FIELD", sid, f"{field} must be a non-empty string")

        if adapter == "sec_edgar":
            cik = source.get("cik")
            if not isinstance(cik, int) or isinstance(cik, bool) or cik <= 0 or cik > 9_999_999_999:
                _issue(issues, "INVALID_SEC_CIK", sid, "SEC source requires a positive integer CIK of at most 10 digits")
            elif cik in seen_sec_ciks:
                _issue(issues, "DUPLICATE_SEC_CIK", sid, f"CIK {cik} is registered more than once")
            else:
                seen_sec_ciks.add(cik)

            url_cik = _sec_url_cik(source.get("official_source"))
            if url_cik is None:
                _issue(issues, "MISSING_SEC_URL_CIK", sid, "SEC official_source must contain exactly one numeric CIK query parameter")
            elif isinstance(cik, int) and not isinstance(cik, bool) and url_cik != cik:
                _issue(issues, "SEC_URL_CIK_MISMATCH", sid, f"official_source CIK {url_cik} does not match registry CIK {cik}")

            ticker = source.get("ticker")
            if not isinstance(ticker, str) or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", ticker):
                _issue(issues, "INVALID_SEC_TICKER", sid, "SEC source requires a normalized uppercase ticker")

            if isinstance(source_id, str) and source_id:
                if source_id in seen_company_ids:
                    _issue(issues, "DUPLICATE_COMPANY_ID", sid, "company id must be globally unique")
                else:
                    seen_company_ids.add(source_id)

        elif adapter == "tdnet_public":
            codes = source.get("codes")
            companies = source.get("companies")
            if not isinstance(codes, list) or not codes:
                _issue(issues, "INVALID_TDNET_CODES", sid, "TDnet source requires a non-empty codes array")
                codes = []
            normalized_codes = [code for code in codes if isinstance(code, str) and re.fullmatch(r"\d{4}", code)]
            if len(normalized_codes) != len(codes) or len(set(normalized_codes)) != len(normalized_codes):
                _issue(issues, "INVALID_TDNET_CODES", sid, "TDnet codes must be unique four-digit strings")
            if not isinstance(companies, dict):
                _issue(issues, "INVALID_TDNET_COMPANIES", sid, "TDnet source requires companies mapping")
                companies = {}
            if set(companies) != set(normalized_codes):
                _issue(issues, "TDNET_CODE_COMPANY_MISMATCH", sid, "companies keys must exactly match codes")

            for code in normalized_codes:
                company = companies.get(code)
                if not isinstance(company, dict):
                    continue
                company_id = company.get("id")
                if not isinstance(company_id, str) or not company_id:
                    _issue(issues, "MISSING_TDNET_COMPANY_ID", sid, f"company {code} requires id")
                elif company_id in seen_company_ids:
                    _issue(issues, "DUPLICATE_COMPANY_ID", sid, f"company id {company_id} is registered more than once")
                else:
                    seen_company_ids.add(company_id)
                if company.get("ticker") != code:
                    _issue(issues, "TDNET_TICKER_CODE_MISMATCH", sid, f"company {code} ticker must equal code")
                if not isinstance(company.get("name"), str) or not company["name"].strip():
                    _issue(issues, "MISSING_REQUIRED_FIELD", sid, f"company {code} name must be non-empty")

        elif adapter == "opendart":
            if enabled:
                _issue(
                    issues,
                    "OPENDART_ENABLED_WITHOUT_AUTH_CONTRACT",
                    sid,
                    "OpenDART sources remain fail-closed until the authenticated exact-timestamp adapter contract exists",
                )

    return {
        "schema_version": "earnings-source-registry-audit.v1",
        "status": "PASS" if not issues else "FAIL",
        "issues": issues,
        "summary": {
            "source_count": len(sources),
            "enabled_source_count": enabled_count,
            "disabled_source_count": disabled_count,
            "company_id_count": len(seen_company_ids),
            "adapter_counts": dict(sorted(adapter_counts.items())),
        },
        "contract": {
            "primary_domains_allow_listed": True,
            "unsafe_policy_mutation_rejected": True,
            "duplicate_source_and_company_identity_rejected": True,
            "sec_registry_cik_bound_to_official_url": True,
            "disabled_sources_require_reason": True,
            "opendart_remains_fail_closed_without_authenticated_timestamp_contract": True,
        },
    }


def run_registry(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", type=Path, default=REGISTRY_PATH)
    parser.add_argument("--output", type=Path, default=REGISTRY_OUTPUT)
    args = parser.parse_args(argv)

    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    result = audit_registry(registry)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "PASS" else 1


# These artifacts are actual-only surfaces. Consensus/estimate data must live in a
# separately sourced and audited contract before it can be introduced anywhere here.
ACTUAL_ONLY_ARTIFACTS = (
    LEDGER_DIR / "events.ndjson",
    LEDGER_DIR / "verified_revenue_latest.json",
    LEDGER_DIR / "verified_revenue_growth_latest.json",
    LEDGER_DIR / "publication_latest.json",
    PUBLIC,
)

FORBIDDEN_KEY_TOKENS = (
    "consensus",
    "estimate",
    "estimated",
    "expected",
    "forecast",
    "analyst",
    "street",
    "beat",
    "miss",
    "surprise",
)

# Value-side checks are intentionally restricted to semantic enum-like strings.
# Free-form provenance text may explain that consensus is unsupported and must not
# be rejected merely for containing the word in a sentence.
FORBIDDEN_SEMANTIC_VALUES = frozenset(
    {
        "consensus",
        "estimate",
        "estimated",
        "expected",
        "forecast",
        "analyst",
        "street",
        "beat",
        "miss",
        "surprise",
        "analyst_estimate",
        "analyst_consensus",
        "street_estimate",
        "street_consensus",
        "consensus_estimate",
        "consensus_forecast",
    }
)


def load_payload(path: Path) -> object:
    if path.suffix == ".ndjson":
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return json.loads(path.read_text(encoding="utf-8"))


def iter_key_paths(value: object, prefix: str = "$"):
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}"
            yield path, str(key)
            yield from iter_key_paths(child, path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from iter_key_paths(child, f"{prefix}[{index}]")


def iter_string_value_paths(value: object, prefix: str = "$"):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from iter_string_value_paths(child, f"{prefix}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from iter_string_value_paths(child, f"{prefix}[{index}]")
    elif isinstance(value, str):
        yield prefix, value


def forbidden_token(key: str) -> str | None:
    normalized = key.lower().replace("-", "_")
    for token in FORBIDDEN_KEY_TOKENS:
        if token in normalized:
            return token
    return None


def normalize_semantic_value(value: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", value.strip().lower())).strip("_")


def forbidden_semantic_value(value: str) -> str | None:
    normalized = normalize_semantic_value(value)
    if normalized in FORBIDDEN_SEMANTIC_VALUES:
        return normalized
    return None


def audit_artifacts(paths: tuple[Path, ...] = ACTUAL_ONLY_ARTIFACTS) -> dict:
    issues: list[dict] = []
    checked_artifacts: list[str] = []
    checked_keys_total = 0
    checked_string_values_total = 0

    for path in paths:
        try:
            relative = str(path.relative_to(ROOT))
        except ValueError:
            relative = str(path)

        if not path.exists():
            issues.append(
                {
                    "code": "ACTUAL_ONLY_ARTIFACT_MISSING",
                    "artifact": relative,
                }
            )
            continue

        checked_artifacts.append(relative)
        try:
            payload = load_payload(path)
        except (json.JSONDecodeError, OSError) as exc:
            issues.append(
                {
                    "code": "ACTUAL_ONLY_ARTIFACT_UNREADABLE",
                    "artifact": relative,
                    "detail": str(exc),
                }
            )
            continue

        for key_path, key in iter_key_paths(payload):
            checked_keys_total += 1
            token = forbidden_token(key)
            if token:
                issues.append(
                    {
                        "code": "CONSENSUS_FIELD_IN_ACTUAL_ONLY_ARTIFACT",
                        "artifact": relative,
                        "key_path": key_path,
                        "matched_token": token,
                    }
                )

        for value_path, value in iter_string_value_paths(payload):
            checked_string_values_total += 1
            matched_value = forbidden_semantic_value(value)
            if matched_value:
                issues.append(
                    {
                        "code": "CONSENSUS_SEMANTIC_VALUE_IN_ACTUAL_ONLY_ARTIFACT",
                        "artifact": relative,
                        "value_path": value_path,
                        "matched_value": matched_value,
                    }
                )

    return {
        "schema_version": "earnings-consensus-separation-audit.v2",
        "checked_artifacts": checked_artifacts,
        "checked_artifacts_total": len(checked_artifacts),
        "checked_keys_total": checked_keys_total,
        "checked_string_values_total": checked_string_values_total,
        "forbidden_key_tokens": list(FORBIDDEN_KEY_TOKENS),
        "forbidden_semantic_values": sorted(FORBIDDEN_SEMANTIC_VALUES),
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": (
            "Actual-only earnings ledger, verified metrics, derived growth and public API "
            "must not contain consensus or estimate fields or semantic enum values. Consensus "
            "data requires a separate source contract and audit before publication."
        ),
    }


def run_consensus() -> None:
    payload = audit_artifacts()
    CONSENSUS_OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"consensus separation audit: status={payload['status']} "
        f"artifacts={payload['checked_artifacts_total']} keys={payload['checked_keys_total']} "
        f"string_values={payload['checked_string_values_total']} issues={len(payload['issues'])}"
    )
    if payload["status"] != "PASS":
        raise SystemExit(1)


def run_event_audit(audit: Callable, output: Path) -> int:
    result = audit(load_ndjson(EVENTS_PATH))
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def audit_verified_revenue_lineage(events_path: Path, metrics_path: Path, evidence_path: Path) -> dict:
    events = {row.get("event_id"): row for row in load_ndjson(events_path)}
    metrics_doc = json.loads(metrics_path.read_text(encoding="utf-8"))
    evidence_doc = json.loads(evidence_path.read_text(encoding="utf-8"))
    evidence = {row.get("event_id"): row for row in evidence_doc.get("evidence", [])}
    issues: list[str] = []
    checked = 0

    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues"):
        issues.append("VERIFIED_METRICS_NOT_PASS")
    if evidence_doc.get("status") != "PASS" or evidence_doc.get("issues"):
        issues.append("EVIDENCE_NOT_PASS")

    seen: set[str] = set()
    for metric in metrics_doc.get("metrics", []):
        checked += 1
        event_id = metric.get("event_id")
        if not event_id or event_id in seen:
            issues.append(f"DUPLICATE_OR_MISSING_EVENT_ID:{event_id}")
            continue
        seen.add(event_id)
        event = events.get(event_id)
        proof = evidence.get(event_id)
        if not event:
            issues.append(f"METRIC_WITHOUT_ACCEPTED_EVENT:{event_id}")
            continue
        if event.get("freshness") != "PASS":
            issues.append(f"METRIC_EVENT_NOT_FRESH:{event_id}")
        if event.get("source_adapter") != "sec_edgar":
            issues.append(f"METRIC_EVENT_NOT_SEC:{event_id}")
        if event.get("document_type") not in {"10-K", "10-Q"}:
            issues.append(f"METRIC_EVENT_FORM_NOT_ALLOWED:{event_id}")
        for key in ("company_id", "ticker", "accession_number", "document_type"):
            if metric.get(key) != event.get(key):
                issues.append(f"METRIC_EVENT_MISMATCH:{event_id}:{key}")
        if metric.get("period_end") != event.get("report_date"):
            issues.append(f"METRIC_EVENT_MISMATCH:{event_id}:period_end")
        if metric.get("metric") != "revenue" or metric.get("unit") != "USD" or metric.get("taxonomy") != "us-gaap":
            issues.append(f"UNSAFE_METRIC_CONTRACT:{event_id}")
        source_url = metric.get("source_url", "")
        parsed = urlparse(source_url)
        if parsed.scheme != "https" or parsed.netloc != "data.sec.gov" or not parsed.path.startswith("/api/xbrl/companyfacts/CIK"):
            issues.append(f"NON_PRIMARY_METRIC_SOURCE:{event_id}")
        if not proof or proof.get("status") != "PASS":
            issues.append(f"MISSING_PASS_EVIDENCE:{event_id}")
        elif proof.get("company_id") != event.get("company_id") or proof.get("document_type") != event.get("document_type"):
            issues.append(f"EVIDENCE_EVENT_MISMATCH:{event_id}")

    if metrics_doc.get("verified_metrics_total") != checked:
        issues.append("VERIFIED_METRIC_COUNT_MISMATCH")

    return {
        "schema_version": "verified-revenue-lineage-audit.v1",
        "checked_metrics_total": checked,
        "issues": sorted(set(issues)),
        "status": "PASS" if not issues else "FAIL",
        "contract": "Every persisted SEC revenue metric must trace to the same fresh accepted 10-K/10-Q event and PASS primary-source evidence; mismatches fail closed.",
    }


def run_verified_revenue_lineage(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", default="data/earnings_ledger/events.ndjson")
    parser.add_argument("--metrics", default="data/earnings_ledger/verified_revenue_latest.json")
    parser.add_argument("--evidence", default="data/earnings_ledger/evidence_latest.json")
    parser.add_argument("--output", default="data/earnings_ledger/verified_revenue_lineage_audit_latest.json")
    args = parser.parse_args(argv)
    result = audit_verified_revenue_lineage(Path(args.events), Path(args.metrics), Path(args.evidence))
    Path(args.output).write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def parse_dt(value: str) -> datetime:
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        raise ValueError(f"timezone missing: {value}")
    return dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def acceptance_for_accession(payload: dict[str, Any], accession: str) -> str | None:
    recent = payload.get("filings", {}).get("recent", {})
    accessions = recent.get("accessionNumber", [])
    accepted = recent.get("acceptanceDateTime", [])
    for index, candidate in enumerate(accessions):
        if candidate == accession:
            if index >= len(accepted):
                return None
            value = accepted[index]
            return str(value) if value else None
    return None


def verify_sec_event(event: dict[str, Any], payload: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    event_id = event.get("event_id")
    accession = str(event.get("accession_number") or "")
    issues: list[dict[str, Any]] = []
    item: dict[str, Any] = {
        "event_id": event_id,
        "company_id": event.get("company_id"),
        "accession_number": accession or None,
        "ledger_published_at": event.get("published_at"),
        "verification_source": "SEC submissions acceptanceDateTime",
    }
    if not accession:
        issues.append({"code": "MISSING_SEC_ACCESSION", "event_id": event_id})
        item["status"] = "FAIL"
        return item, issues

    primary = acceptance_for_accession(payload, accession)
    item["primary_acceptance_at"] = primary
    if not primary:
        issues.append({"code": "ACCESSION_NOT_FOUND_IN_SEC_RECENT", "event_id": event_id, "accession_number": accession})
        item["status"] = "FAIL"
        return item, issues

    try:
        ledger_dt = parse_dt(str(event.get("published_at") or ""))
        primary_dt = parse_dt(primary)
    except (ValueError, TypeError) as exc:
        issues.append({"code": "INVALID_PUBLISHED_TIMESTAMP", "event_id": event_id, "detail": str(exc)})
        item["status"] = "FAIL"
        return item, issues

    item["ledger_published_at_utc"] = iso(ledger_dt)
    item["primary_acceptance_at_utc"] = iso(primary_dt)
    delta_seconds = abs((ledger_dt - primary_dt).total_seconds())
    item["delta_seconds"] = delta_seconds
    if delta_seconds != 0:
        issues.append(
            {
                "code": "SEC_PUBLISHED_AT_MISMATCH",
                "event_id": event_id,
                "ledger_published_at": iso(ledger_dt),
                "primary_acceptance_at": iso(primary_dt),
                "delta_seconds": delta_seconds,
            }
        )
        item["status"] = "FAIL"
    else:
        item["status"] = "PASS"
    return item, issues


def audit_published_at(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    seen: set[str] = set()
    non_sec_events = 0

    for event in events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            issues.append({"code": "MISSING_EVENT_ID"})
            continue
        if event_id in seen:
            issues.append({"code": "DUPLICATE_EVENT_ID", "event_id": event_id})
            continue
        seen.add(event_id)
        if event.get("source_adapter") != "sec_edgar":
            non_sec_events += 1
            continue
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            issues.append({"code": "INVALID_SEC_CIK", "event_id": event_id})
            continue
        payload = payloads_by_cik.get(cik)
        if payload is None:
            issues.append({"code": "MISSING_SEC_SUBMISSIONS_PAYLOAD", "event_id": event_id, "cik": cik})
            continue
        item, event_issues = verify_sec_event(event, payload)
        items.append(item)
        issues.extend(event_issues)

    return {
        "schema_version": "earnings-published-at-audit.v1",
        "run_at": iso(datetime.now(timezone.utc)),
        "events_total": len(events),
        "sec_events_total": len(items),
        "non_sec_events_not_independently_reverified": non_sec_events,
        "items": items,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "SEC ledger published_at must exactly equal SEC submissions acceptanceDateTime; no date-only or crawl-time substitution",
    }


def run_published_at() -> int:
    events = load_ndjson(EVENTS_PATH)
    user_agent = os.environ.get("SEC_USER_AGENT", "")
    payloads: dict[int, dict[str, Any]] = {}
    for event in events:
        if event.get("source_adapter") != "sec_edgar":
            continue
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            continue
        if cik not in payloads:
            payloads[cik] = request_json(SEC_API_URLS["submissions"].format(cik=cik), user_agent)

    result = audit_published_at(events, payloads)
    PUBLISHED_AT_OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def main() -> int | None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=(
        "accounting-basis", "metric-accounting-basis", "semantic-duplicates", "reporting-periods", "rejection-reasons",
        "source-registry", "consensus-separation", "verified-revenue-lineage", "published-at",
    ))
    args, rest = parser.parse_known_args()
    if args.check == "source-registry":
        return run_registry(rest)
    if args.check == "verified-revenue-lineage":
        return run_verified_revenue_lineage(rest)
    if rest:
        parser.error("unrecognized arguments: " + " ".join(rest))
    if args.check == "published-at":
        return run_published_at()
    if args.check == "metric-accounting-basis":
        return write_metric_basis()
    if args.check == "accounting-basis":
        return run_event_audit(audit_accounting_basis, BASIS_OUTPUT)
    if args.check == "semantic-duplicates":
        return run_event_audit(audit_semantic_duplicates, DUPLICATES_OUTPUT)
    if args.check == "reporting-periods":
        return run_event_audit(audit_reporting_periods, PERIOD_OUTPUT)
    if args.check == "rejection-reasons":
        return run_rejections()
    return run_consensus()


if __name__ == "__main__":
    raise SystemExit(main())
