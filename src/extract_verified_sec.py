"""Collect source-bound SEC Company Facts for the earnings ledger."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

try:
    from src.sec_bulk import request_json
except ModuleNotFoundError as exc:
    if exc.name != "src":
        raise
    from sec_bulk import request_json

ROOT = Path(__file__).resolve().parents[1]
LEDGER_DIR = ROOT / "data" / "earnings_ledger"
EVENTS_PATH = LEDGER_DIR / "events.ndjson"


SEC_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SEC_COMPANYFACTS_BULK_URL = "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"
SEC_BULK_COMPANYFACTS_DIR = ROOT / "data" / "sec_bulk" / "companyfacts" / "selected"
REVENUE_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)
INVENTORY_CONCEPT = "InventoryNet"
OCF_CONCEPT = "NetCashProvidedByUsedInOperatingActivities"
CAPEX_CONCEPT = "PaymentsToAcquirePropertyPlantAndEquipment"
ELIGIBLE_FORMS = {"10-K", "10-Q"}
FRESHNESS_HOURS = 24


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_ndjson(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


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


def is_live_event(event: dict[str, Any], now: datetime) -> tuple[bool, dict[str, Any] | None]:
    event_id = event.get("event_id")
    try:
        published = parse_dt(str(event["published_at"]))
    except (KeyError, TypeError, ValueError) as exc:
        return False, {"code": "INVALID_PUBLISHED_AT", "event_id": event_id, "detail": str(exc)}
    if published > now:
        return False, {"code": "FUTURE_PUBLISHED_AT", "event_id": event_id}
    if now - published > timedelta(hours=FRESHNESS_HOURS):
        return False, None
    return True, None


def companyfacts_contains_accession(payload: dict[str, Any], accession: str) -> bool:
    facts = payload.get("facts")
    if not isinstance(facts, dict):
        return False
    for taxonomy in facts.values():
        if not isinstance(taxonomy, dict):
            continue
        for concept in taxonomy.values():
            if not isinstance(concept, dict):
                continue
            units = concept.get("units")
            if not isinstance(units, dict):
                continue
            for observations in units.values():
                if not isinstance(observations, list):
                    continue
                if any(isinstance(fact, dict) and fact.get("accn") == accession for fact in observations):
                    return True
    return False


def materialized_source(cik: int, bulk_dir: Path, bulk_path: Path) -> dict[str, Any]:
    manifest_path = bulk_dir.parent / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("source_mode") == "api_subset_fallback":
            return {
                "kind": "api_subset_fallback",
                "source": "SEC Company Facts API bounded subset fallback",
                "source_url": SEC_COMPANYFACTS_URL.format(cik=cik),
                "local_path": bulk_path.as_posix(),
                "bulk_http_status": manifest.get("bulk_http_status"),
            }
    return {
        "kind": "bulk",
        "source": "SEC Company Facts bulk ZIP",
        "source_url": SEC_COMPANYFACTS_BULK_URL,
        "local_path": bulk_path.as_posix(),
    }


def load_companyfacts(
    cik: int,
    user_agent: str,
    *,
    required_accessions: set[str] | None = None,
    bulk_dir: Path = SEC_BULK_COMPANYFACTS_DIR,
) -> dict[str, Any]:
    """Prefer the materialized base and use the per-CIK API only as a freshness delta."""
    bulk_path = bulk_dir / f"CIK{cik:010d}.json"
    if bulk_path.exists():
        payload = json.loads(bulk_path.read_text(encoding="utf-8"))
        missing = sorted(
            accession
            for accession in (required_accessions or set())
            if not companyfacts_contains_accession(payload, accession)
        )
        if not missing:
            payload["_canonical_source"] = materialized_source(cik, bulk_dir, bulk_path)
            return payload

    payload = request_json(SEC_COMPANYFACTS_URL.format(cik=cik), user_agent)
    payload["_canonical_source"] = {
        "kind": "api_freshness_delta",
        "source": "SEC Company Facts API freshness delta",
        "source_url": SEC_COMPANYFACTS_URL.format(cik=cik),
    }
    return payload


def matches_reporting_duration(fact: dict[str, Any], form: str) -> bool:
    """Distinguish quarter and fiscal-year revenue from YTD/Q4 facts sharing an end date."""
    try:
        start = date.fromisoformat(str(fact["start"]))
        end = date.fromisoformat(str(fact["end"]))
    except (KeyError, TypeError, ValueError):
        return False
    days = (end - start).days + 1
    if form == "10-Q":
        return 65 <= days <= 110
    if form == "10-K":
        return 330 <= days <= 380
    return False


def extract_event_revenue(event: dict[str, Any], payload: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    event_id = str(event.get("event_id") or "")
    accession = str(event.get("accession_number") or "")
    report_date = str(event.get("report_date") or "")
    form = str(event.get("document_type") or "")
    issues: list[dict[str, Any]] = []
    if not event_id or not accession or not report_date:
        return None, [{"code": "MISSING_EVENT_XBRL_KEY", "event_id": event_id or None}]
    if form not in {"10-K", "10-Q"}:
        return None, []

    facts = payload.get("facts", {}).get("us-gaap", {})
    candidates: list[dict[str, Any]] = []
    for tag in REVENUE_TAGS:
        concept = facts.get(tag)
        if not isinstance(concept, dict):
            continue
        for fact in concept.get("units", {}).get("USD", []):
            if (
                fact.get("accn") == accession
                and fact.get("form") == form
                and fact.get("end") == report_date
                and isinstance(fact.get("val"), (int, float))
            ):
                candidates.append({"tag": tag, **fact})

    if not candidates:
        return None, [{"code": "NO_VERIFIED_STANDARD_REVENUE_FACT", "event_id": event_id, "accession_number": accession}]

    # SEC Company Facts may contain both quarterly and year-to-date values for
    # the same accession, form, end date and tag. A duration fact's start date
    # distinguishes them; never resolve that conflict by picking a larger value.
    if any("start" in candidate for candidate in candidates):
        candidates = [candidate for candidate in candidates if matches_reporting_duration(candidate, form)]
        if not candidates:
            return None, [
                {
                    "code": "NO_MATCHING_REVENUE_DURATION",
                    "event_id": event_id,
                    "accession_number": accession,
                    "document_type": form,
                }
            ]

    values = {candidate["val"] for candidate in candidates}
    if len(values) != 1:
        return None, [
            {
                "code": "AMBIGUOUS_STANDARD_REVENUE_FACT",
                "event_id": event_id,
                "accession_number": accession,
                "values": sorted(values),
            }
        ]

    chosen = next(candidate for tag in REVENUE_TAGS for candidate in candidates if candidate["tag"] == tag)
    source = payload.get("_canonical_source")
    if not isinstance(source, dict):
        source = {
            "kind": "api",
            "source": "SEC Company Facts API",
            "source_url": SEC_COMPANYFACTS_URL.format(cik=int(event["cik"])),
        }
    metric = {
        "event_id": event_id,
        "company_id": event.get("company_id"),
        "ticker": event.get("ticker"),
        "cik": int(event["cik"]),
        "accession_number": accession,
        "period_end": report_date,
        "document_type": form,
        "metric": "revenue",
        "value": chosen["val"],
        "unit": "USD",
        "taxonomy": "us-gaap",
        "concept": chosen["tag"],
        "frame": chosen.get("frame"),
        "fiscal_year": chosen.get("fy"),
        "fiscal_period": chosen.get("fp"),
        "filed": chosen.get("filed"),
        "source": source["source"],
        "source_url": source["source_url"],
        "source_kind": source["kind"],
        "verification": "exact accession + exact form + exact period end + USD + standard us-gaap taxonomy",
    }
    return metric, issues


def audit_revenue(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]]) -> dict[str, Any]:
    metrics: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    eligible = 0
    for event in events:
        if event.get("source_adapter") != "sec_edgar" or event.get("freshness") != "PASS":
            continue
        if event.get("document_type") not in {"10-K", "10-Q"}:
            continue
        eligible += 1
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            issues.append({"code": "INVALID_SEC_CIK", "event_id": event.get("event_id")})
            continue
        payload = payloads_by_cik.get(cik)
        if payload is None:
            issues.append({"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": event.get("event_id"), "cik": cik})
            continue
        metric, event_issues = extract_event_revenue(event, payload)
        if metric is not None:
            metrics.append(metric)
        issues.extend(event_issues)

    return {
        "schema_version": "verified-sec-revenue.v1",
        "run_at": iso_now(),
        "eligible_events_total": eligible,
        "verified_metrics_total": len(metrics),
        "metrics": metrics,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "Only standard SEC us-gaap Company Facts revenue facts matching exact accession, form, period end and USD are persisted; an accepted materialized base is preferred and the per-CIK API is used only when a required accession is not yet present.",
    }


def extract_event_inventory(event: dict[str, Any], payload: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    event_id = str(event.get("event_id") or "")
    accession = str(event.get("accession_number") or "")
    report_date = str(event.get("report_date") or "")
    form = str(event.get("document_type") or "")
    if not event_id or not accession or not report_date:
        return None, [{"code": "MISSING_EVENT_XBRL_KEY", "event_id": event_id or None}]
    if form not in {"10-K", "10-Q"}:
        return None, []

    concept = payload.get("facts", {}).get("us-gaap", {}).get(INVENTORY_CONCEPT)
    if not isinstance(concept, dict):
        return None, [{"code": "NO_STANDARD_INVENTORY_CONCEPT", "event_id": event_id, "accession_number": accession}]

    candidates = [
        fact
        for fact in concept.get("units", {}).get("USD", [])
        if fact.get("accn") == accession
        and fact.get("form") == form
        and fact.get("end") == report_date
        and isinstance(fact.get("val"), (int, float))
    ]
    if not candidates:
        return None, [{"code": "NO_VERIFIED_STANDARD_INVENTORY_FACT", "event_id": event_id, "accession_number": accession}]

    values = {candidate["val"] for candidate in candidates}
    if len(values) != 1:
        return None, [{
            "code": "AMBIGUOUS_STANDARD_INVENTORY_FACT",
            "event_id": event_id,
            "accession_number": accession,
            "values": sorted(values),
        }]

    chosen = candidates[0]
    return {
        "event_id": event_id,
        "company_id": event.get("company_id"),
        "ticker": event.get("ticker"),
        "accession_number": accession,
        "period_end": report_date,
        "document_type": form,
        "metric": "inventory_net",
        "value": chosen["val"],
        "unit": "USD",
        "taxonomy": "us-gaap",
        "concept": INVENTORY_CONCEPT,
        "frame": chosen.get("frame"),
        "fiscal_year": chosen.get("fy"),
        "fiscal_period": chosen.get("fp"),
        "filed": chosen.get("filed"),
        "source": "SEC Company Facts API",
        "source_url": SEC_COMPANYFACTS_URL.format(cik=int(event["cik"])),
        "verification": "exact accession + exact form + exact period end + USD + us-gaap InventoryNet",
    }, []


def audit_inventory(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]]) -> dict[str, Any]:
    metrics: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    eligible = 0
    for event in events:
        if event.get("source_adapter") != "sec_edgar" or event.get("freshness") != "PASS":
            continue
        if event.get("document_type") not in {"10-K", "10-Q"}:
            continue
        eligible += 1
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            issues.append({"code": "INVALID_SEC_CIK", "event_id": event.get("event_id")})
            continue
        payload = payloads_by_cik.get(cik)
        if payload is None:
            issues.append({"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": event.get("event_id"), "cik": cik})
            continue
        metric, event_issues = extract_event_inventory(event, payload)
        if metric is not None:
            metrics.append(metric)
        issues.extend(event_issues)

    return {
        "schema_version": "verified-sec-inventory.v1",
        "run_at": iso_now(),
        "eligible_events_total": eligible,
        "verified_metrics_total": len(metrics),
        "metrics": metrics,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "Only SEC us-gaap InventoryNet facts matching exact accession, form, period end and USD are persisted. Missing or conflicting values fail closed; inferred inventory values are never saved.",
    }


def extract_event_capex(event: dict[str, Any], payload: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    event_id = str(event.get("event_id") or "")
    accession = str(event.get("accession_number") or "")
    report_date = str(event.get("report_date") or "")
    form = str(event.get("document_type") or "")
    if not event_id or not accession or not report_date:
        return None, [{"code": "MISSING_EVENT_XBRL_KEY", "event_id": event_id or None}]
    if form not in ELIGIBLE_FORMS:
        return None, []

    concept = payload.get("facts", {}).get("us-gaap", {}).get(CAPEX_CONCEPT)
    if not isinstance(concept, dict):
        return None, [{"code": "NO_STANDARD_CAPEX_CONCEPT", "event_id": event_id, "accession_number": accession}]

    candidates = [
        fact
        for fact in concept.get("units", {}).get("USD", [])
        if fact.get("accn") == accession
        and fact.get("form") == form
        and fact.get("end") == report_date
        and isinstance(fact.get("val"), (int, float))
        and isinstance(fact.get("start"), str)
    ]
    if not candidates:
        return None, [{"code": "NO_VERIFIED_STANDARD_CAPEX_FACT", "event_id": event_id, "accession_number": accession}]

    signatures = {(fact["start"], fact["end"], fact["val"]) for fact in candidates}
    if len(signatures) != 1:
        return None, [{
            "code": "AMBIGUOUS_STANDARD_CAPEX_FACT",
            "event_id": event_id,
            "accession_number": accession,
            "facts": [
                {"start": start, "end": end, "value": value}
                for start, end, value in sorted(signatures)
            ],
        }]

    chosen = candidates[0]
    try:
        start = datetime.fromisoformat(chosen["start"]).date()
        end = datetime.fromisoformat(chosen["end"]).date()
    except ValueError:
        return None, [{"code": "INVALID_CAPEX_PERIOD", "event_id": event_id, "accession_number": accession}]
    if start > end:
        return None, [{"code": "INVALID_CAPEX_PERIOD", "event_id": event_id, "accession_number": accession}]

    return {
        "event_id": event_id,
        "company_id": event.get("company_id"),
        "ticker": event.get("ticker"),
        "accession_number": accession,
        "period_start": chosen["start"],
        "period_end": chosen["end"],
        "duration_days": (end - start).days + 1,
        "document_type": form,
        "metric": "capital_expenditures",
        "value": chosen["val"],
        "unit": "USD",
        "taxonomy": "us-gaap",
        "concept": CAPEX_CONCEPT,
        "frame": chosen.get("frame"),
        "fiscal_year": chosen.get("fy"),
        "fiscal_period": chosen.get("fp"),
        "filed": chosen.get("filed"),
        "source": "SEC Company Facts API",
        "source_url": SEC_COMPANYFACTS_URL.format(cik=int(event["cik"])),
        "verification": "live <=24h event + exact accession + exact form + exact period end + one unambiguous duration + USD + us-gaap PaymentsToAcquirePropertyPlantAndEquipment",
    }, []


def audit_capex(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], now: datetime) -> dict[str, Any]:
    now = now.astimezone(timezone.utc)
    metrics: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    eligible = 0
    stale = 0
    for event in events:
        if event.get("source_adapter") != "sec_edgar" or event.get("freshness") != "PASS":
            continue
        if event.get("document_type") not in ELIGIBLE_FORMS:
            continue
        live, freshness_issue = is_live_event(event, now)
        if freshness_issue is not None:
            issues.append(freshness_issue)
            continue
        if not live:
            stale += 1
            continue
        eligible += 1
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            issues.append({"code": "INVALID_SEC_CIK", "event_id": event.get("event_id")})
            continue
        payload = payloads_by_cik.get(cik)
        if payload is None:
            issues.append({"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": event.get("event_id"), "cik": cik})
            continue
        metric, event_issues = extract_event_capex(event, payload)
        if metric is not None:
            metrics.append(metric)
        issues.extend(event_issues)

    return {
        "schema_version": "verified-sec-capex.v1",
        "run_at": iso(now),
        "freshness_gate_hours": FRESHNESS_HOURS,
        "eligible_events_total": eligible,
        "stale_events_skipped_total": stale,
        "verified_metrics_total": len(metrics),
        "metrics": metrics,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "Only live <=24h SEC 10-K/10-Q us-gaap PaymentsToAcquirePropertyPlantAndEquipment facts matching exact accession, form, period end, one unambiguous duration and USD are persisted. Missing, stale, future, malformed or conflicting values never become metrics.",
    }


def select_duration_fact(
    payload: dict[str, Any],
    concept_name: str,
    accession: str,
    form: str,
    report_date: str,
    event_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    concept = payload.get("facts", {}).get("us-gaap", {}).get(concept_name)
    if not isinstance(concept, dict):
        return None, {
            "code": "NO_STANDARD_FCF_INPUT_CONCEPT",
            "event_id": event_id,
            "accession_number": accession,
            "concept": concept_name,
        }

    candidates = [
        fact
        for fact in concept.get("units", {}).get("USD", [])
        if fact.get("accn") == accession
        and fact.get("form") == form
        and fact.get("end") == report_date
        and isinstance(fact.get("val"), (int, float))
        and not isinstance(fact.get("val"), bool)
        and isinstance(fact.get("start"), str)
    ]
    if not candidates:
        return None, {
            "code": "NO_VERIFIED_FCF_INPUT_FACT",
            "event_id": event_id,
            "accession_number": accession,
            "concept": concept_name,
        }

    signatures = {(fact["start"], fact["end"], fact["val"]) for fact in candidates}
    if len(signatures) != 1:
        return None, {
            "code": "AMBIGUOUS_FCF_INPUT_FACT",
            "event_id": event_id,
            "accession_number": accession,
            "concept": concept_name,
            "facts": [
                {"start": start, "end": end, "value": value}
                for start, end, value in sorted(signatures)
            ],
        }
    return candidates[0], None


def select_fcf_inputs(
    event: dict[str, Any], payload: dict[str, Any],
) -> tuple[tuple[dict[str, Any], dict[str, str]] | None, list[dict[str, Any]]]:
    event_id = str(event.get("event_id") or "")
    accession = str(event.get("accession_number") or "")
    report_date = str(event.get("report_date") or "")
    form = str(event.get("document_type") or "")
    if not event_id or not accession or not report_date:
        return None, [{"code": "MISSING_EVENT_XBRL_KEY", "event_id": event_id or None}]
    if form not in ELIGIBLE_FORMS:
        return None, []

    ocf, ocf_issue = select_duration_fact(payload, OCF_CONCEPT, accession, form, report_date, event_id)
    capex, capex_issue = select_duration_fact(payload, CAPEX_CONCEPT, accession, form, report_date, event_id)
    issues = [issue for issue in (ocf_issue, capex_issue) if issue is not None]
    if issues:
        return None, issues
    assert ocf is not None and capex is not None

    ocf_value = ocf["val"]
    capex_value = capex["val"]
    cik = int(event["cik"])
    return ({
        "event_id": event_id,
        "company_id": event.get("company_id"),
        "ticker": event.get("ticker"),
        "accession_number": accession,
        "period_start": ocf["start"],
        "period_end": ocf["end"],
        "duration_days": None,
        "document_type": form,
        "metric": "free_cash_flow",
        "value": None,
        "unit": "USD",
        "accounting_basis": "derived-non-gaap",
        "derivation": "NetCashProvidedByUsedInOperatingActivities - PaymentsToAcquirePropertyPlantAndEquipment",
        "inputs": {
            "operating_cash_flow": {
                "taxonomy": "us-gaap",
                "concept": OCF_CONCEPT,
                "value": ocf_value,
            },
            "capital_expenditures": {
                "taxonomy": "us-gaap",
                "concept": CAPEX_CONCEPT,
                "value": capex_value,
            },
        },
        "filed": ocf.get("filed"),
        "source": "SEC Company Facts API",
        "source_url": SEC_COMPANYFACTS_URL.format(cik=cik),
        "verification": "derived only from two live <=24h SEC Company Facts USD inputs sharing exact accession, form, period start and period end; FCF is explicitly non-GAAP derived",
    }, {"start": capex["start"], "end": capex["end"]}), []


def derive_fcf(rows: dict[int, tuple[dict[str, Any], dict[str, str]]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    with TemporaryDirectory(prefix="verified-fcf-") as temp:
        root = Path(temp)
        source = root / "inputs.ndjson"
        output = root / "metrics.json"
        with source.open("w", encoding="utf-8") as port:
            for ordinal, (row, capex_period) in rows.items():
                start, end = row["period_start"], row["period_end"]
                try:
                    start_date = datetime.fromisoformat(start).date().isoformat()
                    end_date = datetime.fromisoformat(end).date().isoformat()
                except ValueError:
                    start_date = end_date = None
                values = row["inputs"]
                port.write(json.dumps({
                    "ordinal": ordinal, "start_date": start_date, "end_date": end_date,
                    "operating_start": start, "operating_end": end,
                    "capex_start": capex_period["start"], "capex_end": capex_period["end"],
                    "operating_cash_flow": str(values["operating_cash_flow"]["value"]),
                    "capital_expenditures": str(values["capital_expenditures"]["value"]),
                }) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(root), "--log-path", str(root),
             "--select", "mart_verified_sec_fcf",
             "--vars", json.dumps({"verified_fcf_input": str(source), "verified_fcf_export": str(output)})],
            cwd=ROOT / "dbt", check=True, stdout=sys.stderr,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(root / "fcf.duckdb")},
        )
        derived = json.loads(output.read_text(encoding="utf-8"))
    return derived


def audit_fcf(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], now: datetime) -> dict[str, Any]:
    now = now.astimezone(timezone.utc)
    inputs: dict[int, tuple[dict[str, Any], dict[str, str]]] = {}
    issues_by_event: dict[int, list[dict[str, Any]]] = {}
    eligible = 0
    stale = 0
    for ordinal, event in enumerate(events):
        if event.get("source_adapter") != "sec_edgar" or event.get("freshness") != "PASS":
            continue
        if event.get("document_type") not in ELIGIBLE_FORMS:
            continue
        live, freshness_issue = is_live_event(event, now)
        if freshness_issue is not None:
            issues_by_event[ordinal] = [freshness_issue]
            continue
        if not live:
            stale += 1
            continue
        eligible += 1
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            issues_by_event[ordinal] = [{"code": "INVALID_SEC_CIK", "event_id": event.get("event_id")}]
            continue
        payload = payloads_by_cik.get(cik)
        if payload is None:
            issues_by_event[ordinal] = [{"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": event.get("event_id"), "cik": cik}]
            continue
        inputs_for_event, event_issues = select_fcf_inputs(event, payload)
        if inputs_for_event is not None:
            inputs[ordinal] = inputs_for_event
        if event_issues:
            issues_by_event[ordinal] = event_issues

    metrics = []
    derived = derive_fcf(inputs)
    if [result["ordinal"] for result in derived] != list(inputs):
        raise ValueError("dbt FCF output ordinal does not match the supplied events")
    for result in derived:
        ordinal = result["ordinal"]
        row, capex_period = inputs[ordinal]
        if code := result["issue_code"]:
            issue = {"code": code, "event_id": row["event_id"], "accession_number": row["accession_number"]}
            if code == "FCF_INPUT_PERIOD_MISMATCH":
                issue["operating_cash_flow_period"] = {"start": row["period_start"], "end": row["period_end"]}
                issue["capex_period"] = capex_period
            issues_by_event[ordinal] = [issue]
        else:
            metrics.append({**row, "duration_days": result["duration_days"], "value": result["value"]})
    issues = [issue for ordinal in sorted(issues_by_event) for issue in issues_by_event[ordinal]]
    return {
        "schema_version": "verified-sec-fcf.v1",
        "run_at": iso(now),
        "freshness_gate_hours": FRESHNESS_HOURS,
        "eligible_events_total": eligible,
        "stale_events_skipped_total": stale,
        "verified_metrics_total": len(metrics),
        "metrics": metrics,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "FCF is a derived non-GAAP metric. Persist it only when live <=24h SEC 10-K/10-Q Company Facts provides one unambiguous USD us-gaap operating-cash-flow fact and one unambiguous USD us-gaap PP&E acquisition fact for the exact same accession, form, period start and period end. Missing, stale, future, malformed, mismatched or conflicting inputs never become metrics.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metric", choices=("revenue", "inventory", "capex", "fcf"))
    metric = parser.parse_args().metric
    now = datetime.now(timezone.utc)
    events = load_ndjson(EVENTS_PATH)
    user_agent = os.environ.get("SEC_USER_AGENT", "")
    required_by_cik: dict[int, set[str]] = {}
    for event in events:
        if event.get("source_adapter") != "sec_edgar" or event.get("freshness") != "PASS":
            continue
        if event.get("document_type") not in ELIGIBLE_FORMS:
            continue
        if metric in {"capex", "fcf"}:
            live, issue = is_live_event(event, now)
            if issue is not None or not live:
                continue
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            continue
        if metric == "revenue":
            accession = str(event.get("accession_number") or "")
            if accession:
                required_by_cik.setdefault(cik, set()).add(accession)
        else:
            required_by_cik.setdefault(cik, set())

    if metric == "revenue":
        payloads = {
            cik: load_companyfacts(cik, user_agent, required_accessions=accessions)
            for cik, accessions in sorted(required_by_cik.items())
        }
        result = audit_revenue(events, payloads)
    else:
        payloads = {
            cik: request_json(SEC_COMPANYFACTS_URL.format(cik=cik), user_agent)
            for cik in required_by_cik
        }
        if metric == "inventory":
            result = audit_inventory(events, payloads)
        else:
            audit = audit_capex if metric == "capex" else audit_fcf
            result = audit(events, payloads, now)

    output = LEDGER_DIR / f"verified_{metric}_latest.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
