from __future__ import annotations

import json
from pathlib import Path

from src import audit_earnings_contract as contract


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


def event(document_type: str, adapter: str = "sec_edgar", event_id: str = "e1") -> dict:
    return {
        "event_id": event_id,
        "company_id": "example",
        "document_type": document_type,
        "source_adapter": adapter,
    }


def sec_row(**overrides):
    row = {
        "event_id": "e1",
        "company_id": "lam-research",
        "source_adapter": "sec_edgar",
        "document_type": "10-K",
        "freshness": "PASS",
        "report_date": "2026-06-28",
        "published_at": "2026-08-07T20:06:32Z",
        "accession_number": "0000707549-26-000037",
    }
    row.update(overrides)
    return row


def rejected(
    event_id: str,
    reason: str,
    document_type: str = "4",
    source_adapter: str = "sec_edgar",
):
    row = {
        "schema_version": "earnings-event.v1",
        "event_id": event_id,
        "company_id": "kla",
        "company_name": "KLA",
        "freshness": "REJECTED",
        "rejection_reason": reason,
        "document_type": document_type,
        "published_at": "2026-08-07T20:05:03Z",
        "published_timezone": "UTC",
        "retrieved_at": "2026-08-08T18:59:34Z",
        "source_adapter": source_adapter,
        "source_url": "https://www.sec.gov/Archives/edgar/data/319201/example-index.html",
        "accession_number": "0001193125-26-340226",
        "cik": 319201,
    }
    if source_adapter == "tdnet_public":
        row["source_url"] = "https://www.release.tdnet.info/inbs/example.pdf"
        row["published_timezone"] = "Asia/Tokyo"
        row["security_code"] = "6146"
        row.pop("accession_number", None)
        row.pop("cik", None)
    return row


def write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestBasis:
    def test_valid_raw_gaap_and_derived_non_gaap_metrics_pass(self) -> None:
        result = contract.audit_metric_basis(valid_payloads())
        assert result["status"] == "PASS"
        assert result["issues"] == []
        assert result["metrics_audited_total"] == 4

    def test_missing_artifact_fails_closed(self) -> None:
        payloads = valid_payloads()
        del payloads["verified_inventory_latest.json"]
        result = contract.audit_metric_basis(payloads)
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "MISSING_VERIFIED_METRIC_ARTIFACT" for issue in result["issues"])

    def test_raw_metric_requires_us_gaap_taxonomy_and_concept(self) -> None:
        payloads = valid_payloads()
        payloads["verified_revenue_latest.json"]["metrics"][0]["taxonomy"] = "custom"
        result = contract.audit_metric_basis(payloads)
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "RAW_METRIC_NOT_BOUND_TO_US_GAAP_XBRL" for issue in result["issues"])

    def test_raw_metric_rejects_conflicting_non_gaap_label(self) -> None:
        payloads = valid_payloads()
        payloads["verified_inventory_latest.json"]["metrics"][0]["accounting_basis"] = "derived-non-gaap"
        result = contract.audit_metric_basis(payloads)
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "RAW_METRIC_ACCOUNTING_BASIS_CONFLICT" for issue in result["issues"])

    def test_fcf_requires_explicit_derived_non_gaap_label(self) -> None:
        payloads = valid_payloads()
        del payloads["verified_fcf_latest.json"]["metrics"][0]["accounting_basis"]
        result = contract.audit_metric_basis(payloads)
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "DERIVED_METRIC_MISSING_NON_GAAP_LABEL" for issue in result["issues"])

    def test_fcf_requires_both_us_gaap_input_provenances(self) -> None:
        payloads = valid_payloads()
        payloads["verified_fcf_latest.json"]["metrics"][0]["inputs"]["capital_expenditures"]["taxonomy"] = "custom"
        result = contract.audit_metric_basis(payloads)
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "DERIVED_METRIC_INPUT_PROVENANCE_INCOMPLETE" for issue in result["issues"])

    def test_metric_count_mismatch_fails_closed(self) -> None:
        payloads = valid_payloads()
        payloads["verified_capex_latest.json"]["verified_metrics_total"] = 0
        result = contract.audit_metric_basis(payloads)
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "VERIFIED_METRIC_COUNT_MISMATCH" for issue in result["issues"])

    def test_wrong_metric_identity_fails_closed(self) -> None:
        payloads = valid_payloads()
        payloads["verified_inventory_latest.json"]["metrics"][0]["metric"] = "inventory"
        result = contract.audit_metric_basis(payloads)
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "INVALID_METRIC_IDENTITY" for issue in result["issues"])

    def test_10k_does_not_auto_label_metrics_gaap(self):
        item = contract.classify_event(event("10-K"))
        assert item["event_accounting_context"] == "US_GAAP_PRIMARY_FINANCIAL_STATEMENTS_PRESENT"
        assert item["automatic_gaap_metric_use"] is False
        assert item["metric_level_basis_required"] is True

    def test_8k_is_mixed_or_unverified(self):
        item = contract.classify_event(event("8-K"))
        assert item["event_accounting_context"] == "MIXED_OR_UNVERIFIED_EARNINGS_MATERIAL"
        assert item["automatic_gaap_metric_use"] is False

    def test_20f_basis_is_not_inferred_from_form(self):
        item = contract.classify_event(event("20-F"))
        assert item["event_accounting_context"] == "ACCOUNTING_BASIS_UNVERIFIED_FROM_FORM"

    def test_non_sec_source_remains_unverified(self):
        item = contract.classify_event(event("earnings_release", adapter="tdnet"))
        assert item["event_accounting_context"] == "UNVERIFIED_PRIMARY_SOURCE_BASIS"
        assert item["automatic_gaap_metric_use"] is False

    def test_unknown_sec_form_fails_closed(self):
        result = contract.audit_accounting_basis([event("S-1")])
        assert result["status"] == "FAIL"
        assert result["issues"][0]["code"] == "UNCLASSIFIED_ACCOUNTING_BASIS"


