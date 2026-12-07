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


    def test_missing_core_artifact_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        (ledger / "rejected.ndjson").unlink()
        try:
            publication.build_manifest(ledger)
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
            publication.build_manifest(ledger)
        except RuntimeError as exc:
            assert "run binding mismatch" in str(exc)
        else:
            raise AssertionError("stale publication must fail closed")


    def test_stale_source_state_run_binding_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(ledger / "source_state.json", {"generated_from_run_at": "2026-08-09T09:00:00Z"})
        try:
            publication.build_manifest(ledger)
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
            publication.build_manifest(ledger)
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
            publication.build_manifest(ledger)
        except RuntimeError as exc:
            assert "publication audit_status is not PASS" in str(exc)
        else:
            raise AssertionError("failed publication must fail closed")

    def test_manifest_hashes_derived_audits(self, tmp_path: Path):
        result = publication.build_manifest(make_ledger(tmp_path))
        paths = {item["path"] for item in result["artifacts"]}
        assert result["schema_version"] == "earnings-ledger-lineage.v2"
        assert len(result["artifacts"]) == len(publication.LINEAGE_ARTIFACTS)
        assert "data/earnings_ledger/period_normalization_latest.json" in paths
        assert result["contract"]["derived_audit_clean_pass_required"] is True


    def test_missing_derived_audit_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        (ledger / "period_normalization_latest.json").unlink()
        try:
            publication.build_manifest(ledger)
        except RuntimeError as exc:
            assert "period_normalization_latest.json" in str(exc)
        else:
            raise AssertionError("missing derived audit must fail closed")


    def test_failed_derived_audit_fails_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(ledger / "semantic_duplicate_audit_latest.json", {"status": "FAIL", "issues": []})
        try:
            publication.build_manifest(ledger)
        except RuntimeError as exc:
            assert "derived audit is not PASS" in str(exc)
        else:
            raise AssertionError("failed derived audit must fail closed")


    def test_derived_audit_issues_fail_closed(self, tmp_path: Path):
        ledger = make_ledger(tmp_path)
        write(ledger / "consensus_separation_audit_latest.json", {"status": "PASS", "issues": [{"code": "X"}]})
        try:
            publication.build_manifest(ledger)
        except RuntimeError as exc:
            assert "derived audit has issues" in str(exc)
        else:
            raise AssertionError("dirty derived audit must fail closed")

    def test_verifier_accepts_exact_hash_and_size(self, tmp_path: Path) -> None:
        manifest, _ = write_manifest(tmp_path)
        result = publication.verify_manifest(tmp_path, manifest)
        assert result["status"] == "PASS"
        assert result["verified_artifact_count"] == 1


    def test_verifier_rejects_content_drift(self, tmp_path: Path) -> None:
        manifest, artifact = write_manifest(tmp_path)
        artifact.write_bytes(b"mutated\n")
        try:
            publication.verify_manifest(tmp_path, manifest)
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
            publication.verify_manifest(tmp_path, manifest)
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
            publication.verify_manifest(tmp_path, manifest)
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


