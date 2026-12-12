from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from src.io.api import build_projection
from src.ingest_google_sheets import DEFAULT_SPREADSHEET_ID, build_import, read_xlsx_sheets
from src.infrastructure_ledger import (
    BACKLOG_OBSERVATION_FIELDS,
    DERIVED_METRICS, blank_to_none, canonical_key, load_json, load_jsonl,
    normalize_header, validate_fact, validate_provenance, write_json,
)

ROOT = Path(__file__).resolve().parents[1]

DATASETS = {
    "fact": "data/canonical/facts.jsonl",
    "event": "data/canonical/events.jsonl",
    "project": "data/canonical/capex_projects.jsonl",
    "facility": "data/canonical/facilities.jsonl",
    "commitment": "data/canonical/customer_commitments.jsonl",
    "backlog": "data/canonical/orders_backlog.jsonl",
}


def validate(root: Path = ROOT) -> dict[str, Any]:
    errors: list[str] = []
    counts: dict[str, int] = {}
    for record_type, rel in DATASETS.items():
        records = load_jsonl(root / rel)
        counts[record_type] = len(records)
        keys = [canonical_key(record_type, row) for row in records]
        dupes = [key for key, count in Counter(keys).items() if count > 1]
        if dupes:
            errors.append(f"{record_type}: duplicate keys: {dupes[:10]}")
        for row in records:
            if record_type == "fact":
                for err in validate_fact(row):
                    errors.append(f"fact:{row.get('fact_id')}:{err}")
                if row.get("metric") in DERIVED_METRICS:
                    errors.append(f"fact:{row.get('fact_id')}:derived metric in canonical")
            if record_type == "backlog" and row.get("order_activity") is not None:
                if (row["order_activity"] != "production_order_received"
                        or row.get("metric") != "new_orders" or row.get("basis") != "reported"
                        or not row.get("period_start") or not row.get("period_end")
                        or not row.get("published_at") or not row.get("source_url")):
                    errors.append(f"backlog:{row.get('record_id')}:invalid order activity evidence")
            for err in validate_provenance(row):
                errors.append(f"{record_type}:{canonical_key(record_type, row)}:{err}")
            if row.get("value") is None and row.get("null_reason") is None and record_type == "fact":
                errors.append(f"fact:{row.get('fact_id')}:NULL without null_reason")
    registry = load_json(root / "data/registry/entities.json", {"entities": []}) or {"entities": []}
    entity_ids = [str(x.get("entity_id") or x.get("id") or "") for x in registry.get("entities", [])]
    if len(entity_ids) != len(set(entity_ids)):
        errors.append("entity registry contains duplicate entity_id")
    return {"status": "PASS" if not errors else "FAIL", "counts": counts, "entity_count": len(entity_ids), "errors": errors}


def _projection_snapshot(projection: dict[str, list[list[Any]]], spreadsheet_id: str = "canonical-regenerated") -> dict[str, Any]:
    body = json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema_version": "google-sheets-raw.v1",
        "spreadsheet_id": spreadsheet_id,
        "source_name": "google_sheets",
        "imported_at": "1970-01-01T00:00:00Z",
        "source_sha256": hashlib.sha256(body).hexdigest(),
        "sheets": [{"name": name, "classification": "projection", "rows": rows} for name, rows in projection.items()],
    }


def _signature(record_type: str, row: dict[str, Any]) -> tuple[Any, ...]:
    if record_type == "fact":
        return (canonical_key(record_type, row), row.get("value"), row.get("unit"))
    if record_type == "event":
        return (row.get("event_id"), row.get("entity_id"), row.get("event_type"), row.get("announcement_date"), row.get("status"))
    if record_type == "project":
        plan = row.get("capex_plan") or {}
        return (row.get("project_id"), row.get("entity_id"), row.get("event_type"), row.get("project_name"), plan.get("low"), plan.get("high"), row.get("capacity_before"), row.get("capacity_after"), row.get("status"))
    if record_type == "facility":
        return (row.get("facility_id"), row.get("entity_id"), row.get("facility_name"), row.get("fiscal_year"))
    if record_type == "commitment":
        return (row.get("commitment_id"), row.get("entity_id"), row.get("customer_name"), row.get("commitment_type"), row.get("amount"), row.get("volume"))
    if record_type == "backlog":
        return tuple(row.get(key) for key in ("record_id", "entity_id", "fiscal_year", "segment",
            "orders_received", "order_backlog", "currency", *BACKLOG_OBSERVATION_FIELDS))
    raise KeyError(record_type)