class TestReportingPeriods:
    def test_sec_10k_report_date_becomes_annual_period_end_without_fiscal_inference(self):
        item, = contract.audit_reporting_periods([sec_row()])["items"]
        assert item["period_end"] == "2026-06-28"
        assert item["accession_number"] == "0000707549-26-000037"
        assert item["period_kind"] == "ANNUAL_REPORT_PERIOD_END"
        assert item["period_kind_source"] == "SEC form type"
        assert item["fiscal_year"] is None
        assert item["fiscal_quarter"] is None
        assert item["normalization_status"] == "PRIMARY_PERIOD_END_AND_REPORT_KIND_ONLY"

    def test_sec_10q_is_interim_without_guessing_quarter_number(self):
        item, = contract.audit_reporting_periods([sec_row(document_type="10-Q")])["items"]
        assert item["period_kind"] == "INTERIM_REPORT_PERIOD_END"
        assert item["fiscal_year"] is None
        assert item["fiscal_quarter"] is None

    def test_audit_emits_v2_contract(self):
        result = contract.audit_reporting_periods([sec_row()])
        assert result["status"] == "PASS"
        assert result["schema_version"] == "earnings-period-normalization.v2"
        assert "fiscal year/quarter numbers are never inferred" in result["contract"]

    def test_non_sec_period_is_not_guessed(self):
        row = {
            "event_id": "e2",
            "company_id": "tokyo-electron",
            "source_adapter": "tdnet_public",
            "document_type": "TDNET_DISCLOSURE",
            "title": "2027年3月期 第1四半期決算短信",
        }
        assert contract.audit_reporting_periods([row])["items"] == []

    def test_non_10k_10q_sec_form_is_not_normalized(self):
        assert contract.audit_reporting_periods([sec_row(document_type="8-K")])["items"] == []

    def test_missing_sec_report_date_fails_closed_for_eligible_form(self):
        result = contract.audit_reporting_periods([sec_row(event_id="e3", report_date=None)])
        assert result["status"] == "FAIL"
        assert result["issues"][0]["code"] == "INVALID_PRIMARY_PERIOD"

    def test_invalid_primary_period_fails_closed(self):
        result = contract.audit_reporting_periods([sec_row(event_id="e4", report_date="2026-02-30")])
        assert result["status"] == "FAIL"
        assert result["issues"][0]["code"] == "INVALID_PRIMARY_PERIOD"

    def test_non_pass_freshness_fails_closed(self):
        result = contract.audit_reporting_periods([sec_row(event_id="e5", freshness="FAIL")])
        assert result["status"] == "FAIL"
        assert "freshness is not PASS" in result["issues"][0]["detail"]

    def test_missing_accession_fails_closed(self):
        result = contract.audit_reporting_periods([sec_row(event_id="e6", accession_number=None)])
        assert result["status"] == "FAIL"
        assert "missing SEC accession_number" in result["issues"][0]["detail"]

    def test_period_end_after_publication_fails_closed(self):
        result = contract.audit_reporting_periods([
            sec_row(event_id="e7", report_date="2026-08-08", published_at="2026-08-07T23:59:59Z")
        ])
        assert result["status"] == "FAIL"
        assert "report_date is after published_at" in result["issues"][0]["detail"]

    def test_timezone_naive_publication_fails_closed(self):
        result = contract.audit_reporting_periods([sec_row(event_id="e8", published_at="2026-08-07T20:06:32")])
        assert result["status"] == "FAIL"
        assert "timezone-naive" in result["issues"][0]["detail"]

    def test_duplicate_normalized_event_fails_closed(self):
        row = sec_row(event_id="e9")
        result = contract.audit_reporting_periods([row, row])
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "DUPLICATE_NORMALIZED_EVENT" for issue in result["issues"])


