import hashlib
import json
import urllib.error
from datetime import date

import pytest

from src.io import get
from src.io.get import _sec_fact_date, extract_research_sec_company_facts


def _fact(value, accession, *, concept_form="10-K", start="2020-01-01", end="2020-12-31", filed="2021-02-01"):
    return {
        "accn": accession,
        "form": concept_form,
        "start": start,
        "end": end,
        "filed": filed,
        "fy": 2020,
        "fp": "FY",
        "val": value,
    }


def test_research_backfill_uses_exact_historical_filing_facts_with_provenance():
    entity = {"id": "teradyne", "ticker": "TER", "cik": 97210}
    accession = "0000097210-21-000001"
    facts = {
        "Revenues": {"units": {"USD": [_fact(100, accession)]}},
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [_fact(90, accession, end="2019-12-31")] }},
        "OperatingIncomeLoss": {"units": {"USD": [_fact(20, accession)]}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [_fact(30, accession)]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [_fact(5, accession)]}},
    }
    source_url = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000097210.json"
    digest = hashlib.sha256(b"official payload bytes").hexdigest()
    result, financial_rows, _ = extract_research_sec_company_facts(
        entity,
        {"cik": 97210, "entityName": "TERADYNE, INC.", "facts": {"us-gaap": facts}},
        digest,
        source_url,
        today=date(2026, 12, 13),
    )

    revenue_metric, revenue_facts = result["revenue_source"]
    assert revenue_metric["concept"] == "Revenues"
    assert revenue_facts == facts["Revenues"]["units"]["USD"]
    assert result["status"] == "covered"
    assert {row["metric"] for row in financial_rows} == {
        "operating_income", "operating_cash_flow", "capital_expenditures",
    }
    assert all(row["entity_id"] == "US:TER" for row in financial_rows)
    assert all(row["source_payload_sha256"] == digest for row in financial_rows)
    assert all(row["collection_mode"] == "historical_companyfacts_backfill" for row in financial_rows)
    assert all(row["period_end"] == "2020-12-31" and row["unit"] == "USD" for row in financial_rows)


def test_research_backfill_does_not_accept_future_filing_dates():
    entity = {"id": "teradyne", "ticker": "TER", "cik": 97210}
    payload = {
        "cik": 97210,
        "facts": {"us-gaap": {
            "Revenues": {"units": {"USD": [_fact(100, "0001", filed="2027-01-01")]}},
        }},
    }
    result, financial_rows, _ = extract_research_sec_company_facts(
        entity, payload, "a" * 64,
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000097210.json",
        today=date(2026, 12, 13),
    )
    assert result["revenue_source"] is None
    assert result["rejected_candidates"]
    assert financial_rows == []


def test_research_backfill_rejects_companyfacts_cik_mismatch():
    with pytest.raises(ValueError, match="CIK mismatch"):
        extract_research_sec_company_facts(
            {"id": "teradyne", "ticker": "TER", "cik": 97210},
            {"cik": 1, "facts": {"us-gaap": {}}},
            "a" * 64,
            "https://data.sec.gov/api/xbrl/companyfacts/CIK0000097210.json",
            today=date(2026, 12, 13),
        )


def test_research_backfill_preserves_identity_when_taxonomy_is_unsupported():
    result, financial_rows, _ = extract_research_sec_company_facts(
        {"id": "tsmc", "ticker": "TSM", "cik": 1046179},
        {"cik": 1046179, "entityName": "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD", "facts": {"ifrs-full": {}}},
        "a" * 64,
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0001046179.json",
        today=date(2026, 12, 13),
    )

    assert result["status"] == "unsupported_taxonomy"
    assert result["entity_id"] == "US:TSM"
    assert result["company_id"] == "tsmc"
    assert result["taxonomy"] == ["ifrs-full"]
    assert result["revenue_source"] is None
    assert financial_rows == []


def test_research_backfill_parses_sec_iso_week_period_dates():
    assert _sec_fact_date("2025-W27-7") == date(2025, 7, 6)


