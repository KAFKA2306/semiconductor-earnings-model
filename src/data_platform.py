from __future__ import annotations

import argparse
import hashlib
import json
import os
from functools import cache
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote

from src.ontology_actions import (
    ActionAuthorizationError,
    ActionConflictError,
    ActionValidationError,
    OntologyActionExecutor,
)
from src.ontology_runtime import OntologyRuntime

STANDARD_SCHEMA_VERSION = "data-platform-standard.v1"
REPOSITORY = "KAFKA2306/semiconductor-earnings-model"
MAX_QUERY_LENGTH = 128
PROTOCOL_VERSION = "2026-07-28"
MAX_REQUEST_BODY_SIZE = 64 * 1024


class DataContractError(RuntimeError):
    """Raised when canonical data violates a fail-closed contract."""


class DataPlatformService:
    """Read-only deterministic projection of the canonical earnings ledger."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
        self.root = self.root.resolve()
        self.ledger = self.root / "data" / "earnings_ledger"
        self.ontology = OntologyRuntime(self.root)
        self.ontology_actions = OntologyActionExecutor(self.root, self.ontology)

    def _safe_path(self, relative_path: str) -> Path:
        path = (self.root / relative_path).resolve()
        if self.root != path and self.root not in path.parents:
            raise DataContractError(f"path escapes repository root: {relative_path}")
        return path

    def _read_json(self, relative_path: str) -> dict[str, Any]:
        path = self._safe_path(relative_path)
        if not path.is_file():
            raise DataContractError(f"required artifact missing: {relative_path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise DataContractError(f"expected JSON object: {relative_path}")
        return payload

    def _read_ndjson(self, relative_path: str) -> list[dict[str, Any]]:
        path = self._safe_path(relative_path)
        if not path.is_file():
            raise DataContractError(f"required artifact missing: {relative_path}")
        records: list[dict[str, Any]] = []
        for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise DataContractError(f"expected object at {relative_path}:{line_number}")
            records.append(record)
        return records

    def _sha256(self, relative_path: str) -> str:
        path = self._safe_path(relative_path)
        if not path.is_file():
            raise DataContractError(f"required artifact missing: {relative_path}")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _timestamp(record: dict[str, Any]) -> str | None:
        for field in (
            "generated_at",
            "run_at",
            "generated_from_run_at",
            "verified_at",
            "retrieved_at",
            "published_at",
            "report_date",
        ):
            value = record.get(field)
            if value is not None:
                return str(value)
        return None

    @staticmethod
    def _source_url(record: dict[str, Any]) -> str | None:
        value = record.get("source_url")
        return str(value) if value else None

    def _envelope(
        self,
        *,
        canonical_id: str,
        data_layer: str,
        source_path: str,
        record: dict[str, Any],
        source_type: str,
        source_id: str,
        source_doc_id: str | None = None,
        source_url: str | None = None,
        source_observed_at: str | None = None,
        data_as_of: str | None = None,
        generated_at: str | None = None,
        freshness: str | None = None,
        stale: bool | None = None,
        null_reason: str | None = None,
        derivation_method: str = "deterministic_projection",
        basis: str = "canonical_ledger",
        provenance_extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if data_layer not in {"raw/bronze", "normalized/silver", "public/gold"}:
            raise DataContractError(f"unknown data layer: {data_layer}")
        source_hash = self._sha256(source_path)
        observed = source_observed_at if source_observed_at is not None else self._timestamp(record)
        as_of = data_as_of if data_as_of is not None else observed
        generated = generated_at if generated_at is not None else observed
        provenance = {
            "repository": REPOSITORY,
            "source_path": source_path,
            "source_hash": source_hash,
            "projection": derivation_method,
        }
        if provenance_extra:
            provenance.update(provenance_extra)
        return {
            "canonical_id": canonical_id,
            "schema_version": STANDARD_SCHEMA_VERSION,
            "data_layer": data_layer,
            "data_as_of": as_of,
            "generated_at": generated,
            "source_type": source_type,
            "source_id": source_id,
            "source_doc_id": source_doc_id,
            "source_url": source_url,
            "source_observed_at": observed,
            "source_hash": source_hash,
            "freshness": freshness,
            "stale": stale,
            "null_reason": null_reason,
            "derivation_method": derivation_method,
            "basis": basis,
            "provenance": provenance,
            "record": record,
        }

    def _events(self) -> list[dict[str, Any]]:
        return self._read_ndjson("data/earnings_ledger/events.ndjson")

    def _validate_query(self, query: str) -> str:
        query = query.strip()
        if len(query) > MAX_QUERY_LENGTH:
            raise ValueError(f"query exceeds {MAX_QUERY_LENGTH} characters")
        return query.casefold()

    def _company_records(self) -> list[dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {}
        for event in self._events():
            company_id = str(event.get("company_id") or "").strip()
            if not company_id:
                raise DataContractError("canonical earnings event missing company_id")
            candidate = {
                "company_id": company_id,
                "company_name": event.get("company_name"),
                "ticker": event.get("ticker"),
                "data_as_of": event.get("published_at") or event.get("report_date"),
                "freshness": event.get("freshness"),
                "schema_version": event.get("schema_version"),
            }
            current = by_id.get(company_id)
            if current is None or str(candidate.get("data_as_of") or "") > str(current.get("data_as_of") or ""):
                by_id[company_id] = candidate
        return sorted(by_id.values(), key=lambda row: (str(row.get("company_name") or "").casefold(), row["company_id"]))

    def search_companies(self, query: str = "") -> dict[str, Any]:
        needle = self._validate_query(query)
        records = []
        for row in self._company_records():
            haystack = " ".join(
                str(row.get(key) or "")
                for key in ("company_id", "company_name", "ticker")
            ).casefold()
            if needle and needle not in haystack:
                continue
            company_id = str(row["company_id"])
            records.append(
                self._envelope(
                    canonical_id=f"company:{company_id}",
                    data_layer="normalized/silver",
                    source_path="data/earnings_ledger/events.ndjson",
                    record=row,
                    source_type="canonical_ledger",
                    source_id=company_id,
                    data_as_of=str(row.get("data_as_of") or "") or None,
                    freshness=str(row.get("freshness") or "") or None,
                    stale=(str(row.get("freshness") or "").upper() != "PASS") if row.get("freshness") is not None else None,
                    derivation_method="deduplicate_company_identity",
                    basis="accepted_earnings_events",
                )
            )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "query": query, "count": len(records), "records": records}

    def _event_envelope(self, event: dict[str, Any]) -> dict[str, Any]:
        event_id = str(event.get("event_id") or "").strip()
        company_id = str(event.get("company_id") or "").strip()
        if not event_id or not company_id:
            raise DataContractError("canonical earnings event missing event_id/company_id")
        freshness = str(event.get("freshness") or "") or None
        return self._envelope(
            canonical_id=f"earnings-event:{event_id}",
            data_layer="normalized/silver",
            source_path="data/earnings_ledger/events.ndjson",
            record=event,
            source_type=str(event.get("source_adapter") or "canonical_ledger"),
            source_id=company_id,
            source_doc_id=str(event.get("accession_number") or event_id),
            source_url=self._source_url(event),
            source_observed_at=str(event.get("retrieved_at") or event.get("published_at") or "") or None,
            data_as_of=str(event.get("published_at") or event.get("report_date") or "") or None,
            generated_at=str(event.get("retrieved_at") or event.get("published_at") or "") or None,
            freshness=freshness,
            stale=(freshness.upper() != "PASS") if freshness is not None else None,
            derivation_method="identity_projection",
            basis=str(event.get("document_type") or "accepted_primary_source_event"),
            provenance_extra={"event_id": event_id},
        )

    def get_company_earnings(self, company_id: str) -> dict[str, Any]:
        company_id = self._validate_query(company_id)
        matches = [event for event in self._events() if str(event.get("company_id") or "").casefold() == company_id]
        matches.sort(key=lambda row: (str(row.get("report_date") or ""), str(row.get("published_at") or "")), reverse=True)
        if not matches:
            return {
                "schema_version": STANDARD_SCHEMA_VERSION,
                "company_id": company_id,
                "count": 0,
                "records": [],
                "null_reason": "NOT_FOUND",
            }
        record = self._event_envelope(matches[0])
        return {"schema_version": STANDARD_SCHEMA_VERSION, "company_id": company_id, "count": 1, "records": [record], "null_reason": None}

    def get_earnings_history(self, company_id: str) -> dict[str, Any]:
        company_id = self._validate_query(company_id)
        matches = [event for event in self._events() if str(event.get("company_id") or "").casefold() == company_id]
        matches.sort(key=lambda row: (str(row.get("report_date") or ""), str(row.get("published_at") or "")))
        records = [self._event_envelope(event) for event in matches]
        return {
            "schema_version": STANDARD_SCHEMA_VERSION,
            "company_id": company_id,
            "count": len(records),
            "records": records,
            "null_reason": None if records else "NOT_FOUND",
        }

    def get_evidence(self, event_id: str = "") -> dict[str, Any]:
        event_id = self._validate_query(event_id)
        events = self._events()
        if event_id:
            events = [event for event in events if str(event.get("event_id") or "").casefold() == event_id]
        records = []
        for event in events:
            event_identifier = str(event.get("event_id") or "")
            records.append(
                self._envelope(
                    canonical_id=f"evidence:{event_identifier}",
                    data_layer="normalized/silver",
                    source_path="data/earnings_ledger/events.ndjson",
                    record={
                        "event_id": event_identifier,
                        "company_id": event.get("company_id"),
                        "document_type": event.get("document_type"),
                        "report_date": event.get("report_date"),
                        "source_url": event.get("source_url"),
                        "accession_number": event.get("accession_number"),
                    },
                    source_type=str(event.get("source_adapter") or "canonical_ledger"),
                    source_id=str(event.get("company_id") or ""),
                    source_doc_id=str(event.get("accession_number") or event_identifier),
                    source_url=self._source_url(event),
                    source_observed_at=str(event.get("retrieved_at") or event.get("published_at") or "") or None,
                    data_as_of=str(event.get("published_at") or event.get("report_date") or "") or None,
                    generated_at=str(event.get("retrieved_at") or event.get("published_at") or "") or None,
                    freshness=str(event.get("freshness") or "") or None,
                    stale=(str(event.get("freshness") or "").upper() != "PASS") if event.get("freshness") is not None else None,
                    derivation_method="evidence_projection",
                    basis="accepted_primary_source_event",
                    provenance_extra={"event_id": event_identifier},
                )
            )
        audit = self._read_json("data/earnings_ledger/evidence_latest.json")
        records.append(
            self._envelope(
                canonical_id="evidence-audit:latest",
                data_layer="normalized/silver",
                source_path="data/earnings_ledger/evidence_latest.json",
                record=audit,
                source_type="deterministic_audit",
                source_id="earnings-evidence-audit",
                data_as_of=self._timestamp(audit),
                generated_at=self._timestamp(audit),
                freshness="PASS" if audit.get("status") == "PASS" else "FAIL",
                stale=False if audit.get("status") == "PASS" else None,
                null_reason="NO_VERIFIED_EVIDENCE_IN_WINDOW" if not audit.get("evidence") else None,
                derivation_method="audit_passthrough",
                basis="earnings_evidence_audit",
            )
        )
        return {
            "schema_version": STANDARD_SCHEMA_VERSION,
            "event_id": event_id or None,
            "count": len(records),
            "records": records,
            "null_reason": "NOT_FOUND" if event_id and len(records) == 1 else None,
        }

    def get_lineage(self) -> dict[str, Any]:
        lineage = self._read_json("data/earnings_ledger/lineage_latest.json")
        record = self._envelope(
            canonical_id="lineage:latest",
            data_layer="normalized/silver",
            source_path="data/earnings_ledger/lineage_latest.json",
            record=lineage,
            source_type="deterministic_lineage",
            source_id="earnings-ledger-lineage",
            data_as_of=self._timestamp(lineage),
            generated_at=self._timestamp(lineage),
            freshness="PASS" if lineage.get("status") == "PASS" else "FAIL",
            stale=False if lineage.get("status") == "PASS" else None,
            derivation_method="lineage_passthrough",
            basis="sha256_bound_artifact_manifest",
        )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "records": [record]}

    def get_audit_status(self) -> dict[str, Any]:
        paths = sorted(
            str(path.relative_to(self.root)).replace("\\", "/")
            for path in self.ledger.glob("*audit_latest.json")
        )
        if not paths:
            raise DataContractError("no canonical audit artifacts found")
        records = []
        status = "PASS"
        for relative_path in paths:
            audit = self._read_json(relative_path)
            audit_status = str(audit.get("status") or "UNKNOWN").upper()
            if audit_status not in {"PASS", "SUCCESS"}:
                status = "BLOCKED"
            records.append(
                self._envelope(
                    canonical_id=f"audit:{Path(relative_path).stem}",
                    data_layer="normalized/silver",
                    source_path=relative_path,
                    record=audit,
                    source_type="deterministic_audit",
                    source_id=Path(relative_path).stem,
                    data_as_of=self._timestamp(audit),
                    generated_at=self._timestamp(audit),
                    freshness="PASS" if audit_status in {"PASS", "SUCCESS"} else audit_status,
                    stale=False if audit_status in {"PASS", "SUCCESS"} else None,
                    null_reason=None if audit_status != "UNKNOWN" else "AUDIT_STATUS_UNKNOWN",
                    derivation_method="audit_passthrough",
                    basis="canonical_ledger_audit",
                )
            )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "status": status, "count": len(records), "records": records}

    def get_publication_snapshot(self) -> dict[str, Any]:
        publication = self._read_json("data/earnings_ledger/publication_latest.json")
        audit_status = str(publication.get("audit_status") or "UNKNOWN").upper()
        record = self._envelope(
            canonical_id="publication:latest",
            data_layer="public/gold",
            source_path="data/earnings_ledger/publication_latest.json",
            record=publication,
            source_type="deterministic_publication",
            source_id="earnings-ledger-publication",
            data_as_of=self._timestamp(publication),
            generated_at=self._timestamp(publication),
            freshness="PASS" if audit_status == "PASS" else audit_status,
            stale=False if audit_status == "PASS" else None,
            null_reason="NO_FRESH_PUBLISHABLE_EVENTS" if not publication.get("events") else None,
            derivation_method="publication_projection",
            basis="audit_pass_and_freshness_gate",
        )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "records": [record]}

    def get_data_quality(self) -> dict[str, Any]:
        audit = self.get_audit_status()
        publication = self.get_publication_snapshot()["records"][0]
        lineage = self.get_lineage()["records"][0]
        lineage_record = lineage["record"]
        artifact_checks = []
        revision_changed = False
        missing_artifact = False
        for artifact in lineage_record.get("artifacts", []):
            relative_path = artifact.get("path")
            expected_hash = artifact.get("sha256")
            if not relative_path or not expected_hash:
                continue
            path = self._safe_path(str(relative_path))
            if not path.is_file():
                state = "MISSING"
                actual_hash = None
                revision_changed = True
                missing_artifact = True
            else:
                actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                state = "MATCH" if actual_hash == expected_hash else "REVISION_CHANGED"
                revision_changed = revision_changed or state != "MATCH"
            artifact_checks.append(
                {
                    "path": relative_path,
                    "expected_sha256": expected_hash,
                    "current_sha256": actual_hash,
                    "state": state,
                }
            )
        publication_status = str(publication["record"].get("audit_status") or "UNKNOWN").upper()
        reasons = []
        if audit["status"] != "PASS":
            reasons.append("CANONICAL_AUDIT_NOT_PASS")
        if publication_status != "PASS":
            reasons.append("PUBLICATION_AUDIT_NOT_PASS")
        if revision_changed:
            reasons.append("LINEAGE_REVISION_CHANGED")
        if missing_artifact:
            reasons.append("LINEAGE_ARTIFACT_MISSING")
        blocking_reasons = {"CANONICAL_AUDIT_NOT_PASS", "PUBLICATION_AUDIT_NOT_PASS", "LINEAGE_ARTIFACT_MISSING"}
        status = "BLOCKED" if blocking_reasons.intersection(reasons) else "PASS"
        quality_record = {
            "status": status,
            "reasons": reasons,
            "audit_record_count": audit["count"],
            "publication_audit_status": publication_status,
            "lineage_status": lineage_record.get("status"),
            "lineage_artifacts": artifact_checks,
            "lineage_revision_changed": revision_changed,
            "fail_closed": True,
        }
        record = self._envelope(
            canonical_id="data-quality:latest",
            data_layer="public/gold",
            source_path="data/earnings_ledger/lineage_latest.json",
            record=quality_record,
            source_type="deterministic_quality_gate",
            source_id="data-quality",
            data_as_of=self._timestamp(lineage_record),
            generated_at=self._timestamp(lineage_record),
            freshness=status,
            stale=None,
            null_reason=None,
            derivation_method="deterministic_quality_projection",
            basis="audit_publication_and_sha256_lineage",
            provenance_extra={
                "audit_status": audit["status"],
                "publication_source_hash": publication["source_hash"],
            },
        )
        return {"schema_version": STANDARD_SCHEMA_VERSION, "status": status, "records": [record]}


    def get_ontology_definition(self) -> dict[str, Any]:
        definition = self.ontology.describe()
        record = self._envelope(
            canonical_id="ontology:semiconductor-financial-research",
            data_layer="normalized/silver",
            source_path="data/ontology/semiconductor.ontology.json",
            record=definition,
            source_type="ontology_definition",
            source_id=definition["ontology_id"],
            data_as_of=None,
            generated_at=None,
            freshness="PASS",
            stale=False,
            null_reason=None,
            derivation_method="ontology_contract_projection",
            basis="versioned_ontology_definition",
        )
        return {
            "schema_version": STANDARD_SCHEMA_VERSION,
            "records": [record],
        }

    def get_ontology_snapshot(self) -> dict[str, Any]:
        snapshot = self.ontology.build_snapshot()
        record = self._envelope(
            canonical_id="ontology-snapshot:semiconductor-financial-research",
            data_layer="normalized/silver",
            source_path="data/ontology/semiconductor.ontology.json",
            record=snapshot,
            source_type="ontology_projection",
            source_id=snapshot["ontology_id"],
            data_as_of=None,
            generated_at=None,
            freshness="PASS",
            stale=False,
            null_reason=None,
            derivation_method="deterministic_ontology_projection",
            basis="ontology_definition_plus_canonical_repository_data",
            provenance_extra={
                "definition_hash": snapshot["definition_hash"],
                "input_hashes": snapshot["input_hashes"],
            },
        )
        return {
            "schema_version": STANDARD_SCHEMA_VERSION,
            "records": [record],
        }

    def search_ontology_objects(
        self,
        object_type: str = "",
        query: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        self._validate_query(query)
        return self.ontology.search_objects(
            object_type=object_type,
            query=query,
            limit=limit,
        )

    def get_ontology_object(
        self,
        object_type: str,
        primary_key: str,
    ) -> dict[str, Any]:
        if not object_type.strip() or not primary_key.strip():
            raise ValueError("object_type and primary_key are required")
        return self.ontology.get_object(
            object_type=object_type.strip(),
            primary_key=primary_key.strip(),
        )

    def get_ontology_neighbors(
        self,
        object_type: str,
        primary_key: str,
        link_type: str = "",
    ) -> dict[str, Any]:
        if not object_type.strip() or not primary_key.strip():
            raise ValueError("object_type and primary_key are required")
        return self.ontology.get_neighbors(
            object_type=object_type.strip(),
            primary_key=primary_key.strip(),
            link_type=link_type.strip(),
        )


    def get_ontology_action_status(self) -> dict[str, Any]:
        return self.ontology_actions.status()

    def get_ontology_action_log(self, limit: int = 100) -> dict[str, Any]:
        return self.ontology_actions.log(limit=limit)

    def execute_ontology_action(
        self,
        *,
        action_type: str,
        object_type: str,
        primary_key: str,
        parameters: dict[str, Any],
        idempotency_key: str,
        expected_version: int | None = None,
        dry_run: bool = False,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        return self.ontology_actions.execute(
            action_type=action_type,
            object_type=object_type,
            primary_key=primary_key,
            parameters=parameters,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            dry_run=dry_run,
            authorization_token=authorization_token,
        )

    def rollback_ontology_action(
        self,
        *,
        action_id: str,
        idempotency_key: str,
        expected_version: int | None = None,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        return self.ontology_actions.rollback(
            action_id=action_id,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            authorization_token=authorization_token,
        )


_SERVICE: DataPlatformService | None = None


def service() -> DataPlatformService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = DataPlatformService()
    return _SERVICE


def _json_argument(argument: str) -> dict[str, Any]:
    if not argument:
        return {}
    payload = json.loads(argument)
    if not isinstance(payload, dict):
        raise ValueError("argument must be a JSON object")
    return payload


def execute(operation: str, argument: str = "") -> dict[str, Any]:
    api = service()
    if operation == "search_companies":
        return api.search_companies(argument)
    if operation == "get_company_earnings":
        return api.get_company_earnings(argument)
    if operation == "get_earnings_history":
        return api.get_earnings_history(argument)
    if operation == "get_evidence":
        return api.get_evidence(argument)
    if operation == "get_lineage":
        return api.get_lineage()
    if operation == "get_audit_status":
        return api.get_audit_status()
    if operation == "get_publication_snapshot":
        return api.get_publication_snapshot()
    if operation == "get_data_quality":
        return api.get_data_quality()
    if operation == "get_ontology_definition":
        return api.get_ontology_definition()
    if operation == "get_ontology_snapshot":
        return api.get_ontology_snapshot()
    if operation == "search_ontology_objects":
        payload = _json_argument(argument)
        return api.search_ontology_objects(
            str(payload.get("object_type") or ""),
            str(payload.get("query") or ""),
            int(payload.get("limit") or 50),
        )
    if operation == "get_ontology_object":
        payload = _json_argument(argument)
        return api.get_ontology_object(
            str(payload.get("object_type") or ""),
            str(payload.get("primary_key") or ""),
        )
    if operation == "get_ontology_neighbors":
        payload = _json_argument(argument)
        return api.get_ontology_neighbors(
            str(payload.get("object_type") or ""),
            str(payload.get("primary_key") or ""),
            str(payload.get("link_type") or ""),
        )
    if operation == "get_ontology_action_status":
        return api.get_ontology_action_status()
    if operation == "get_ontology_action_log":
        payload = _json_argument(argument)
        return api.get_ontology_action_log(int(payload.get("limit") or 100))
    if operation == "execute_ontology_action":
        payload = _json_argument(argument)
        return api.execute_ontology_action(
            action_type=str(payload.get("action_type") or ""),
            object_type=str(payload.get("object_type") or ""),
            primary_key=str(payload.get("primary_key") or ""),
            parameters=dict(payload.get("parameters") or {}),
            idempotency_key=str(payload.get("idempotency_key") or ""),
            expected_version=payload.get("expected_version"),
            dry_run=bool(payload.get("dry_run", False)),
        )
    if operation == "rollback_ontology_action":
        payload = _json_argument(argument)
        return api.rollback_ontology_action(
            action_id=str(payload.get("action_id") or ""),
            idempotency_key=str(payload.get("idempotency_key") or ""),
            expected_version=payload.get("expected_version"),
        )
    raise ValueError(f"unknown operation: {operation}")


def dispatch_rest(
    path: str,
    query_string: str = "",
    *,
    method: str = "GET",
    body: dict | None = None,
    authorization_token: str | None = None,
) -> dict:
    """Map REST requests to deterministic read or controlled action operations."""
    params = parse_qs(query_string, keep_blank_values=True)
    method = method.upper()
    if method == "POST":
        payload = body or {}
        if path == "/api/data-platform/v1/ontology/actions/execute":
            return service().execute_ontology_action(
                action_type=str(payload.get("action_type") or ""),
                object_type=str(payload.get("object_type") or ""),
                primary_key=str(payload.get("primary_key") or ""),
                parameters=dict(payload.get("parameters") or {}),
                idempotency_key=str(payload.get("idempotency_key") or ""),
                expected_version=payload.get("expected_version"),
                dry_run=bool(payload.get("dry_run", False)),
                authorization_token=authorization_token,
            )
        if path == "/api/data-platform/v1/ontology/actions/rollback":
            return service().rollback_ontology_action(
                action_id=str(payload.get("action_id") or ""),
                idempotency_key=str(payload.get("idempotency_key") or ""),
                expected_version=payload.get("expected_version"),
                authorization_token=authorization_token,
            )
        raise KeyError(path)
    if path == "/api/data-platform/v1/companies":
        return service().search_companies(params.get("q", [""])[0])
    if path.startswith("/api/data-platform/v1/companies/") and path.endswith("/earnings"):
        company_id = path[len("/api/data-platform/v1/companies/") : -len("/earnings")].strip("/")
        return service().get_company_earnings(company_id)
    if path.startswith("/api/data-platform/v1/companies/") and path.endswith("/history"):
        company_id = path[len("/api/data-platform/v1/companies/") : -len("/history")].strip("/")
        return service().get_earnings_history(company_id)
    if path == "/api/data-platform/v1/evidence":
        return service().get_evidence(params.get("event_id", [""])[0])
    if path == "/api/data-platform/v1/lineage":
        return service().get_lineage()
    if path == "/api/data-platform/v1/audit":
        return service().get_audit_status()
    if path == "/api/data-platform/v1/publication":
        return service().get_publication_snapshot()
    if path == "/api/data-platform/v1/quality":
        return service().get_data_quality()
    if path == "/api/data-platform/v1/ontology":
        return service().get_ontology_definition()
    if path == "/api/data-platform/v1/ontology/snapshot":
        return service().get_ontology_snapshot()
    if path == "/api/data-platform/v1/ontology/actions/status":
        return service().get_ontology_action_status()
    if path == "/api/data-platform/v1/ontology/actions/log":
        return service().get_ontology_action_log(
            int(params.get("limit", ["100"])[0])
        )
    if path == "/api/data-platform/v1/ontology/objects":
        return service().search_ontology_objects(
            params.get("type", [""])[0],
            params.get("q", [""])[0],
            int(params.get("limit", ["50"])[0]),
        )
    prefix = "/api/data-platform/v1/ontology/objects/"
    if path.startswith(prefix):
        remainder = path[len(prefix):].strip("/")
        parts = [unquote(part) for part in remainder.split("/") if part]
        if len(parts) == 3 and parts[2] == "neighbors":
            return service().get_ontology_neighbors(
                parts[0],
                parts[1],
                params.get("link_type", [""])[0],
            )
        if len(parts) == 2:
            return service().get_ontology_object(parts[0], parts[1])
    raise KeyError(path)


def application(environ: dict, start_response: Callable) -> list[bytes]:
    """WSGI adapter for deterministic reads and controlled ontology actions."""
    method = str(environ.get("REQUEST_METHOD") or "GET").upper()
    if method not in {"GET", "POST"}:
        payload = {"error": "METHOD_NOT_ALLOWED", "allowed": ["GET", "POST"]}
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        start_response(
            f"{HTTPStatus.METHOD_NOT_ALLOWED.value} {HTTPStatus.METHOD_NOT_ALLOWED.phrase}",
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(body))),
                ("Allow", "GET, POST"),
            ],
        )
        return [body]

    request_body: dict | None = None
    authorization_token: str | None = None
    if method == "POST":
        try:
            content_length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            content_length = 0
        if content_length < 0 or content_length > MAX_REQUEST_BODY_SIZE:
            payload = {"error": "REQUEST_TOO_LARGE"}
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            start_response(
                f"{HTTPStatus.REQUEST_ENTITY_TOO_LARGE.value} {HTTPStatus.REQUEST_ENTITY_TOO_LARGE.phrase}",
                [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))),
                ],
            )
            return [body]
        raw = environ["wsgi.input"].read(content_length) if content_length else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("body must be an object")
            request_body = parsed
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            payload = {"error": "INVALID_JSON"}
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            start_response(
                f"{HTTPStatus.BAD_REQUEST.value} {HTTPStatus.BAD_REQUEST.phrase}",
                [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))),
                ],
            )
            return [body]

        authorization = str(environ.get("HTTP_AUTHORIZATION") or "")
        if authorization.startswith("Bearer "):
            authorization_token = authorization[len("Bearer "):]
        else:
            authorization_token = ""

    try:
        payload = dispatch_rest(
            str(environ.get("PATH_INFO") or ""),
            str(environ.get("QUERY_STRING") or ""),
            method=method,
            body=request_body,
            authorization_token=authorization_token,
        )
        status = HTTPStatus.OK
    except ActionAuthorizationError as exc:
        payload = {"error": "FORBIDDEN", "detail": str(exc)}
        status = HTTPStatus.FORBIDDEN
    except ActionConflictError as exc:
        payload = {"error": "CONFLICT", "detail": str(exc)}
        status = HTTPStatus.CONFLICT
    except ActionValidationError as exc:
        payload = {"error": "INVALID_ACTION", "detail": str(exc)}
        status = HTTPStatus.BAD_REQUEST
    except ValueError as exc:
        payload = {"error": "BAD_REQUEST", "detail": str(exc)}
        status = HTTPStatus.BAD_REQUEST
    except KeyError:
        payload = {"error": "NOT_FOUND"}
        status = HTTPStatus.NOT_FOUND

    body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    start_response(
        f"{status.value} {status.phrase}",
        [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]


def serve_rest() -> None:
    from wsgiref.simple_server import make_server

    with make_server("127.0.0.1", 8080, application) as server:
        server.serve_forever()


@cache
def build_mcp_server():
    from mcp.server import MCPServer

    mcp = MCPServer(
        "semiconductor-earnings-data-platform",
        version="1.0.0",
        description="Deterministic ontology data platform with controlled overlay-only actions.",
    )

    @mcp.tool()
    def search_companies(query: str = "") -> dict[str, Any]:
        """Search canonical company identities by company id, name, or ticker."""
        return service().search_companies(query)


    @mcp.tool()
    def get_company_earnings(company_id: str) -> dict[str, Any]:
        """Return the latest canonical earnings event for one company."""
        return service().get_company_earnings(company_id)


    @mcp.tool()
    def get_earnings_history(company_id: str) -> dict[str, Any]:
        """Return the canonical earnings event history for one company."""
        return service().get_earnings_history(company_id)


    @mcp.tool()
    def get_evidence(event_id: str = "") -> dict[str, Any]:
        """Return event evidence and the latest evidence audit."""
        return service().get_evidence(event_id)


    @mcp.tool()
    def get_lineage() -> dict[str, Any]:
        """Return the SHA-256-bound canonical lineage manifest."""
        return service().get_lineage()


    @mcp.tool()
    def get_audit_status() -> dict[str, Any]:
        """Return all canonical ledger audit artifacts and aggregate status."""
        return service().get_audit_status()


    @mcp.tool()
    def get_publication_snapshot() -> dict[str, Any]:
        """Return the latest fail-closed publication snapshot."""
        return service().get_publication_snapshot()


    @mcp.tool()
    def get_data_quality() -> dict[str, Any]:
        """Return deterministic audit, publication, and lineage quality status."""
        return service().get_data_quality()


    @mcp.tool()
    def get_ontology_definition() -> dict[str, Any]:
        """Return the versioned ontology type, link, action, and interface contract."""
        return service().get_ontology_definition()


    @mcp.tool()
    def get_ontology_snapshot() -> dict[str, Any]:
        """Return deterministic ontology objects and links projected from canonical data."""
        return service().get_ontology_snapshot()


    @mcp.tool()
    def search_ontology_objects(
        object_type: str = "",
        query: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        """Search ontology objects by type and text across object properties."""
        return service().search_ontology_objects(object_type, query, limit)


    @mcp.tool()
    def get_ontology_object(
        object_type: str,
        primary_key: str,
    ) -> dict[str, Any]:
        """Get one ontology object by type and primary key."""
        return service().get_ontology_object(object_type, primary_key)


    @mcp.tool()
    def get_ontology_neighbors(
        object_type: str,
        primary_key: str,
        link_type: str = "",
    ) -> dict[str, Any]:
        """Traverse incoming and outgoing ontology links for one object."""
        return service().get_ontology_neighbors(object_type, primary_key, link_type)


    @mcp.tool()
    def get_ontology_action_status() -> dict[str, Any]:
        """Return controlled ontology action execution status."""
        return service().get_ontology_action_status()


    @mcp.tool()
    def get_ontology_action_log(limit: int = 100) -> dict[str, Any]:
        """Return the hash-chained ontology action log."""
        return service().get_ontology_action_log(limit)


    @mcp.tool()
    def execute_ontology_action(
        action_type: str,
        object_type: str,
        primary_key: str,
        parameters: dict[str, Any],
        idempotency_key: str,
        expected_version: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Execute an authorized overlay-only ontology action."""
        return service().execute_ontology_action(
            action_type=action_type,
            object_type=object_type,
            primary_key=primary_key,
            parameters=parameters,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            dry_run=dry_run,
        )


    @mcp.tool()
    def rollback_ontology_action(
        action_id: str,
        idempotency_key: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Rollback one ontology action when optimistic concurrency permits."""
        return service().rollback_ontology_action(
            action_id=action_id,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
        )

    return mcp


def _csv_env(name: str, default: tuple[str, ...]) -> list[str]:
    raw = os.getenv(name)
    if raw is None:
        return list(default)
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if not values:
        raise RuntimeError(f"{name} must not be empty when set")
    return values


def transport_security():
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_csv_env(
            "MCP_ALLOWED_HOSTS",
            ("127.0.0.1:*", "localhost:*"),
        ),
        allowed_origins=_csv_env(
            "MCP_ALLOWED_ORIGINS",
            ("http://127.0.0.1:*", "http://localhost:*"),
        ),
    )


def build_http_app():
    """Build the official stateless Streamable HTTP application at /mcp."""
    return build_mcp_server().streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=MAX_REQUEST_BODY_SIZE,
        transport_security=transport_security(),
        host="127.0.0.1",
    )


def serve_mcp() -> None:
    build_mcp_server().run(
        transport="streamable-http",
        host="127.0.0.1",
        port=8000,
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=MAX_REQUEST_BODY_SIZE,
        transport_security=transport_security(),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Canonical Data Platform Standard v1 CLI with controlled ontology actions")
    parser.add_argument(
        "operation",
        choices=[
            "serve-rest",
            "serve-mcp",
            "search_companies",
            "get_company_earnings",
            "get_earnings_history",
            "get_evidence",
            "get_lineage",
            "get_audit_status",
            "get_publication_snapshot",
            "get_data_quality",
            "get_ontology_definition",
            "get_ontology_snapshot",
            "search_ontology_objects",
            "get_ontology_object",
            "get_ontology_neighbors",
            "get_ontology_action_status",
            "get_ontology_action_log",
            "execute_ontology_action",
            "rollback_ontology_action",
        ],
    )
    parser.add_argument("argument", nargs="?", default="")
    args = parser.parse_args()
    if args.operation in {"serve-rest", "serve-mcp"}:
        if args.argument:
            parser.error("server operations do not accept an argument")
        (serve_rest if args.operation == "serve-rest" else serve_mcp)()
        return
    print(json.dumps(execute(args.operation, args.argument), ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
