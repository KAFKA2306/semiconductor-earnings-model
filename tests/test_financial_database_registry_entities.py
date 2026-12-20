import hashlib
import json
from pathlib import Path

from src.io import api
from src.io.api import research_sec_entities, run_financial_models


ROOT = Path(__file__).parents[1]


def test_research_sec_issuers_reuse_verified_identity_and_keep_non_usd_out() -> None:
    registered = [{"id": "arm", "cik": "1973239"}]
    entities = research_sec_entities(registered)
    assert [entity["id"] for entity in entities].count("arm") == 1
    assert not any(entity.get("research_entity_id") == "US:ARM" for entity in entities)
    assert any(entity.get("research_entity_id") == "US:ALAB" and entity["cik"] == "1736297" for entity in entities)
    assert not any(entity.get("research_entity_id") in {"US:TSM", "US:ASML", "US:GFS"} for entity in entities)
    assert all(":" not in entity["id"] for entity in entities)
    annual_entities = research_sec_entities(registered, include_ifrs=True)
    assert any(entity.get("research_entity_id") == "US:GFS" and entity["taxonomy"] == "ifrs-full"
               for entity in annual_entities)
    assert not any(entity.get("research_entity_id") in {"US:TSM", "US:ASML"} for entity in annual_entities)


def test_research_facts_keep_filing_time_taxonomy_and_ir_source() -> None:
    result = run_financial_models({
        "research_entity": [{"id": "US:GFS"}, {"id": "JP:8035"}],
        "research_fact": [
            {"id": "gfs-cash", "issuer_id": "US:GFS", "concept_id": "cash", "value": 10,
             "unit": "USD", "period_end": "2025-12-31", "period_type": "instant",
             "source_url": "https://www.sec.gov/Archives/example", "filed": "2026-02-10",
             "retrieved_at": "2026-02-11T00:00:00Z", "taxonomy": "ifrs-full",
             "source_payload_sha256": "a" * 64},
            {"id": "tel-capex", "issuer_id": "JP:8035", "concept_id": "capital_expenditures",
             "value": 20, "unit": "JPY", "period_end": "2026-03-31", "period_type": "duration",
             "source_url": "https://www.tel.com/ir/example.pdf", "filed": "2026-05-01",
             "source_payload_sha256": "b" * 64},
        ],
        "audit_context": [{"generated_date": "2026-12-20"}],
    })
    facts = {row["id"]: row for row in result["observations"]}
    assert facts["gfs-cash"]["taxonomy"] == "ifrs-full"
    assert facts["gfs-cash"]["as_of"] == "2026-02-10"
    assert facts["gfs-cash"]["observed_at"] == "2026-02-11T00:00:00Z"
    assert facts["gfs-cash"]["source_payload_sha256"] == "a" * 64
    assert facts["tel-capex"]["source_tier"] == "primary_company"
    assert facts["tel-capex"]["source_name"] == "Company investor relations"
    assert facts["tel-capex"]["source_payload_sha256"] == "b" * 64


def test_ifrs_6k_quarter_preserves_period_and_does_not_convert_currency(tmp_path, monkeypatch) -> None:
    accession = "0001709048-25-000071"
    def payload(currency: str) -> dict:
        def fact(value: int) -> dict:
            return {"start": "2025-07-01", "end": "2025-09-30", "filed": "2025-11-12",
                    "form": "6-K", "accn": accession, "val": value}
        return {"facts": {"ifrs-full": {
            "RevenueFromContractsWithCustomers": {"units": {currency: [fact(1688)]}},
            "ProfitLossFromOperatingActivities": {"units": {currency: [fact(195)]}},
        }}}
    paths = {}
    for cik, currency in ((1709048, "USD"), (1, "TWD")):
        path = tmp_path / f"CIK{cik:010d}.json"
        path.write_text(json.dumps(payload(currency)), encoding="utf-8")
        paths[cik] = path
    monkeypatch.setattr(api, "companyfacts_file", lambda cik, user_agent, work: (paths[int(cik)], "2026-01-01T00:00:00Z"))
    monkeypatch.setattr(api, "sec_submissions", lambda cik, user_agent: {"form": ["6-K"]})
    common = {"taxonomy": "ifrs-full", "revenue_tag": "RevenueFromContractsWithCustomers",
              "operating_income_tag": "ProfitLossFromOperatingActivities"}
    companies, _, _ = api.build_profit_companies([
        {**common, "id": "gfs", "cik": "1709048"}, {**common, "id": "twd", "cik": "1"},
    ], "fixture")
    quarter = companies[0]["quarters"][0]
    assert quarter["period_start"] == "2025-07-01" and quarter["period_end"] == "2025-09-30"
    assert quarter["fiscal_year"] is None and quarter["fiscal_period"] is None
    assert quarter["revenue"]["reported_value"] == 1688 and quarter["operating_income"]["reported_value"] == 195
    assert quarter["revenue"]["form"] == "6-K" and quarter["revenue"]["taxonomy"] == "ifrs-full"
    assert quarter["revenue"]["source_payload_sha256"] == hashlib.sha256(paths[1709048].read_bytes()).hexdigest()
    assert companies[1]["quarters"] == []


def test_db_keeps_registered_issuer_without_history_and_preserves_existing_metadata() -> None:
    registry = json.loads(
        (ROOT / "data/primary/semiconductor_entities.json").read_text(encoding="utf-8")
    )
    inputs = {
        "research_entity": [{"id": "nvidia", "name": "Existing research record"}],
        "semiconductor_registry_entity": registry["entities"],
        "audit_context": [{"generated_date": "2026-12-13"}],
    }
    result = run_financial_models(inputs)
    entities = {entity["id"]: entity for entity in result["entities"]}
    assert entities["micron"]["class"] == "public"
    coverage = {row["entity_id"]: row for row in result["audit"]["entity_coverage"]}
    assert coverage["micron"]["actual_count"] == 0
    assert entities["nvidia"] == {
        "id": "nvidia", "name": "Existing research record", "type": "issuer"
    }
    assert len(entities) == len(result["entities"])