class TestPublicPayload:
    def test_require_pass_rejects_failed_audit(self):
        try:
            publication.require_pass("x", {"status": "FAIL", "issues": []})
        except SystemExit as exc:
            assert "not PASS" in str(exc)
        else:
            raise AssertionError("failed audit must stop publication")

    def test_require_pass_rejects_issues_even_without_status(self):
        try:
            publication.require_pass("x", {"issues": [{"code": "BAD"}]})
        except SystemExit as exc:
            assert "contains issues" in str(exc)
        else:
            raise AssertionError("audit issues must stop publication")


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


    def test_publication_rejects_future_event(self):
        run_at = datetime(2026, 8, 9, 2, 0, tzinfo=timezone.utc)
        event = {"event_id": "future", "freshness": "PASS", "published_at": (run_at + timedelta(seconds=1)).isoformat()}
        try:
            publication.project_public_events([event], run_at)
        except SystemExit as exc:
            assert "future event" in str(exc)
        else:
            raise AssertionError("future events must fail closed")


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


    def test_publication_contains_no_financial_value_fields(self):
        payload = publication.build_publication()
        forbidden = {"revenue", "eps", "operating_income", "guidance", "consensus"}
        for event in payload["events"]:
            assert forbidden.isdisjoint(event)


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


    def test_same_event_id_across_ledgers_fails(self):
        accepted = [sec_event("same", "0000707549-26-000037", "https://www.sec.gov/a")]
        rejected = [sec_event("same", "0001193125-26-340226", "https://www.sec.gov/b")]
        result = publication.audit_cross_ledger_identity(accepted, rejected)
        assert result["status"] == "FAIL"
        assert any(issue["identity"] == "event_id:same" for issue in result["issues"] if issue["code"] == "ACCEPTED_REJECTED_IDENTITY_COLLISION")


    def test_same_sec_accession_across_ledgers_fails_even_if_hyphenation_differs(self):
        accepted = [sec_event("accepted-a", "0000707549-26-000037", "https://www.sec.gov/a")]
        rejected = [sec_event("rejected-b", "000070754926000037", "https://www.sec.gov/b")]
        result = publication.audit_cross_ledger_identity(accepted, rejected)
        assert result["status"] == "FAIL"
        assert any(issue["identity"] == "sec_accession:000070754926000037" for issue in result["issues"] if issue["code"] == "ACCEPTED_REJECTED_IDENTITY_COLLISION")


    def test_same_primary_url_ignores_fragment_and_host_case(self):
        accepted = [{"event_id": "accepted-a", "source_adapter": "tdnet_public", "source_url": "https://WWW.RELEASE.TDNET.INFO/inbs/a.pdf#page=1"}]
        rejected = [{"event_id": "rejected-b", "source_adapter": "tdnet_public", "source_url": "https://www.release.tdnet.info/inbs/a.pdf"}]
        result = publication.audit_cross_ledger_identity(accepted, rejected)
        assert result["status"] == "FAIL"
        assert any(issue["identity"] == "source_url:https://www.release.tdnet.info/inbs/a.pdf" for issue in result["issues"] if issue["code"] == "ACCEPTED_REJECTED_IDENTITY_COLLISION")


    def test_missing_event_id_fails_closed(self):
        result = publication.audit_cross_ledger_identity([{"source_adapter": "sec_edgar", "source_url": "https://www.sec.gov/a"}], [])
        assert result["status"] == "FAIL"
        assert result["issues"][0]["code"] == "MISSING_EVENT_ID"


    def test_invalid_url_is_not_invented_but_event_id_still_provides_identity(self):
        row = {"event_id": "a", "source_adapter": "tdnet_public", "source_url": "not-a-url"}
        result = publication.audit_cross_ledger_identity([row], [])
        assert result["status"] == "PASS"
        assert result["accepted_identity_keys_total"] == 1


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
    def test_persists_latest_seen_across_accepted_and_rejected_ledgers(self):
        result = publication.build_source_state(
            source_registry(),
            source_audit(),
            state(),
            [source_event("amd-old", "amd", "sec_edgar", "2026-08-09T04:00:00Z")],
            [
                source_event("amd-new", "amd", "sec_edgar", "2026-08-09T06:00:00Z"),
                source_event("tdnet-new", "tokyo-electron", "tdnet_public", "2026-08-09T05:00:00Z"),
            ],
        )
        by_id = {item["source_id"]: item for item in result["sources"]}
        assert by_id["amd"]["last_seen_id"] == "amd-new"
        assert by_id["amd"]["last_seen_published_at"] == "2026-08-09T06:00:00Z"
        assert by_id["amd"]["last_seen_disposition"] == "rejected"
        assert by_id["tdnet-japan-priority"]["last_seen_id"] == "tdnet-new"
        assert by_id["sk-hynix"]["last_seen_id"] is None
        assert by_id["sk-hynix"]["collection_status"] == "disabled"


    def test_audit_state_run_binding_mismatch_fails_closed(self):
        bad_state = state()
        bad_state["last_run_at"] = "2026-08-09T06:00:00Z"
        try:
            publication.build_source_state(source_registry(), source_audit(), bad_state, [], [])
        except RuntimeError as exc:
            assert "run binding mismatch" in str(exc)
        else:
            raise AssertionError("stale state must fail closed")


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


    def test_unknown_adapter_mapping_fails_closed(self):
        try:
            publication.build_source_state(
                source_registry(),
                source_audit(),
                state(),
                [source_event("x", "unknown-company", "unknown_adapter", "2026-08-09T05:00:00Z")],
                [],
            )
        except RuntimeError as exc:
            assert "cannot be mapped" in str(exc)
        else:
            raise AssertionError("unmapped ledger row must fail closed")


    def test_timezone_less_timestamp_fails_closed(self):
        try:
            publication.build_source_state(
                source_registry(),
                source_audit(),
                state(),
                [source_event("x", "amd", "sec_edgar", "2026-08-09T05:00:00")],
                [],
            )
        except RuntimeError as exc:
            assert "timezone missing" in str(exc)
        else:
            raise AssertionError("timezone-less cursor input must fail closed")


    def test_future_timestamp_fails_closed(self):
        try:
            publication.build_source_state(
                source_registry(),
                source_audit(),
                state(),
                [source_event("future", "amd", "sec_edgar", "2026-08-09T07:06:00Z")],
                [],
            )
        except RuntimeError as exc:
            assert "future published_at" in str(exc)
        else:
            raise AssertionError("future cursor input must fail closed")
