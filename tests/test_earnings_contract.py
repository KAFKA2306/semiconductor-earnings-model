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

    def test_fcf_requires_both_us_gaap_input_provenances(self) -> None:
        payloads = valid_payloads()
        payloads["verified_fcf_latest.json"]["metrics"][0]["inputs"]["capital_expenditures"]["taxonomy"] = "custom"
        result = contract.audit_metric_basis(payloads)
        assert result["status"] == "FAIL"
        assert any(issue["code"] == "DERIVED_METRIC_INPUT_PROVENANCE_INCOMPLETE" for issue in result["issues"])

    def test_10k_does_not_auto_label_metrics_gaap(self):
        item, = contract.audit_accounting_basis([event("10-K")])["items"]
        assert item["event_accounting_context"] == "US_GAAP_PRIMARY_FINANCIAL_STATEMENTS_PRESENT"
        assert item["automatic_gaap_metric_use"] is False
        assert item["metric_level_basis_required"] is True

class TestReportingPeriods:
    def test_sec_10q_is_interim_without_guessing_quarter_number(self):
        item, = contract.audit_reporting_periods([sec_row(document_type="10-Q")])["items"]
        assert item["period_kind"] == "INTERIM_REPORT_PERIOD_END"
        assert item["fiscal_year"] is None
        assert item["fiscal_quarter"] is None

    def test_missing_sec_report_date_fails_closed_for_eligible_form(self):
        result = contract.audit_reporting_periods([sec_row(event_id="e3", report_date=None)])
        assert result["status"] == "FAIL"
        assert result["issues"][0]["code"] == "INVALID_PRIMARY_PERIOD"

class TestRejections:
    def test_accepted_and_rejected_collision_fails(self):
        accepted = [{"event_id": "same"}]
        result = contract.audit_rejections(accepted, [rejected("same", "NOT_EARNINGS_RELATED")])
        assert result["status"] == "FAIL"
        assert "EVENT_ACCEPTED_AND_REJECTED" in {issue["code"] for issue in result["issues"]}

    def test_source_adapter_domain_mismatch_fails_closed(self):
        row = rejected("a", "NOT_EARNINGS_RELATED")
        row["source_url"] = "https://example.com/not-primary"
        result = contract.audit_rejections([], [row])
        assert result["status"] == "FAIL"
        assert "REJECTION_SOURCE_DOMAIN_MISMATCH" in {issue["code"] for issue in result["issues"]}

class TestConsensusSeparation:
    def test_nested_estimate_key_is_rejected(self, tmp_path: Path):
        artifact = tmp_path / "actual.json"
        write_json(artifact, {"events": [{"metrics": {"analyst_estimate": 10}}]})
        payload = contract.audit_artifacts((artifact,))
        assert payload["status"] == "FAIL"
        assert any(issue["matched_token"] == "estimate" for issue in payload["issues"])
        assert any("events[0].metrics.analyst_estimate" in issue["key_path"] for issue in payload["issues"])


class TestSemiconductorSecCoverage:
    def test_research_universe_us_issuers_have_sec_cik_sources(self):
        root = Path(__file__).resolve().parents[1]
        entity_registry = json.loads((root / "data/registry/entities.json").read_text(encoding="utf-8"))
        source_registry = json.loads(contract.REGISTRY_PATH.read_text(encoding="utf-8"))
        universe = next(
            universe for universe in entity_registry["research_universes"]
            if universe["id"] == "semiconductor-research-50"
        )
        enabled_sources = {
            source["ticker"]: source
            for source in source_registry["sources"]
            if source.get("adapter") == "sec_edgar" and source.get("enabled") is True
        }

        missing = [
            member["entity_id"]
            for member in universe["members"]
            if member["entity_id"].startswith("US:")
            and (
                member["entity_id"].removeprefix("US:") not in enabled_sources
                or not isinstance(enabled_sources[member["entity_id"].removeprefix("US:")].get("cik"), int)
                or enabled_sources[member["entity_id"].removeprefix("US:")]["cik"] <= 0
            )
        ]
        assert missing == []