class TestRejections:
    def test_discovery_reason_is_preserved_but_not_promoted_to_canonical(self):
        result = contract.audit_rejections([], [rejected("a", "NOT_EARNINGS_RELATED")])
        assert result["status"] == "PASS"
        assert result["schema_version"] == "earnings-rejection-reason-audit.v3"
        assert result["rejection_stage_counts"] == {"DISCOVERY_FILTER": 1}
        assert result["detail_reason_counts"] == {"NOT_EARNINGS_RELATED": 1}
        assert result["canonical_reason_counts"] == {}

    def test_issue_26_canonical_enum_is_fixed(self):
        assert set(contract.CANONICAL_REJECTION_REASONS) == {
            "OUTSIDE_TIME_WINDOW",
            "UNKNOWN_PUBLISHED_TIME",
            "STALE_FISCAL_PERIOD",
            "DUPLICATE",
            "NOT_PRIMARY_SOURCE",
            "FUTURE_EARNINGS_EVENT",
            "REPOST",
            "MISMATCHED_COMPANY",
            "UNVERIFIED_NUMBER",
        }

    def test_canonical_validation_reason_is_classified_separately(self):
        result = contract.audit_rejections([], [rejected("a", "UNVERIFIED_NUMBER", document_type="10-Q")])
        assert result["status"] == "PASS"
        assert result["rejection_stage_counts"] == {"CANONICAL_VALIDATION": 1}
        assert result["canonical_reason_counts"] == {"UNVERIFIED_NUMBER": 1}
        assert result["detail_reason_counts"] == {}

    def test_unknown_reason_fails_closed(self):
        result = contract.audit_rejections([], [rejected("a", "MAYBE_OLD")])
        assert result["status"] == "FAIL"
        assert "UNKNOWN_REJECTION_REASON" in {issue["code"] for issue in result["issues"]}

    def test_accepted_and_rejected_collision_fails(self):
        accepted = [{"event_id": "same"}]
        result = contract.audit_rejections(accepted, [rejected("same", "NOT_EARNINGS_RELATED")])
        assert result["status"] == "FAIL"
        assert "EVENT_ACCEPTED_AND_REJECTED" in {issue["code"] for issue in result["issues"]}

    def test_source_fetch_failed_only_allowed_for_6k(self):
        result = contract.audit_rejections([], [rejected("a", "SOURCE_FETCH_FAILED", document_type="8-K")])
        assert result["status"] == "FAIL"
        assert "SOURCE_FETCH_FAILED_REASON_FORM_MISMATCH" in {issue["code"] for issue in result["issues"]}

    def test_unverified_6k_only_allowed_for_6k(self):
        result = contract.audit_rejections([], [rejected("a", "UNVERIFIED_6K", document_type="10-Q")])
        assert result["status"] == "FAIL"
        assert "UNVERIFIED_6K_REASON_FORM_MISMATCH" in {issue["code"] for issue in result["issues"]}

    def test_duplicate_rejected_event_id_fails(self):
        rows = [
            rejected("dup", "NOT_EARNINGS_RELATED"),
            rejected("dup", "NOT_EARNINGS_RELATED"),
        ]
        result = contract.audit_rejections([], rows)
        assert result["status"] == "FAIL"
        assert "DUPLICATE_REJECTED_EVENT_ID" in {issue["code"] for issue in result["issues"]}

    def test_missing_rejection_provenance_field_fails_closed(self):
        row = rejected("a", "NOT_EARNINGS_RELATED")
        row.pop("company_id")
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "MISSING_REJECTION_PROVENANCE_FIELD" in {issue["code"] for issue in result["issues"]}

    def test_missing_published_timezone_fails_closed(self):
        row = rejected("a", "NOT_EARNINGS_RELATED")
        row.pop("published_timezone")
        result = contract.audit_rejections([], [row])
        codes = {issue["code"] for issue in result["issues"]}
        assert result["status"] == "FAIL"
        assert "MISSING_REJECTION_PROVENANCE_FIELD" in codes
        assert "REJECTION_PUBLISHED_TIMEZONE_MISMATCH" in codes

    def test_source_adapter_domain_mismatch_fails_closed(self):
        row = rejected("a", "NOT_EARNINGS_RELATED")
        row["source_url"] = "https://example.com/not-primary"
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "REJECTION_SOURCE_DOMAIN_MISMATCH" in {issue["code"] for issue in result["issues"]}

    def test_retrieved_before_published_fails_closed(self):
        row = rejected("a", "NOT_EARNINGS_RELATED")
        row["retrieved_at"] = "2026-08-07T19:00:00Z"
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "REJECTED_RETRIEVED_BEFORE_PUBLISHED" in {issue["code"] for issue in result["issues"]}

    def test_timezone_less_published_at_fails_closed(self):
        row = rejected("a", "NOT_EARNINGS_RELATED")
        row["published_at"] = "2026-08-07T20:05:03"
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "INVALID_REJECTED_PUBLISHED_AT" in {issue["code"] for issue in result["issues"]}

    def test_sec_rejection_requires_accession_and_cik(self):
        row = rejected("a", "NOT_EARNINGS_RELATED")
        row.pop("accession_number")
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "MISSING_REJECTION_SOURCE_IDENTITY" in {issue["code"] for issue in result["issues"]}

    def test_sec_rejection_timezone_must_be_utc(self):
        row = rejected("a", "NOT_EARNINGS_RELATED")
        row["published_timezone"] = "America/New_York"
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "REJECTION_PUBLISHED_TIMEZONE_MISMATCH" in {issue["code"] for issue in result["issues"]}

    def test_tdnet_rejection_requires_security_code_and_primary_domain(self):
        row = rejected("a", "NOT_EARNINGS_RELATED", document_type="TDNET_DISCLOSURE", source_adapter="tdnet_public")
        result = contract.audit_rejections([], [row])
        assert result["status"] == "PASS"
        row.pop("security_code")
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "MISSING_REJECTION_SOURCE_IDENTITY" in {issue["code"] for issue in result["issues"]}

    def test_tdnet_rejection_timezone_must_be_asia_tokyo(self):
        row = rejected("a", "NOT_EARNINGS_RELATED", document_type="TDNET_DISCLOSURE", source_adapter="tdnet_public")
        row["published_timezone"] = "UTC"
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "REJECTION_PUBLISHED_TIMEZONE_MISMATCH" in {issue["code"] for issue in result["issues"]}


