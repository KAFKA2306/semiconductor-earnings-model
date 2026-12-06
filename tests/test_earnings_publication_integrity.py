from __future__ import annotations

import hashlib
import json
from pathlib import Path

from src import build_earnings_ledger_publication as lineage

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
    for name in lineage.DERIVED_AUDIT_ARTIFACTS:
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
        manifest = lineage.build_manifest(ledger)
        assert manifest["status"] == "PASS"
        assert manifest["generated_from_run_at"] == "2026-08-09T10:53:11Z"
        assert len(manifest["artifacts"]) == len(lineage.LINEAGE_ARTIFACTS)
        assert all(len(item["sha256"]) == 64 for item in manifest["artifacts"])
        assert all(item["size_bytes"] > 0 for item in manifest["artifacts"])


    def test_missing_core_artifact_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        (ledger / "rejected.ndjson").unlink()
        try:
            lineage.build_manifest(ledger)
        except RuntimeError as exc:
            assert "missing required lineage artifacts" in str(exc)
        else:
            raise AssertionError("missing artifact must fail closed")


    def test_stale_publication_run_binding_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(
            ledger / "publication_latest.json",
            {"generated_from_run_at": "2026-08-09T09:00:00Z", "audit_status": "PASS"},
        )
        try:
            lineage.build_manifest(ledger)
        except RuntimeError as exc:
            assert "run binding mismatch" in str(exc)
        else:
            raise AssertionError("stale publication must fail closed")


    def test_stale_source_state_run_binding_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(ledger / "source_state.json", {"generated_from_run_at": "2026-08-09T09:00:00Z"})
        try:
            lineage.build_manifest(ledger)
        except RuntimeError as exc:
            assert "run binding mismatch" in str(exc)
        else:
            raise AssertionError("stale source state must fail closed")


    def test_dirty_ledger_audit_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(
            ledger / "audit_latest.json",
            {"run_at": "2026-08-09T10:53:11Z", "status": "PASS", "issues": [{"code": "X"}]},
        )
        try:
            lineage.build_manifest(ledger)
        except RuntimeError as exc:
            assert "clean PASS" in str(exc)
        else:
            raise AssertionError("audit issues must fail closed")


    def test_non_pass_publication_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(
            ledger / "publication_latest.json",
            {"generated_from_run_at": "2026-08-09T10:53:11Z", "audit_status": "FAIL"},
        )
        try:
            lineage.build_manifest(ledger)
        except RuntimeError as exc:
            assert "publication audit_status is not PASS" in str(exc)
        else:
            raise AssertionError("failed publication must fail closed")

    def test_manifest_hashes_derived_audits(self, tmp_path: Path):
        result = lineage.build_manifest(make_ledger(tmp_path))
        paths = {item["path"] for item in result["artifacts"]}
        assert result["schema_version"] == "earnings-ledger-lineage.v2"
        assert len(result["artifacts"]) == len(lineage.LINEAGE_ARTIFACTS)
        assert "data/earnings_ledger/period_normalization_latest.json" in paths
        assert result["contract"]["derived_audit_clean_pass_required"] is True


    def test_missing_derived_audit_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        (ledger / "period_normalization_latest.json").unlink()
        try:
            lineage.build_manifest(ledger)
        except RuntimeError as exc:
            assert "period_normalization_latest.json" in str(exc)
        else:
            raise AssertionError("missing derived audit must fail closed")


    def test_failed_derived_audit_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(ledger / "semantic_duplicate_audit_latest.json", {"status": "FAIL", "issues": []})
        try:
            lineage.build_manifest(ledger)
        except RuntimeError as exc:
            assert "derived audit is not PASS" in str(exc)
        else:
            raise AssertionError("failed derived audit must fail closed")


    def test_derived_audit_issues_fail_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(ledger / "consensus_separation_audit_latest.json", {"status": "PASS", "issues": [{"code": "X"}]})
        try:
            lineage.build_manifest(ledger)
        except RuntimeError as exc:
            assert "derived audit has issues" in str(exc)
        else:
            raise AssertionError("dirty derived audit must fail closed")

    def test_verifier_accepts_exact_hash_and_size(self, tmp_path: Path) -> None:
        manifest, _ = write_manifest(tmp_path)
        result = lineage.verify_manifest(tmp_path, manifest)
        assert result["status"] == "PASS"
        assert result["verified_artifact_count"] == 1


    def test_verifier_rejects_content_drift(self, tmp_path: Path) -> None:
        manifest, artifact = write_manifest(tmp_path)
        artifact.write_bytes(b"mutated\n")
        try:
            lineage.verify_manifest(tmp_path, manifest)
        except RuntimeError as exc:
            assert "SHA-256 mismatch" in str(exc)
        else:
            raise AssertionError("content drift must fail closed")


    def test_verifier_rejects_duplicate_paths(self, tmp_path: Path) -> None:
        manifest, _ = write_manifest(tmp_path)
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        payload["artifacts"].append(dict(payload["artifacts"][0]))
        manifest.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        try:
            lineage.verify_manifest(tmp_path, manifest)
        except RuntimeError as exc:
            assert "duplicate lineage artifact path" in str(exc)
        else:
            raise AssertionError("duplicate paths must fail closed")


    def test_verifier_rejects_path_escape(self, tmp_path: Path) -> None:
        manifest, _ = write_manifest(tmp_path)
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        payload["artifacts"][0]["path"] = "../outside.bin"
        manifest.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        try:
            lineage.verify_manifest(tmp_path, manifest)
        except RuntimeError as exc:
            assert "escapes repository root" in str(exc)
        else:
            raise AssertionError("path escape must fail closed")


