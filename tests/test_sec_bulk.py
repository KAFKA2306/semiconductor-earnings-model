from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from src import extract_verified_sec as sec_revenue
from src import sec_bulk


def write_registry(path: Path, ciks: list[int] | None = None) -> None:
    ciks = ciks or [123, 456]
    sources = [
        {"id": f"issuer-{cik}", "adapter": "sec_edgar", "enabled": True, "cik": cik}
        for cik in ciks
    ]
    sources.extend(
        [
            {"id": "disabled", "adapter": "sec_edgar", "enabled": False, "cik": 789},
            {"id": "other", "adapter": "tdnet_public", "enabled": True},
        ]
    )
    path.write_text(json.dumps({"sources": sources}), encoding="utf-8")


def companyfacts_payload(cik: int, value: int = 100) -> dict[str, object]:
    return {
        "cik": cik,
        "entityName": f"Issuer {cik}",
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "label": "Revenue",
                    "description": "Revenue",
                    "units": {
                        "USD": [
                            {
                                "start": "2026-01-01",
                                "end": "2026-03-31",
                                "val": value,
                                "accn": f"000000{cik}-26-000001",
                                "fy": 2026,
                                "fp": "Q1",
                                "form": "10-Q",
                                "filed": "2026-04-20",
                                "frame": "CY2026Q1",
                            }
                        ]
                    },
                }
            }
        },
    }


def submissions_payload(cik: int) -> dict[str, object]:
    return {
        "cik": cik,
        "name": f"Issuer {cik}",
        "filings": {
            "recent": {
                "accessionNumber": [f"000000{cik}-26-000001"],
                "filingDate": ["2026-04-20"],
                "reportDate": ["2026-03-31"],
                "acceptanceDateTime": ["20260420123456"],
                "act": ["34"],
                "form": ["10-Q"],
                "fileNumber": ["001-00001"],
                "filmNumber": ["261234567"],
                "items": [""],
                "size": [12345],
                "isXBRL": [1],
                "isInlineXBRL": [1],
                "primaryDocument": ["form10q.htm"],
                "primaryDocDescription": ["FORM 10-Q"],
            }
        },
    }


def write_zip(path: Path, payloads: dict[int, dict[str, object]]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for cik, payload in payloads.items():
            archive.writestr(f"CIK{cik:010d}.json", json.dumps(payload))


def test_request_policy_enforces_sec_ten_requests_per_second_limit() -> None:
    clock = [0.0]
    slept: list[float] = []

    def monotonic() -> float:
        return clock[0]

    def sleeper(delay: float) -> None:
        slept.append(delay)
        clock[0] += delay

    policy = sec_bulk.RequestPolicy("example@example.com", monotonic=monotonic, sleeper=sleeper)
    policy.wait()
    clock[0] += 0.02
    policy.wait()

    assert slept == pytest.approx([0.08])
    with pytest.raises(ValueError, match="10 requests/second"):
        sec_bulk.RequestPolicy("example@example.com", min_interval_seconds=0.01)


def test_bulk_and_api_payloads_use_identical_record_identity() -> None:
    payload = companyfacts_payload(123)
    bulk = sec_bulk.normalize_companyfacts(payload, "issuer-123")
    api = sec_bulk.normalize_companyfacts(json.loads(json.dumps(payload)), "issuer-123")
    assert bulk == api
    assert bulk[0]["record_id"] == api[0]["record_id"]


def test_merge_dedupes_identical_records_and_never_silently_overwrites_conflicts() -> None:
    base = sec_bulk.normalize_companyfacts(companyfacts_payload(123, value=100), "issuer-123")
    identical = sec_bulk.normalize_companyfacts(companyfacts_payload(123, value=100), "issuer-123")
    merged, audit = sec_bulk.merge_records(base, identical)
    assert merged == base
    assert audit["duplicate_record_count"] == 1
    assert audit["conflict_count"] == 0
    assert audit["status"] == "PASS"

    changed = sec_bulk.normalize_companyfacts(companyfacts_payload(123, value=101), "issuer-123")
    conflicted, conflict_audit = sec_bulk.merge_records(base, changed)
    assert conflicted == base
    assert conflict_audit["conflict_count"] == 1
    assert conflict_audit["status"] == "CONFLICT"
    assert conflicted[0]["value"] == 100


def revenue_payload(cik: int, accession: str) -> dict[str, object]:
    return {
        "cik": cik,
        "entityName": "Issuer",
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "start": "2026-01-01",
                                "end": "2026-03-31",
                                "val": 100,
                                "accn": accession,
                                "fy": 2026,
                                "fp": "Q1",
                                "form": "10-Q",
                                "filed": "2026-04-20",
                            }
                        ]
                    }
                }
            }
        },
    }
