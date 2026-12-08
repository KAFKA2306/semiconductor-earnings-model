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


STANDARD_CONTRACTS = {
    "revenue": "Only standard SEC us-gaap Company Facts revenue facts matching exact accession, form, period end and USD are persisted; an accepted materialized base is preferred and the per-CIK API is used only when a required accession is not yet present.",
    "inventory": "Only SEC us-gaap InventoryNet facts matching exact accession, form, period end and USD are persisted. Missing or conflicting values fail closed; inferred inventory values are never saved.",
}


def standard_result(
    event: dict[str, Any], payload: dict[str, Any], result: dict[str, Any], metric: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    event_id = str(event["event_id"])
    accession = str(event["accession_number"])
    form = str(event["document_type"])
    if code := result["issue_code"]:
        issue = {"code": code, "event_id": event_id, "accession_number": accession}
        if code.startswith("AMBIGUOUS_"):
            issue["values"] = sorted(row["value"] for row in result["signatures"])
        if code == "NO_MATCHING_REVENUE_DURATION":
            issue["document_type"] = form
        return None, [issue]
    chosen = result["fact"]
    source_url = SEC_COMPANYFACTS_URL.format(cik=int(event["cik"]))
    source = payload.get("_canonical_source") if metric == "revenue" else None
    if not isinstance(source, dict):
        source = {"kind": "api", "source": "SEC Company Facts API", "source_url": source_url}
    details = {
        "event_id": event_id,
        "company_id": event.get("company_id"),
        "ticker": event.get("ticker"),
    }
    if metric == "revenue":
        details["cik"] = int(event["cik"])
    details.update({
        "accession_number": accession,
        "period_end": str(event["report_date"]),
        "document_type": form,
        "metric": "inventory_net" if metric == "inventory" else metric,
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
    })
    if metric == "revenue":
        details["source_kind"] = source["kind"]
    details["verification"] = "exact accession + exact form + exact period end + USD + " + (
        "standard us-gaap taxonomy" if metric == "revenue" else "us-gaap InventoryNet"
    )
    return details, []


def extract_single_standard(event: dict[str, Any], payload: dict[str, Any], metric: str):
    row, issues = sec_event_input(event, payload, metric)
    if row is None:
        return None, issues
    return standard_result(event, payload, derive_sec_facts({0: row}, metric=metric)[0], metric)


def extract_event_revenue(event: dict[str, Any], payload: dict[str, Any]):
    return extract_single_standard(event, payload, "revenue")


def extract_event_inventory(event: dict[str, Any], payload: dict[str, Any]):
    return extract_single_standard(event, payload, "inventory")


def audit_standard(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], metric: str):
    inputs, issues_by_event, eligible, _ = collect_sec_inputs(events, payloads_by_cik, None, metric=metric)
    metrics = []
    for result in derive_sec_facts(inputs, metric=metric):
        ordinal = result["ordinal"]
        event = events[ordinal]
        fact, issues = standard_result(event, payloads_by_cik[int(event["cik"])], result, metric)
        if issues:
            issues_by_event[ordinal] = issues
        else:
            metrics.append(fact)
    issues = [issue for ordinal in sorted(issues_by_event) for issue in issues_by_event[ordinal]]
    return {
        "schema_version": f"verified-sec-{metric}.v1",
        "run_at": iso_now(),
        "eligible_events_total": eligible,
        "verified_metrics_total": len(metrics),
        "metrics": metrics,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": STANDARD_CONTRACTS[metric],
    }


def format_capex(event: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    chosen = result["fact"]
    return {
        "event_id": str(event["event_id"]),
        "company_id": event.get("company_id"),
        "ticker": event.get("ticker"),
        "accession_number": str(event["accession_number"]),
        "period_start": chosen["start"],
        "period_end": chosen["end"],
        "duration_days": result["duration_days"],
        "document_type": str(event["document_type"]),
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
    }


def audit_capex(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], now: datetime) -> dict[str, Any]:
    now = now.astimezone(timezone.utc)
    inputs, issues_by_event, eligible, stale = collect_sec_inputs(events, payloads_by_cik, now, metric="capex")
    metrics = []
    for result in derive_sec_facts(inputs, metric="capex"):
        ordinal = result["ordinal"]
        event = events[ordinal]
        if code := result["issue_code"]:
            issue = {
                "code": code, "event_id": str(event["event_id"]),
                "accession_number": str(event["accession_number"]),
            }
            if code == "AMBIGUOUS_STANDARD_CAPEX_FACT":
                issue["facts"] = ordered_signatures(result["signatures"])
            issues_by_event[ordinal] = [issue]
        else:
            metrics.append(format_capex(event, result))
    issues = [issue for ordinal in sorted(issues_by_event) for issue in issues_by_event[ordinal]]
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