class TestConsensusSeparation:
    def test_current_actual_only_artifacts_are_consensus_free(self):
        payload = contract.audit_artifacts()
        assert payload["status"] == "PASS"
        assert payload["issues"] == []
        assert payload["checked_artifacts_total"] == len(contract.ACTUAL_ONLY_ARTIFACTS)
        assert payload["schema_version"] == "earnings-consensus-separation-audit.v2"
        assert payload["checked_string_values_total"] > 0

    def test_consensus_key_is_rejected_fail_closed(self, tmp_path: Path):
        artifact = tmp_path / "actual.json"
        write_json(artifact, {"metric": "revenue", "consensus_revenue": 123})
        payload = contract.audit_artifacts((artifact,))
        assert payload["status"] == "FAIL"
        assert payload["issues"][0]["code"] == "CONSENSUS_FIELD_IN_ACTUAL_ONLY_ARTIFACT"
        assert payload["issues"][0]["matched_token"] == "consensus"

    def test_nested_estimate_key_is_rejected(self, tmp_path: Path):
        artifact = tmp_path / "actual.json"
        write_json(artifact, {"events": [{"metrics": {"analyst_estimate": 10}}]})
        payload = contract.audit_artifacts((artifact,))
        assert payload["status"] == "FAIL"
        assert any(issue["matched_token"] == "estimate" for issue in payload["issues"])
        assert any("events[0].metrics.analyst_estimate" in issue["key_path"] for issue in payload["issues"])

    def test_consensus_semantic_value_is_rejected_fail_closed(self, tmp_path: Path):
        artifact = tmp_path / "actual.json"
        write_json(artifact, {"metric": "revenue", "value_type": "consensus"})
        payload = contract.audit_artifacts((artifact,))
        assert payload["status"] == "FAIL"
        assert payload["issues"] == [
            {
                "code": "CONSENSUS_SEMANTIC_VALUE_IN_ACTUAL_ONLY_ARTIFACT",
                "artifact": str(artifact),
                "value_path": "$.value_type",
                "matched_value": "consensus",
            }
        ]

    def test_compound_estimate_semantic_value_is_rejected(self, tmp_path: Path):
        artifact = tmp_path / "actual.json"
        write_json(artifact, {"metrics": [{"basis": "Analyst Estimate"}]})
        payload = contract.audit_artifacts((artifact,))
        assert payload["status"] == "FAIL"
        assert any(
            issue.get("code") == "CONSENSUS_SEMANTIC_VALUE_IN_ACTUAL_ONLY_ARTIFACT"
            and issue.get("value_path") == "$.metrics[0].basis"
            and issue.get("matched_value") == "analyst_estimate"
            for issue in payload["issues"]
        )

    def test_consensus_words_in_provenance_values_do_not_trigger(self, tmp_path: Path):
        artifact = tmp_path / "actual.json"
        write_json(
            artifact,
            {
                "contract": "Consensus values require a separate source contract.",
                "source_url": "https://example.invalid/actual",
            },
        )
        payload = contract.audit_artifacts((artifact,))
        assert payload["status"] == "PASS"

    def test_actual_enum_values_remain_allowed(self, tmp_path: Path):
        artifact = tmp_path / "actual.json"
        write_json(
            artifact,
            {
                "value_type": "actual",
                "accounting_basis": "us-gaap-xbrl-fact",
                "status": "PASS",
            },
        )
        payload = contract.audit_artifacts((artifact,))
        assert payload["status"] == "PASS"
        assert payload["issues"] == []

    def test_missing_actual_only_artifact_fails_closed(self, tmp_path: Path):
        payload = contract.audit_artifacts((tmp_path / "missing.json",))
        assert payload["status"] == "FAIL"
        assert payload["issues"] == [
            {
                "code": "ACTUAL_ONLY_ARTIFACT_MISSING",
                "artifact": str(tmp_path / "missing.json"),
            }
        ]

    def test_forbidden_tokens_cover_consensus_and_expectation_language(self):
        required = {"consensus", "estimate", "expected", "forecast", "analyst", "beat", "miss", "surprise"}
        assert required.issubset(set(contract.FORBIDDEN_KEY_TOKENS))
        assert {"consensus", "analyst_estimate", "street_consensus"}.issubset(
            contract.FORBIDDEN_SEMANTIC_VALUES
        )