class TestCoherence:
    def test_passes_when_all_required_artifacts_are_clean(self, tmp_path):
        result = audit(valid_ledger(tmp_path))
        assert result["status"] == "PASS"
        assert result["issues"] == []
        assert result["checked_artifacts_total"] == len(REQUIRED)
        assert result["run_bound_artifacts"] == list(RUN_BOUND)
        assert result["max_run_skew_seconds"] == MAX_RUN_SKEW_SECONDS


    def test_fails_when_required_artifact_is_missing(self, tmp_path):
        valid_ledger(tmp_path)
        (tmp_path / "evidence_latest.json").unlink()
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert "MISSING_ARTIFACT:evidence_latest.json" in result["issues"]


    def test_fails_when_an_artifact_is_non_pass(self, tmp_path):
        valid_ledger(tmp_path)
        write_artifact(tmp_path, "published_at_audit_latest.json", status="FAIL")
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert "NON_PASS_STATUS:published_at_audit_latest.json:FAIL" in result["issues"]


    def test_fails_when_an_artifact_has_issues(self, tmp_path):
        valid_ledger(tmp_path)
        write_artifact(tmp_path, "rejection_reason_audit_latest.json", issues=["x"])
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert "ARTIFACT_HAS_ISSUES:rejection_reason_audit_latest.json:1" in result["issues"]


    def test_fails_when_schema_version_is_missing(self, tmp_path):
        valid_ledger(tmp_path)
        write_artifact(tmp_path, "accounting_basis_audit_latest.json", schema=False)
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert "MISSING_SCHEMA_VERSION:accounting_basis_audit_latest.json" in result["issues"]


    def test_fails_when_publication_ledger_count_disagrees(self, tmp_path):
        valid_ledger(tmp_path)
        payload = json.loads((tmp_path / "publication_latest.json").read_text())
        payload["events_total"] = 2
        (tmp_path / "publication_latest.json").write_text(json.dumps(payload))
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert "PUBLICATION_LEDGER_COUNT_MISMATCH:1:2" in result["issues"]


    def test_allows_expired_events_when_counts_reconcile(self, tmp_path):
        valid_ledger(tmp_path)
        payload = json.loads((tmp_path / "publication_latest.json").read_text())
        payload.pop("events_total")
        payload["ledger_accepted_events_total"] = 1
        payload["accepted_events_total"] = 0
        payload["expired_events_total"] = 1
        (tmp_path / "publication_latest.json").write_text(json.dumps(payload))
        result = audit(tmp_path)
        assert result["status"] == "PASS"
        assert result["issues"] == []


    def test_fails_when_freshness_counts_do_not_reconcile(self, tmp_path):
        valid_ledger(tmp_path)
        payload = json.loads((tmp_path / "publication_latest.json").read_text())
        payload.pop("events_total")
        payload["ledger_accepted_events_total"] = 1
        payload["accepted_events_total"] = 0
        payload["expired_events_total"] = 0
        (tmp_path / "publication_latest.json").write_text(json.dumps(payload))
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert "PUBLICATION_FRESHNESS_COUNT_MISMATCH:1:0:0" in result["issues"]


    def test_fails_when_publication_is_from_a_different_ledger_run(self, tmp_path):
        valid_ledger(tmp_path)
        payload = json.loads((tmp_path / "publication_latest.json").read_text())
        payload["generated_from_run_at"] = "2026-08-08T22:00:00Z"
        (tmp_path / "publication_latest.json").write_text(json.dumps(payload))
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert any(issue.startswith("STALE_PUBLICATION_RUN:") for issue in result["issues"])


    def test_fails_when_run_binding_metadata_is_missing(self, tmp_path):
        valid_ledger(tmp_path)
        ledger = json.loads((tmp_path / "audit_latest.json").read_text())
        ledger.pop("run_at")
        (tmp_path / "audit_latest.json").write_text(json.dumps(ledger))
        publication = json.loads((tmp_path / "publication_latest.json").read_text())
        publication.pop("generated_from_run_at")
        (tmp_path / "publication_latest.json").write_text(json.dumps(publication))
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert any(issue.startswith("INVALID_LEDGER_RUN_AT:") for issue in result["issues"])
        assert "MISSING_LEDGER_RUN_AT" in result["issues"]
        assert "MISSING_PUBLICATION_SOURCE_RUN_AT" in result["issues"]


    def test_fails_when_derived_audit_is_from_an_old_run(self, tmp_path):
        valid_ledger(tmp_path)
        payload = json.loads((tmp_path / "period_normalization_latest.json").read_text())
        payload["run_at"] = "2026-08-08T22:00:00Z"
        (tmp_path / "period_normalization_latest.json").write_text(json.dumps(payload))
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert any(
            issue.startswith("STALE_DERIVED_AUDIT_RUN:period_normalization_latest.json:")
            for issue in result["issues"]
        )


    def test_allows_small_generation_skew_within_same_run(self, tmp_path):
        valid_ledger(tmp_path)
        payload = json.loads((tmp_path / "published_at_audit_latest.json").read_text())
        payload["run_at"] = "2026-08-09T00:04:59Z"
        (tmp_path / "published_at_audit_latest.json").write_text(json.dumps(payload))
        result = audit(tmp_path)
        assert result["status"] == "PASS"
        assert result["issues"] == []


    def test_fails_when_derived_audit_run_at_is_timezone_naive(self, tmp_path):
        valid_ledger(tmp_path)
        payload = json.loads((tmp_path / "semantic_duplicate_audit_latest.json").read_text())
        payload["run_at"] = "2026-08-09T00:00:00"
        (tmp_path / "semantic_duplicate_audit_latest.json").write_text(json.dumps(payload))
        result = audit(tmp_path)
        assert result["status"] == "FAIL"
        assert any(
            issue.startswith("INVALID_ARTIFACT_RUN_AT:semantic_duplicate_audit_latest.json:")
            for issue in result["issues"]
        )