def sec_facts(
    payload: dict[str, Any], concept_names: tuple[str, ...], metric: str,
) -> list[dict[str, Any]] | None:
    concepts = payload.get("facts", {}).get("us-gaap", {})
    rows = []
    has_concept = metric == "revenue"
    for tag in concept_names:
        concept = concepts.get(tag)
        if not isinstance(concept, dict):
            continue
        has_concept = True
        for fact in concept.get("units", {}).get("USD", []):
            value = fact.get("val")
            start, end = fact.get("start"), fact.get("end")
            if not isinstance(value, (int, float)) or (metric == "fcf" and isinstance(value, bool)):
                continue
            if metric in {"fcf", "capex"} and not (isinstance(start, str) and isinstance(end, str)):
                continue
            start_date = end_date = None
            if metric != "inventory":
                try:
                    parse = date.fromisoformat if metric == "revenue" else lambda v: datetime.fromisoformat(v).date()
                    start_date, end_date = parse(str(start)).isoformat(), parse(str(end)).isoformat()
                except ValueError:
                    start_date = end_date = None
            # Keep exact Python numeric equality without rounding large integers to doubles.
            value_key = (
                str(int(value)) if isinstance(value, bool) or (isinstance(value, float) and value.is_integer())
                else str(value)
            )
            rows.append({
                "tag": tag, "accn": fact.get("accn"), "form": fact.get("form"),
                "start": start, "end": end, "has_start": "start" in fact,
                "frame": fact.get("frame"), "fy": fact.get("fy"), "fp": fact.get("fp"),
                "start_date": start_date, "end_date": end_date, "val": value,
                "value_text": str(value), "value_key": value_key, "filed": fact.get("filed"),
            })
    return rows if has_concept else None


def format_fcf(event: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    event_id = str(event["event_id"])
    accession = str(event["accession_number"])
    form = str(event["document_type"])
    cik = int(event["cik"])
    ocf, capex = result["ocf"], result["capex"]
    return {
        "event_id": event_id,
        "company_id": event.get("company_id"),
        "ticker": event.get("ticker"),
        "accession_number": accession,
        "period_start": ocf["start"],
        "period_end": ocf["end"],
        "duration_days": result["duration_days"],
        "document_type": form,
        "metric": "free_cash_flow",
        "value": result["value"],
        "unit": "USD",
        "accounting_basis": "derived-non-gaap",
        "derivation": "NetCashProvidedByUsedInOperatingActivities - PaymentsToAcquirePropertyPlantAndEquipment",
        "inputs": {
            "operating_cash_flow": {
                "taxonomy": "us-gaap",
                "concept": OCF_CONCEPT,
                "value": ocf["val"],
            },
            "capital_expenditures": {
                "taxonomy": "us-gaap",
                "concept": CAPEX_CONCEPT,
                "value": capex["val"],
            },
        },
        "filed": ocf.get("filed"),
        "source": "SEC Company Facts API",
        "source_url": SEC_COMPANYFACTS_URL.format(cik=cik),
        "verification": "derived only from two live <=24h SEC Company Facts USD inputs sharing exact accession, form, period start and period end; FCF is explicitly non-GAAP derived",
    }


def ordered_signatures(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(facts, key=lambda fact: (fact["start"], fact["end"], fact["value"]))


def derive_sec_facts(rows: dict[int, dict[str, Any]], *, metric: str) -> list[dict[str, Any]]:
    if not rows:
        return []
    with TemporaryDirectory(prefix="verified-sec-facts-") as temp:
        root = Path(temp)
        source = root / "inputs.ndjson"
        output = root / "metrics.json"
        with source.open("w", encoding="utf-8") as port:
            for ordinal, row in rows.items():
                port.write(json.dumps({"ordinal": ordinal, **row}) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(root), "--log-path", str(root),
             "--select", "mart_verified_sec_facts",
             "--vars", json.dumps({"verified_sec_facts_input": str(source), "verified_sec_facts_export": str(output), "verified_sec_facts_metric": metric})],
            cwd=ROOT / "dbt", check=True, stdout=sys.stderr,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(root / "sec_facts.duckdb")},
        )
        derived = json.loads(output.read_text(encoding="utf-8"))
    if [result["ordinal"] for result in derived] != list(rows):
        raise ValueError("dbt SEC facts output ordinal does not match the supplied events")
    return derived