def validate_round_trip(
    root: Path = ROOT, *, projection: dict[str, list[list[Any]]] | None = None,
) -> dict[str, Any]:
    if projection is None:
        projection = build_projection(root)
    snapshot = _projection_snapshot(projection)
    original = {
        "fact": load_jsonl(root / "data/canonical/facts.jsonl"),
        "event": load_jsonl(root / "data/canonical/events.jsonl"),
        "project": load_jsonl(root / "data/canonical/capex_projects.jsonl"),
        "facility": load_jsonl(root / "data/canonical/facilities.jsonl"),
        "commitment": load_jsonl(root / "data/canonical/customer_commitments.jsonl"),
        "backlog": load_jsonl(root / "data/canonical/orders_backlog.jsonl"),
    }
    with tempfile.TemporaryDirectory() as td:
        temp_root = Path(td)
        write_json(temp_root / "data/primary/entities.json", {"entities": []})
        _, payload = build_import(snapshot, root=temp_root)
    regenerated = {
        "fact": payload["facts"],
        "event": payload["events"],
        "project": payload["projects"],
        "facility": payload["facilities"],
        "commitment": payload["commitments"],
        "backlog": payload["backlog"],
    }
    mismatches: dict[str, Any] = {}
    for record_type in original:
        before = sorted(_signature(record_type, row) for row in original[record_type])
        after = sorted(_signature(record_type, row) for row in regenerated[record_type])
        if before != after:
            mismatches[record_type] = {"before_count": len(before), "after_count": len(after), "before_only": [x for x in before if x not in after][:10], "after_only": [x for x in after if x not in before][:10]}
    return {"status": "PASS" if not mismatches else "FAIL", "mismatches": mismatches, "tabs": list(projection)}


