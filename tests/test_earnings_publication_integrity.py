from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import build_earnings_ledger_publication as publication

from src.build_earnings_ledger_publication import (
    COHERENCE_ARTIFACTS as REQUIRED,
    MAX_RUN_SKEW_SECONDS,
    RUN_BOUND,
    audit_run_coherence as audit,
)

def write(path: Path, value: object) -> None:
    if isinstance(value, (dict, list)):
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")
    else:
        path.write_text(str(value), encoding="utf-8")


def make_ledger(tmp_path: Path, run_at: str = "2026-08-09T10:53:11Z") -> Path:
    ledger = tmp_path / "data" / "earnings_ledger"
    ledger.mkdir(parents=True)
    write(ledger / "events.ndjson", '{"event_id":"a"}\n')
    write(ledger / "rejected.ndjson", '{"event_id":"b"}\n')
    write(ledger / "source_registry.json", {"schema_version": "source-registry.v1", "sources": []})
    write(ledger / "state.json", {"last_run_at": run_at, "audit_status": "PASS"})
    write(ledger / "audit_latest.json", {"run_at": run_at, "status": "PASS", "issues": []})
    write(
        ledger / "publication_latest.json",
        {"generated_from_run_at": run_at, "audit_status": "PASS"},
    )
    write(ledger / "source_state.json", {"generated_from_run_at": run_at})
    for name in publication.DERIVED_AUDIT_ARTIFACTS:
        write(ledger / name, {"status": "PASS", "issues": []})
    return ledger


RUN_AT = "2026-08-09T00:00:00Z"


def write_artifact(root: Path, name: str, *, status: str = "PASS", issues=None, schema=True) -> None:
    payload = {"status": status, "issues": [] if issues is None else issues}
    if schema:
        payload["schema_version"] = f"test-{name}.v1"
    if name in RUN_BOUND:
        payload["run_at"] = RUN_AT
    if name == "audit_latest.json":
        payload["accepted_events_total"] = 1
        payload["run_at"] = RUN_AT
    if name == "publication_latest.json":
        payload["events_total"] = 1
        payload["generated_from_run_at"] = RUN_AT
    (root / name).write_text(json.dumps(payload), encoding="utf-8")


def valid_ledger(tmp_path: Path) -> Path:
    for name in REQUIRED:
        write_artifact(tmp_path, name)
    return tmp_path