def sec_event_input(event: dict[str, Any], payload: dict[str, Any], metric: str):
    event_id = str(event.get("event_id") or "")
    accession = str(event.get("accession_number") or "")
    period_end = str(event.get("report_date") or "")
    form = str(event.get("document_type") or "")
    if not (event_id and accession and period_end):
        return None, [{"code": "MISSING_EVENT_XBRL_KEY", "event_id": event_id or None}]
    if form not in ELIGIBLE_FORMS:
        return None, []
    tag_sets = {"revenue": REVENUE_TAGS, "inventory": (INVENTORY_CONCEPT,)}
    tags = tag_sets.get(metric, (CAPEX_CONCEPT,))
    row = {"accession": accession, "report_date": period_end, "form": form,
           "facts": sec_facts(payload, tags, metric)}
    if metric == "fcf":
        row["ocf_facts"] = sec_facts(payload, (OCF_CONCEPT,), metric)
    return row, []


def collect_sec_inputs(
    events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], now: datetime | None, *, metric: str,
) -> tuple[dict[int, dict[str, Any]], dict[int, list[dict[str, Any]]], int, int]:
    inputs: dict[int, dict[str, Any]] = {}
    issues_by_event: dict[int, list[dict[str, Any]]] = {}
    eligible = 0
    stale = 0
    for ordinal, event in enumerate(events):
        if event.get("source_adapter") != "sec_edgar" or event.get("freshness") != "PASS":
            continue
        if event.get("document_type") not in ELIGIBLE_FORMS:
            continue
        if now is not None:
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
        row, issues = sec_event_input(event, payload, metric)
        if issues:
            issues_by_event[ordinal] = issues
        if row is not None:
            inputs[ordinal] = row
    return inputs, issues_by_event, eligible, stale


def audit_fcf(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], now: datetime) -> dict[str, Any]:
    now = now.astimezone(timezone.utc)
    inputs, issues_by_event, eligible, stale = collect_sec_inputs(events, payloads_by_cik, now, metric="fcf")
    metrics = []
    for result in derive_sec_facts(inputs, metric="fcf"):
        ordinal = result["ordinal"]
        event = events[ordinal]
        context = {"event_id": str(event["event_id"]), "accession_number": str(event["accession_number"])}
        failures = []
        for leg, concept in (("ocf", OCF_CONCEPT), ("capex", CAPEX_CONCEPT)):
            if code := result[f"{leg}_issue"]:
                issue = {"code": code, **context, "concept": concept}
                if code == "AMBIGUOUS_FCF_INPUT_FACT":
                    issue["facts"] = ordered_signatures(result[f"{leg}_signatures"])
                failures.append(issue)
        if code := result["period_issue"]:
            issue = {"code": code, **context}
            if code == "FCF_INPUT_PERIOD_MISMATCH":
                issue["operating_cash_flow_period"] = {k: result["ocf"][k] for k in ("start", "end")}
                issue["capex_period"] = {k: result["capex"][k] for k in ("start", "end")}
            failures.append(issue)
        if failures:
            issues_by_event[ordinal] = failures
        else:
            metrics.append(format_fcf(event, result))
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
        result = audit_standard(events, payloads, "revenue")
    else:
        payloads = {
            cik: request_json(SEC_COMPANYFACTS_URL.format(cik=cik), user_agent)
            for cik in required_by_cik
        }
        if metric == "inventory":
            result = audit_standard(events, payloads, "inventory")
        else:
            audit = audit_capex if metric == "capex" else audit_fcf
            result = audit(events, payloads, now)

    output = LEDGER_DIR / f"verified_{metric}_latest.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