def test_research_backfill_keeps_verified_company_when_another_issuer_fetch_fails(tmp_path, monkeypatch, capsys):
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    research_registry = tmp_path / "entities.json"
    research_registry.write_text(json.dumps({
        "research_universes": [{"id": "semiconductor-research-50", "members": [
                {"entity_id": "US:TER"}, {"entity_id": "US:NXPI"}, {"entity_id": "FR:STMPA"},
        ]}],
        "entities": [
            {"id": "US:TER", "name": "Teradyne", "ticker": "TER"},
            {"id": "US:NXPI", "name": "NXP Semiconductors", "ticker": "NXPI"},
                {"id": "FR:STMPA", "name": "STMicroelectronics", "ticker": "STM"},
        ],
    }), encoding="utf-8")
    source_registry = tmp_path / "sources.json"
    source_registry.write_text(json.dumps({"sources": [
        {"id": "teradyne", "ticker": "TER", "cik": 97210, "adapter": "sec_edgar", "enabled": True},
        {"id": "nxp", "ticker": "NXPI", "cik": 1413447, "adapter": "sec_edgar", "enabled": True},
        {"id": "stmicroelectronics", "ticker": "STM", "cik": 932787, "adapter": "sec_edgar", "enabled": False,
         "research_entity_id": "FR:STMPA"},
    ]}), encoding="utf-8")
    teradyne_facts = {"cik": 97210, "entityName": "TERADYNE, INC.", "facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [_fact(100, "0000097210-21-000001")]}},
        "OperatingIncomeLoss": {"units": {"USD": [_fact(20, "0000097210-21-000001")]}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [_fact(30, "0000097210-21-000001")]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [_fact(5, "0000097210-21-000001")]}},
    }}}
    submissions = {
        97210: {"cik": "0000097210", "tickers": ["TER"]},
        1413447: {"cik": "0001413447", "tickers": ["NXPI"]},
        932787: {"cik": "0000932787", "tickers": ["STM"]},
    }

    def request_bytes(url, user_agent, timeout=60):
        for cik, payload in submissions.items():
            if url == get.SEC_SUBMISSIONS_JSON_URL.format(cik=cik):
                return json.dumps(payload).encode("utf-8")
        if url.endswith("CIK0000097210.json"):
            return json.dumps(teradyne_facts).encode("utf-8")
        if url.endswith("CIK0000932787.json"):
            return json.dumps({"cik": 932787, "entityName": "STMICROELECTRONICS N.V.",
                               "facts": {"ifrs-full": {}}}).encode("utf-8")
        raise urllib.error.URLError("temporary SEC response failure")

    monkeypatch.setattr(get, "RESEARCH_ENTITIES_PATH", research_registry)
    monkeypatch.setattr(get, "REGISTRY_PATH", source_registry)
    monkeypatch.setattr(get, "ROOT", tmp_path)
    monkeypatch.setattr(get, "LEDGER_DIR", ledger)
    monkeypatch.setattr(get, "VERIFIED_RESEARCH_FINANCIALS_PATH", ledger / "verified_sec_financial_actuals.ndjson")
    monkeypatch.setattr(get, "VERIFIED_RESEARCH_BACKFILL_MANIFEST_PATH", ledger / "verified_research_sec_backfill_manifest.json")
    monkeypatch.setattr(get, "MIN_REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(get, "request_bytes", request_bytes)

    import src.derive_revenue_growth as growth

    def project_actuals(metrics):
        metric, rows = metrics[0]
        row = rows[0]
        return [{
            "company_id": metric["company_id"], "ticker": metric["ticker"], "concept": metric["concept"],
            "accession_number": row["accn"], "period_start": row["start"], "period_end": row["end"],
            "unit": "USD", "value": row["val"],
        }]

    monkeypatch.setattr(growth, "project_actuals", project_actuals)
    monkeypatch.setenv("SEC_USER_AGENT", "test contact@example.invalid")

    assert get.backfill_research_sec_actuals(["--now", "2026-12-13"]) == 0
    manifest = json.loads((ledger / "verified_research_sec_backfill_manifest.json").read_text(encoding="utf-8"))
    revenue_rows = [json.loads(line) for line in (ledger / "verified_revenue_actuals.ndjson").read_text(encoding="utf-8").splitlines()]
    financial_rows = [json.loads(line) for line in (ledger / "verified_sec_financial_actuals.ndjson").read_text(encoding="utf-8").splitlines()]
    assert manifest["status"] == "PARTIAL"
    assert manifest["target_issuer_count"] == 3
    assert manifest["identity_verified_count"] == 3
    assert manifest["revenue_covered_count"] == 1
    assert manifest["issues"] == [
        {
            "ticker": "NXPI", "cik": 1413447, "code": "SEC_COMPANYFACTS_FETCH_OR_VALIDATION_FAILED",
            "detail": "<urlopen error temporary SEC response failure>",
        },
        {"ticker": "STM", "entity_id": "FR:STMPA", "code": "UNSUPPORTED_NON_US_ENTITY_SCOPE"},
    ]
    assert len(revenue_rows) == 1 and revenue_rows[0]["entity_id"] == "US:TER"
    assert {row["metric"] for row in financial_rows} == {"operating_income", "operating_cash_flow", "capital_expenditures"}
    assert "\"status\": \"PARTIAL\"" in capsys.readouterr().out
