from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from src.audit_earnings_contract import audit_published_at

MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "audit_earnings_evidence.py"
SPEC = importlib.util.spec_from_file_location("audit_earnings_evidence", MODULE_PATH)
assert SPEC and SPEC.loader
evidence = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = evidence
SPEC.loader.exec_module(evidence)


def test_audit_accepts_valid_primary_content_hash():
    row = {
        "event_id": "evt-1",
        "evidence_url": "https://data.sec.gov/submissions/CIK0000002488.json",
        "evidence_scope": "SEC_SUBMISSIONS_JSON",
        "source_content_sha256": "a" * 64,
        "source_content_bytes": 123,
    }
    assert evidence.audit_evidence([row]) == []


def test_audit_rejects_non_primary_empty_and_bad_hash():
    row = {
        "event_id": "evt-1",
        "evidence_url": "https://example.com/news",
        "evidence_scope": "UNKNOWN",
        "source_content_sha256": "bad",
        "source_content_bytes": 0,
    }
    codes = {issue["code"] for issue in evidence.audit_evidence([row])}
    assert codes == {
        "INVALID_SOURCE_SHA256",
        "EMPTY_SOURCE_CONTENT",
        "NON_PRIMARY_DOMAIN",
        "INVALID_EVIDENCE_SCOPE",
    }


def test_sec_verify_event_hashes_submissions_and_checks_accession(monkeypatch):
    payload = {
        "filings": {
            "recent": {
                "accessionNumber": ["0000707549-26-000037"],
            }
        }
    }
    raw = json.dumps(payload).encode("utf-8")

    def fake_request(url: str, user_agent: str, retries: int = 1, timeout: int = 30):
        assert url == "https://data.sec.gov/submissions/CIK0000707549.json"
        return raw, "application/json"

    monkeypatch.setattr(evidence, "request_bytes", fake_request)
    row = evidence.verify_event(
        {
            "event_id": "evt-sec",
            "company_id": "lam-research",
            "document_type": "10-K",
            "published_at": "2026-08-07T20:06:32Z",
            "source_adapter": "sec_edgar",
            "source_url": "https://www.sec.gov/Archives/example-index.html",
            "cik": 707549,
            "accession_number": "0000707549-26-000037",
        },
        "test-agent",
        datetime(2026, 8, 8, 9, 0, tzinfo=timezone.utc),
    )
    assert row["evidence_scope"] == "SEC_SUBMISSIONS_JSON"
    assert row["evidence_url"] == "https://data.sec.gov/submissions/CIK0000707549.json"
    assert row["source_content_sha256"] == hashlib.sha256(raw).hexdigest()


def timestamp_payload(acceptance: str = "2026-08-07T20:06:32.000Z"):
    return {
        "filings": {
            "recent": {
                "accessionNumber": ["0000707549-26-000037"],
                "acceptanceDateTime": [acceptance],
            }
        }
    }


def timestamp_event(published_at: str = "2026-08-07T20:06:32Z"):
    return {
        "event_id": "event-1",
        "company_id": "lam-research",
        "source_adapter": "sec_edgar",
        "cik": 707549,
        "accession_number": "0000707549-26-000037",
        "published_at": published_at,
    }


def test_one_second_mismatch_fails_closed():
    result = audit_published_at([timestamp_event("2026-08-07T20:06:33Z")], {707549: timestamp_payload()})
    assert result["status"] == "FAIL"
    assert result["issues"][0]["code"] == "SEC_PUBLISHED_AT_MISMATCH"
    assert result["issues"][0]["delta_seconds"] == 1