def write_manifest(root: Path, *, payload: bytes = b"canonical\n") -> tuple[Path, Path]:
    artifact = root / "data" / "earnings_ledger" / "events.ndjson"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(payload)
    manifest = artifact.parent / "lineage_latest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": "earnings-ledger-lineage.v2",
                "generated_from_run_at": "2026-08-12T00:00:00Z",
                "status": "PASS",
                "artifacts": [
                    {
                        "path": "data/earnings_ledger/events.ndjson",
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "size_bytes": len(payload),
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest, artifact


class TestLineage:
    def test_manifest_binds_all_core_artifacts_with_sha256(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        manifest = publication.build_manifest(ledger)
        assert manifest["status"] == "PASS"
        assert manifest["generated_from_run_at"] == "2026-08-09T10:53:11Z"
        assert len(manifest["artifacts"]) == len(publication.LINEAGE_ARTIFACTS)
        assert all(len(item["sha256"]) == 64 for item in manifest["artifacts"])
        assert all(item["size_bytes"] > 0 for item in manifest["artifacts"])


    def test_verifier_rejects_content_drift(self, tmp_path: Path) -> None:
        manifest, artifact = write_manifest(tmp_path)
        artifact.write_bytes(b"mutated\n")
        try:
            publication.verify_manifest(tmp_path, manifest)
        except RuntimeError as exc:
            assert "SHA-256 mismatch" in str(exc)
        else:
            raise AssertionError("content drift must fail closed")


    def test_verifier_rejects_path_escape(self, tmp_path: Path) -> None:
        manifest, _ = write_manifest(tmp_path)
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        payload["artifacts"][0]["path"] = "../outside.bin"
        manifest.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        try:
            publication.verify_manifest(tmp_path, manifest)
        except RuntimeError as exc:
            assert "escapes repository root" in str(exc)
        else:
            raise AssertionError("path escape must fail closed")


class TestCoherence:
    def test_fails_when_artifact_metadata_is_invalid(self, tmp_path):
        valid_ledger(tmp_path)
        name = "published_at_audit_latest.json"
        write(tmp_path / name, {"status": "FAIL", "issues": None, "schema_version": "", "run_at": RUN_AT})
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert result["issues"] == [
            f"NON_PASS_STATUS:{name}:FAIL",
            f"INVALID_ISSUES_FIELD:{name}",
            f"MISSING_SCHEMA_VERSION:{name}",
        ]


    def test_fails_when_publication_is_from_a_different_ledger_run(self, tmp_path):
        valid_ledger(tmp_path)
        payload = json.loads((tmp_path / "publication_latest.json").read_text())
        payload["generated_from_run_at"] = "2026-08-08T22:00:00Z"
        (tmp_path / "publication_latest.json").write_text(json.dumps(payload))
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert any(issue.startswith("STALE_PUBLICATION_RUN:") for issue in result["issues"])


class TestPublicPayload:
    def test_publication_freshness_boundary_is_exactly_24_hours(self):
        run_at = datetime(2026, 8, 9, 2, 0, tzinfo=timezone.utc)
        on_boundary = {"event_id": "x", "freshness": "PASS", "published_at": (run_at - timedelta(hours=24)).isoformat()}
        expired = {
            "event_id": "y",
            "freshness": "PASS",
            "published_at": (run_at - timedelta(hours=24, microseconds=1)).isoformat(),
        }
        published, count = publication.project_public_events([on_boundary, expired], run_at)
        assert [row["event_id"] for row in published] == ["x"]
        assert count == 1


    def test_current_ledger_build_is_fail_closed_and_primary_only(self):
        payload = publication.build_publication()
        assert payload["audit_status"] == "PASS"
        assert payload["contract"] == {
            "primary_sources_only": True,
            "freshness_gate_hours": 24,
            "publication_rechecks_freshness": True,
            "fail_closed": True,
            "unverified_values_published": False,
        }
        assert payload["accepted_events_total"] == len(payload["events"])
        assert payload["ledger_accepted_events_total"] == (
            payload["accepted_events_total"] + payload["expired_events_total"]
        )
        assert all(event["freshness"] == "PASS" for event in payload["events"])
        assert all(event["source_url"].startswith("https://") for event in payload["events"])


def sec_event(event_id: str, accession: str, url: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "source_adapter": "sec_edgar",
        "accession_number": accession,
        "source_url": url,
    }


class TestCrossLedgerIdentity:
    def test_distinct_ledgers_pass(self):
        accepted = [sec_event("accepted-a", "0000707549-26-000037", "https://www.sec.gov/a")]
        rejected = [sec_event("rejected-b", "0001193125-26-340226", "https://www.sec.gov/b")]
        result = publication.audit_cross_ledger_identity(accepted, rejected)
        assert result["status"] == "PASS"
        assert result["collision_count"] == 0


    def test_same_sec_accession_across_ledgers_fails_even_if_hyphenation_differs(self):
        accepted = [sec_event("accepted-a", "0000707549-26-000037", "https://www.sec.gov/a")]
        rejected = [sec_event("rejected-b", "000070754926000037", "https://www.sec.gov/b")]
        result = publication.audit_cross_ledger_identity(accepted, rejected)
        assert result["status"] == "FAIL"
        assert any(issue["identity"] == "sec_accession:000070754926000037" for issue in result["issues"] if issue["code"] == "ACCEPTED_REJECTED_IDENTITY_COLLISION")


def source_registry() -> dict:
    return {
        "sources": [
            {"id": "amd", "adapter": "sec_edgar", "enabled": True},
            {"id": "tdnet-japan-priority", "adapter": "tdnet_public", "enabled": True},
            {"id": "sk-hynix", "adapter": "opendart", "enabled": False},
        ]
    }


def source_audit() -> dict:
    return {
        "status": "PASS",
        "issues": [],
        "run_at": "2026-08-09T07:00:00Z",
        "source_status": [
            {"source_id": "amd", "status": "success"},
            {"source_id": "tdnet-japan-priority", "status": "success"},
            {"source_id": "sk-hynix", "status": "disabled"},
        ],
    }


def state() -> dict:
    return {"audit_status": "PASS", "last_run_at": "2026-08-09T07:00:00Z"}


def source_event(event_id: str, company_id: str, adapter: str, published_at: str) -> dict:
    return {
        "event_id": event_id,
        "company_id": company_id,
        "source_adapter": adapter,
        "published_at": published_at,
    }


class TestSourceState:
    def test_failed_source_status_fails_closed(self):
        bad_audit = source_audit()
        bad_audit["source_status"][0]["status"] = "error"
        try:
            publication.build_source_state(source_registry(), bad_audit, state(), [], [])
        except RuntimeError as exc:
            assert "failed source collection" in str(exc)
        else:
            raise AssertionError("failed collection must not produce source cursor state")


    def test_source_status_must_cover_registry_exactly(self):
        bad_audit = source_audit()
        bad_audit["source_status"] = bad_audit["source_status"][:-1]
        try:
            publication.build_source_state(source_registry(), bad_audit, state(), [], [])
        except RuntimeError as exc:
            assert "cover registry sources exactly" in str(exc)
        else:
            raise AssertionError("partial source status coverage must fail closed")

    def test_cursor_time_window_is_inclusive_and_uses_utc(self):
        boundary = source_event("boundary", "amd", "sec_edgar", "2026-08-09T16:05:00+09:00")
        result = publication.build_source_state(source_registry(), source_audit(), state(), [boundary], [])
        amd = next(row for row in result["sources"] if row["source_id"] == "amd")
        assert amd["last_seen_published_at"] == "2026-08-09T07:05:00Z"

        future = {**boundary, "event_id": "future", "published_at": "2026-08-09T07:05:00.000001Z"}
        try:
            publication.build_source_state(source_registry(), source_audit(), state(), [boundary], [future])
        except RuntimeError as exc:
            assert "future published_at in ledger row: future" in str(exc)
        else:
            raise AssertionError("a future rejected row must not overwrite any source cursor")
