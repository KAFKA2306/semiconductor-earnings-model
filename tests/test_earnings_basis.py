from __future__ import annotations

from src import audit_earnings_contract as module


def raw_payload(metric_name: str, concept: str) -> dict:
    return {
        "status": "PASS",
        "issues": [],
        "verified_metrics_total": 1,
        "metrics": [
            {
                "event_id": f"evt-{metric_name}",
                "metric": metric_name,
                "taxonomy": "us-gaap",
                "concept": concept,
            }
        ],
    }


def fcf_payload() -> dict:
    return {
        "status": "PASS",
        "issues": [],
        "verified_metrics_total": 1,
        "metrics": [
            {
                "event_id": "evt-fcf",
                "metric": "free_cash_flow",
                "accounting_basis": "derived-non-gaap",
                "derivation": "NetCashProvidedByUsedInOperatingActivities - PaymentsToAcquirePropertyPlantAndEquipment",
                "inputs": {
                    "operating_cash_flow": {
                        "taxonomy": "us-gaap",
                        "concept": "NetCashProvidedByUsedInOperatingActivities",
                    },
                    "capital_expenditures": {
                        "taxonomy": "us-gaap",
                        "concept": "PaymentsToAcquirePropertyPlantAndEquipment",
                    },
                },
            }
        ],
    }


def valid_payloads() -> dict[str, dict]:
    return {
        "verified_revenue_latest.json": raw_payload("revenue", "RevenueFromContractWithCustomerExcludingAssessedTax"),
        "verified_capex_latest.json": raw_payload("capital_expenditures", "PaymentsToAcquirePropertyPlantAndEquipment"),
        "verified_inventory_latest.json": raw_payload("inventory_net", "InventoryNet"),
        "verified_fcf_latest.json": fcf_payload(),
    }


def test_valid_raw_gaap_and_derived_non_gaap_metrics_pass() -> None:
    result = module.audit_metric_basis(valid_payloads())
    assert result["status"] == "PASS"
    assert result["issues"] == []
    assert result["metrics_audited_total"] == 4


def test_missing_artifact_fails_closed() -> None:
    payloads = valid_payloads()
    del payloads["verified_inventory_latest.json"]
    result = module.audit_metric_basis(payloads)
    assert result["status"] == "FAIL"
    assert any(issue["code"] == "MISSING_VERIFIED_METRIC_ARTIFACT" for issue in result["issues"])


def test_raw_metric_requires_us_gaap_taxonomy_and_concept() -> None:
    payloads = valid_payloads()
    payloads["verified_revenue_latest.json"]["metrics"][0]["taxonomy"] = "custom"
    result = module.audit_metric_basis(payloads)
    assert result["status"] == "FAIL"
    assert any(issue["code"] == "RAW_METRIC_NOT_BOUND_TO_US_GAAP_XBRL" for issue in result["issues"])


def test_raw_metric_rejects_conflicting_non_gaap_label() -> None:
    payloads = valid_payloads()
    payloads["verified_inventory_latest.json"]["metrics"][0]["accounting_basis"] = "derived-non-gaap"
    result = module.audit_metric_basis(payloads)
    assert result["status"] == "FAIL"
    assert any(issue["code"] == "RAW_METRIC_ACCOUNTING_BASIS_CONFLICT" for issue in result["issues"])


def test_fcf_requires_explicit_derived_non_gaap_label() -> None:
    payloads = valid_payloads()
    del payloads["verified_fcf_latest.json"]["metrics"][0]["accounting_basis"]
    result = module.audit_metric_basis(payloads)
    assert result["status"] == "FAIL"
    assert any(issue["code"] == "DERIVED_METRIC_MISSING_NON_GAAP_LABEL" for issue in result["issues"])


def test_fcf_requires_both_us_gaap_input_provenances() -> None:
    payloads = valid_payloads()
    payloads["verified_fcf_latest.json"]["metrics"][0]["inputs"]["capital_expenditures"]["taxonomy"] = "custom"
    result = module.audit_metric_basis(payloads)
    assert result["status"] == "FAIL"
    assert any(issue["code"] == "DERIVED_METRIC_INPUT_PROVENANCE_INCOMPLETE" for issue in result["issues"])


def test_metric_count_mismatch_fails_closed() -> None:
    payloads = valid_payloads()
    payloads["verified_capex_latest.json"]["verified_metrics_total"] = 0
    result = module.audit_metric_basis(payloads)
    assert result["status"] == "FAIL"
    assert any(issue["code"] == "VERIFIED_METRIC_COUNT_MISMATCH" for issue in result["issues"])


def test_wrong_metric_identity_fails_closed() -> None:
    payloads = valid_payloads()
    payloads["verified_inventory_latest.json"]["metrics"][0]["metric"] = "inventory"
    result = module.audit_metric_basis(payloads)
    assert result["status"] == "FAIL"
    assert any(issue["code"] == "INVALID_METRIC_IDENTITY" for issue in result["issues"])


def event(document_type: str, adapter: str = "sec_edgar", event_id: str = "e1") -> dict:
    return {
        "event_id": event_id,
        "company_id": "example",
        "document_type": document_type,
        "source_adapter": adapter,
    }


def test_10k_does_not_auto_label_metrics_gaap():
    item = module.classify_event(event("10-K"))
    assert item["event_accounting_context"] == "US_GAAP_PRIMARY_FINANCIAL_STATEMENTS_PRESENT"
    assert item["automatic_gaap_metric_use"] is False
    assert item["metric_level_basis_required"] is True


def test_8k_is_mixed_or_unverified():
    item = module.classify_event(event("8-K"))
    assert item["event_accounting_context"] == "MIXED_OR_UNVERIFIED_EARNINGS_MATERIAL"
    assert item["automatic_gaap_metric_use"] is False


def test_20f_basis_is_not_inferred_from_form():
    item = module.classify_event(event("20-F"))
    assert item["event_accounting_context"] == "ACCOUNTING_BASIS_UNVERIFIED_FROM_FORM"


def test_non_sec_source_remains_unverified():
    item = module.classify_event(event("earnings_release", adapter="tdnet"))
    assert item["event_accounting_context"] == "UNVERIFIED_PRIMARY_SOURCE_BASIS"
    assert item["automatic_gaap_metric_use"] is False


def test_unknown_sec_form_fails_closed():
    result = module.audit_accounting_basis([event("S-1")])
    assert result["status"] == "FAIL"
    assert result["issues"][0]["code"] == "UNCLASSIFIED_ACCOUNTING_BASIS"
