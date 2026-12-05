from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "data" / "earnings_ledger"
PUBLIC = ROOT / "site" / "public" / "api" / "v1" / "earnings-ledger" / "index.json"
SNAPSHOT = LEDGER / "publication_latest.json"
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


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_events(path: Path) -> list[dict]:
    if not path.exists():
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


def _dbt_export(model: str, work: Path, **variables: str) -> None:
    subprocess.run(
        ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
         "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
         "--select", model, "--vars", json.dumps(variables)],
        cwd=ROOT / "dbt", check=True, stdout=sys.stderr,
        env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "publication.duckdb"),
             "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
    )


def project_public_events(events: list[dict], run_at: datetime) -> tuple[list[dict], int]:
    if not events:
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
        _dbt_export(
            "mart_earnings_ledger_publication", root,
            earnings_publication_input=str(source),
            earnings_publication_run_at=run_at.replace(tzinfo=None).isoformat(),
            earnings_publication_export=str(output),
        )
        classified = json.loads(output.read_text(encoding="utf-8"))
    for row in classified:
        if row["disposition"] in {"future", "invalid"}:
            raise SystemExit(f"{row['disposition']} event cannot be published: {row['record']['event_id']}")
    return (
        [row["record"] for row in classified if row["disposition"] == "publish"],
        sum(row["disposition"] == "expired" for row in classified),
    )


def build_publication() -> dict:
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
    events = load_events(LEDGER / "events.ndjson")
    ledger_accepted_total = ledger_audit.get("accepted_events_total")
    if ledger_accepted_total != len(events):
        raise SystemExit(
            f"accepted event count mismatch: audit={ledger_accepted_total} events={len(events)}"
        )

    safe_events, expired_events_total = project_public_events(events, run_at)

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


def _status_by_source(registry: dict[str, Any], audit: dict[str, Any]) -> dict[str, dict[str, Any]]:
    sources = registry.get("sources")
    if not isinstance(sources, list) or not sources:
        raise RuntimeError("source registry must contain sources")
    source_ids = [source.get("id") for source in sources]
    if any(not source_id for source_id in source_ids) or len(source_ids) != len(set(source_ids)):
        raise RuntimeError("source registry ids must be unique and non-empty")

    statuses = audit.get("source_status")
    if not isinstance(statuses, list):
        raise RuntimeError("audit source_status must be a list")
    by_source: dict[str, dict[str, Any]] = {}
    for item in statuses:
        source_id = item.get("source_id")
        if source_id in by_source:
            raise RuntimeError(f"duplicate audit source status: {source_id}")
        by_source[source_id] = item
    if set(by_source) != set(source_ids):
        raise RuntimeError("audit source_status must cover registry sources exactly")
    if any(item.get("status") == "error" for item in by_source.values()):
        raise RuntimeError("cannot persist source cursor from failed source collection")
    return by_source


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
    status_by_source = _status_by_source(registry, audit)

    input_rows = []
    for disposition, rows in (("accepted", accepted), ("rejected", rejected)):
        for row in rows:
            event_id = row.get("event_id")
            published_at = row.get("published_at")
            if not event_id or not published_at:
                raise RuntimeError("ledger row missing event_id/published_at")
            published = parse_dt(str(published_at))
            if published > run_at + timedelta(minutes=5):
                raise RuntimeError(f"future published_at in ledger row: {event_id}")
            adapter, company_id = row.get("source_adapter"), row.get("company_id")
            if not adapter or not company_id:
                raise RuntimeError("ledger row missing source_adapter/company_id")
            input_rows.append({
                "adapter": adapter,
                "company_id": company_id,
                "event_id": str(event_id),
                "published_at": iso(published),
                "disposition": disposition,
            })
    source_rows = [{
        "source_id": str(source["id"]),
        "adapter": source.get("adapter"),
        "enabled": bool(source.get("enabled", True)),
        "collection_status": status_by_source[str(source["id"])].get("status"),
    } for source in registry["sources"]]
    output_sources = []
    with TemporaryDirectory(prefix="earnings-source-state-") as temp:
        work = Path(temp)
        source, output = work / "sources.json", work / "result.json"
        source.write_text(json.dumps({"sources": source_rows, "rows": input_rows}), encoding="utf-8")
        _dbt_export("mart_earnings_source_state", work,
                    earnings_source_state_input=str(source), earnings_source_state_export=str(output))
        for item in load_json(output):
            record = item["record"]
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