def _dict_rows(rows: list[list[Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    headers = [normalize_header(value) for value in rows[0]]
    out: list[dict[str, Any]] = []
    for raw in rows[1:]:
        row = {
            headers[i]: blank_to_none(raw[i] if i < len(raw) else None)
            for i in range(len(headers))
            if headers[i]
        }
        if any(value is not None for value in row.values()):
            out.append(row)
    return out


def _sheet(snapshot: dict[str, Any], name: str) -> list[dict[str, Any]]:
    for sheet in snapshot.get("sheets", []):
        if normalize_header(sheet.get("name")) == normalize_header(name):
            return _dict_rows(sheet.get("rows") or [])
    return []


def _projection_rows(projection: dict[str, list[list[Any]]], name: str) -> list[dict[str, Any]]:
    return _dict_rows(projection.get(name, []))


def _norm(value: Any) -> str | None:
    value = blank_to_none(value)
    return None if value is None else str(value)


def validate_source_round_trip(
    root: Path = ROOT, *, projection: dict[str, list[list[Any]]] | None = None,
) -> dict[str, Any]:
    matches = sorted((root / "data/raw/google_sheets_import" / DEFAULT_SPREADSHEET_ID).glob("*/source.xlsx"))
    if not matches:
        return {"status": "FAIL", "errors": ["archived source.xlsx not found"], "checks": {}}

    source_path = matches[-1]
    snapshot = {"sheets": read_xlsx_sheets(source_path.read_bytes())}
    if projection is None:
        projection = build_projection(root)
    errors: list[str] = []
    checks: dict[str, int] = {}

    # 1) Every source issuer must survive in regenerated Company_Master.
    source_entities = _sheet(snapshot, "Issuer_Master")
    projected_entities = {
        str(row.get("entity_id")): row
        for row in _projection_rows(projection, "Company_Master")
        if row.get("entity_id") is not None
    }
    registry = load_json(root / "data/registry/entities.json", {"entities": []}) or {"entities": []}
    canonical_entities = {
        str(row.get("entity_id") or row.get("id")): row
        for row in registry.get("entities", [])
        if row.get("entity_id") or row.get("id")
    }
    for row in source_entities:
        entity_id = _norm(row.get("issuer_id") or row.get("entity_id"))
        target = projected_entities.get(entity_id or "")
        canonical = canonical_entities.get(entity_id or "")
        if target is None or canonical is None:
            errors.append(f"missing projected entity:{entity_id}")
            continue

        source_name = _norm(row.get("company_name"))
        name_values = {_norm(canonical.get("company_name")), _norm(canonical.get("name"))}
        name_values.update(_norm(value) for value in (canonical.get("aliases") or []))
        if source_name and source_name not in name_values:
            errors.append(f"entity:{entity_id}:company_name_not_preserved:{source_name!r}")

        for field, source_field, aliases_field in (
            ("country", "country", None),
            ("currency", "reporting_currency", None),
            ("role", "primary_role", "role_aliases"),
        ):
            before = _norm(row.get(source_field) or (row.get("currency") if field == "currency" else None))
            if before is None:
                continue
            values = {_norm(canonical.get(field))}
            if aliases_field:
                values.update(_norm(value) for value in (canonical.get(aliases_field) or []))
            if before not in values:
                errors.append(f"entity:{entity_id}:{field}_not_preserved:{before!r}")
    checks["source_entities"] = len(source_entities)

    # 2) Index membership is canonicalized into Company_Master.index_membership.
    membership_index: dict[str, set[tuple[str | None, str | None, str | None, str | None]]] = {}
    for entity_id, row in projected_entities.items():
        raw = row.get("index_membership")
        try:
            memberships = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except json.JSONDecodeError:
            memberships = []
        membership_index[entity_id] = {
            (
                _norm(item.get("index_name")),
                _norm(item.get("as_of_date")),
                _norm(item.get("security_ticker_or_code")),
                _norm(item.get("source_url")),
            )
            for item in memberships
        }
    source_memberships = _sheet(snapshot, "Index_Membership")
    for row in source_memberships:
        entity_id = _norm(row.get("issuer_id") or row.get("entity_id"))
        signature = (
            _norm(row.get("index_name")),
            _norm(row.get("as_of_date")),
            _norm(row.get("security_ticker_or_code")),
            _norm(row.get("source_url")),
        )
        if signature not in membership_index.get(entity_id or "", set()):
            errors.append(f"missing index membership:{entity_id}:{signature}")
    checks["source_index_memberships"] = len(source_memberships)

    # 3) Every CapEx event must survive in lifecycle and project views with key quantitative fields.
    lifecycle = {
        str(row.get("event_id")): row
        for row in _projection_rows(projection, "Project_Lifecycle")
        if row.get("event_id") is not None
    }
    projects = {
        str(row.get("event_id") or row.get("project_id")): row
        for row in _projection_rows(projection, "CapEx_Projects")
        if row.get("event_id") is not None or row.get("project_id") is not None
    }
    source_events = _sheet(snapshot, "CapEx_Events")
    for row in source_events:
        event_id = _norm(row.get("event_id"))
        event = lifecycle.get(event_id or "")
        project = projects.get(event_id or "")
        if event is None:
            errors.append(f"missing lifecycle event:{event_id}")
            continue
        if project is None:
            errors.append(f"missing capex project:{event_id}")
            continue
        for field, before, after in (
            ("entity_id", row.get("issuer_id"), event.get("entity_id")),
            ("announcement_date", row.get("announced_date"), event.get("announcement_date")),
            ("project_name", row.get("project_name"), event.get("project_name")),
            ("status", row.get("status"), event.get("status")),
            ("source_url", row.get("source_url"), event.get("source_url")),
            ("capex_plan_low", row.get("amount_low_local_mm"), project.get("capex_plan_low")),
            ("capex_plan_high", row.get("amount_high_local_mm"), project.get("capex_plan_high")),
            ("currency", row.get("currency"), project.get("currency")),
            ("capacity_metric", row.get("capacity_metric"), project.get("capacity_metric")),
            ("capacity_before", row.get("capacity_current"), project.get("capacity_before")),
            ("capacity_after", row.get("capacity_target"), project.get("capacity_after")),
            ("capacity_unit", row.get("capacity_unit"), project.get("capacity_unit")),
        ):
            if _norm(before) != _norm(after):
                errors.append(f"event:{event_id}:{field}:{before!r}!={after!r}")
    checks["source_capex_events"] = len(source_events)

    # 4) Original source URLs, including index-source URLs, must survive in regenerated Sources.
    source_urls = {
        _norm(row.get("source_url"))
        for sheet_name in ("Index_Membership", "CapEx_Events", "Sources")
        for row in _sheet(snapshot, sheet_name)
        if _norm(row.get("source_url"))
    }
    projected_urls = {
        _norm(row.get("source_url"))
        for row in _projection_rows(projection, "Sources")
        if _norm(row.get("source_url"))
    }
    missing_urls = sorted(url for url in source_urls if url not in projected_urls)
    for url in missing_urls:
        errors.append(f"missing regenerated source_url:{url}")
    checks["source_urls"] = len(source_urls)

    # Header-only canonical/derived tabs must not gain fabricated source records during migration.
    for tab in ("Financials", "Demand_Commitments", "Capacity_Metrics", "Decision_View"):
        count = len(_sheet(snapshot, tab))
        if count:
            errors.append(f"unexpected non-header source rows in {tab}:{count}")
        checks[f"source_{normalize_header(tab)}_rows"] = count

    return {
        "status": "PASS" if not errors else "FAIL",
        "source_archive": str(source_path.relative_to(root)),
        "checks": checks,
        "errors": errors,
    }


def validation_results(root: Path, *, with_round_trip: bool) -> Iterator[dict[str, Any]]:
    yield validate(root)
    if with_round_trip:
        projection = build_projection(root)
        yield validate_round_trip(root, projection=projection)
        yield validate_source_round_trip(root, projection=projection)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--with-round-trip", action="store_true")
    mode.add_argument("--round-trip-only", action="store_true")
    mode.add_argument("--source-round-trip-only", action="store_true")
    args = parser.parse_args()
    if args.round_trip_only:
        results = (validate_round_trip(args.root),)
    elif args.source_round_trip_only:
        results = (validate_source_round_trip(args.root),)
    else:
        results = validation_results(args.root, with_round_trip=args.with_round_trip)
    for result in results:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        if result["status"] != "PASS":
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
