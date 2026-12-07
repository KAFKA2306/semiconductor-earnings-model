from __future__ import annotations

from src import audit_earnings_contract as mod


def sec_event(event_id: str, report_date: str | None = "2026-06-30", document_type: str = "10-Q"):
    return {
        "event_id": event_id,
        "company_id": "amd",
        "source_adapter": "sec_edgar",
        "report_date": report_date,
        "document_type": document_type,
    }


def test_same_company_period_and_document_type_fails_even_with_different_event_ids():
    result = mod.audit_semantic_duplicates([sec_event("a"), sec_event("b")])
    assert result["status"] == "FAIL"
    assert result["duplicate_count"] == 1
    assert result["duplicates"][0]["code"] == "DUPLICATE_SEMANTIC_EARNINGS_EVENT"


def test_different_document_types_are_not_collapsed():
    result = mod.audit_semantic_duplicates([sec_event("a", document_type="8-K"), sec_event("b", document_type="10-Q")])
    assert result["status"] == "PASS"
    assert result["duplicate_count"] == 0