def _load_required_events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_source_state() -> int:
    result = build_source_state(
        load_json(LEDGER / "source_registry.json"),
        load_json(LEDGER / "audit_latest.json"),
        load_json(LEDGER / "state.json"),
        _load_required_events(LEDGER / "events.ndjson"),
        _load_required_events(LEDGER / "rejected.ndjson"),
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


def identity_keys(row: dict[str, Any]) -> set[str]:
    keys: set[str] = set()

    event_id = row.get("event_id")
    if isinstance(event_id, str) and event_id.strip():
        keys.add(f"event_id:{event_id.strip()}")

    source_adapter = row.get("source_adapter")
    accession = row.get("accession_number")
    if source_adapter == "sec_edgar" and isinstance(accession, str) and accession.strip():
        normalized_accession = accession.replace("-", "").strip()
        if normalized_accession:
            keys.add(f"sec_accession:{normalized_accession}")

    source_url = normalize_url(row.get("source_url"))
    if source_url:
        keys.add(f"source_url:{source_url}")

    return keys


def audit_cross_ledger_identity(accepted: list[dict], rejected: list[dict]) -> dict:
    with TemporaryDirectory(prefix="earnings-identity-") as temp:
        work = Path(temp)
        source, output = work / "events.ndjson", work / "identity.json"
        with source.open("w", encoding="utf-8") as port:
            for ledger, rows in (("accepted", accepted), ("rejected", rejected)):
                for ordinal, row in enumerate(rows, start=1):
                    event_id = row.get("event_id")
                    port.write(json.dumps({
                        "ledger": ledger,
                        "ordinal": ordinal,
                        "event_id": event_id if isinstance(event_id, str) and event_id.strip() else None,
                        "identities": sorted(identity_keys(row)),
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


def coherence_count(value: object) -> dict[str, int | str] | None:
    return {"value": int(value), "label": str(value)} if isinstance(value, int) else None


def audit_run_coherence(ledger: Path = LEDGER) -> dict:
    issues: list[str] = []
    artifacts: list[dict] = []
    payloads: dict[str, dict] = {}

    for name in COHERENCE_ARTIFACTS:
        path = ledger / name
        if not path.is_file():
            issues.append(f"MISSING_ARTIFACT:{name}")
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            issues.append(f"INVALID_JSON:{name}:{type(exc).__name__}")
            continue
        payloads[name] = payload

        status = payload.get("status", payload.get("audit_status"))
        artifact_issues = payload.get("issues", [])
        schema_version = payload.get("schema_version")
        if status != "PASS":
            issues.append(f"NON_PASS_STATUS:{name}:{status}")
        if not isinstance(artifact_issues, list):
            issues.append(f"INVALID_ISSUES_FIELD:{name}")
        elif artifact_issues:
            issues.append(f"ARTIFACT_HAS_ISSUES:{name}:{len(artifact_issues)}")
        if not isinstance(schema_version, str) or not schema_version:
            issues.append(f"MISSING_SCHEMA_VERSION:{name}")

        artifacts.append(
            {
                "artifact": name,
                "schema_version": schema_version,
                "status": status,
                "issues_total": len(artifact_issues) if isinstance(artifact_issues, list) else None,
            }
        )

    ledger_audit = payloads.get("audit_latest.json")
    publication = payloads.get("publication_latest.json")
    state: dict[str, Any] = {"run_bound": [], "max_skew_seconds": MAX_RUN_SKEW_SECONDS}
    if ledger_audit is not None:
        ledger_run_at_raw = ledger_audit.get("run_at")
        try:
            ledger_run_at = parse_coherence_timestamp(ledger_run_at_raw, field="audit_latest.json.run_at")
        except (TypeError, ValueError) as exc:
            issues.append(f"INVALID_LEDGER_RUN_AT:{exc}")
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
                "accepted": coherence_count(ledger_audit.get("accepted_events_total")),
                "source_total": coherence_count(publication.get(
                    "ledger_accepted_events_total",
                    publication.get("events_total", publication.get("accepted_events_total")),
                )),
                "published": coherence_count(publication.get("accepted_events_total")),
                "expired": coherence_count(publication.get("expired_events_total", 0)),
                "ledger_run_at": ledger_run_at_raw if isinstance(ledger_run_at_raw, str) and ledger_run_at_raw else None,
                "source_run_at": source_run_at if isinstance(source_run_at, str) and source_run_at else None,
            }

    if state["run_bound"] or "publication" in state:
        with TemporaryDirectory(prefix="earnings-coherence-") as temp:
            work = Path(temp)
            source, output = work / "runs.json", work / "issues.json"
            source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            _dbt_export(
                "mart_earnings_run_coherence", work,
                earnings_coherence_input=str(source), earnings_coherence_export=str(output),
            )
            issues.extend(row["issue"] for row in json.loads(output.read_text(encoding="utf-8")))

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


def main() -> int | None:
    parser = argparse.ArgumentParser(description="Publish the earnings ledger and its supporting artifacts")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--source-state", action="store_true")
    mode.add_argument("--cross-ledger-identity", action="store_true")
    mode.add_argument("--run-coherence", action="store_true")
    args = parser.parse_args()
    if args.source_state:
        return write_source_state()
    if args.cross_ledger_identity:
        return write_cross_ledger_identity()
    if args.run_coherence:
        return write_run_coherence()
    payload = build_publication()
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    SNAPSHOT.write_text(text, encoding="utf-8")
    PUBLIC.parent.mkdir(parents=True, exist_ok=True)
    PUBLIC.write_text(text, encoding="utf-8")
    print(
        f"published {payload['accepted_events_total']} fresh audited earnings events; "
        f"excluded {payload['expired_events_total']} expired events"
    )


if __name__ == "__main__":
    raise SystemExit(main())
