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


def test_companyfacts_consolidated_asset_and_contract_facts_keep_scope_and_period(tmp_path, monkeypatch) -> None:
    accession = "0000000001-26-000001"
    quarter = {"start": "2026-07-01", "end": "2026-09-30", "filed": "2026-10-30",
               "form": "10-Q", "accn": accession, "fy": 2026, "fp": "Q3", "val": 7}
    instant = {key: value for key, value in quarter.items() if key != "start"}
    instant["val"] = 31
    path = tmp_path / "companyfacts.json"
    path.write_text(json.dumps({"cik": 1, "facts": {"us-gaap": {
        "DepreciationDepletionAndAmortization": {"units": {"USD": [quarter]}},
        "RevenueRemainingPerformanceObligation": {"units": {"USD": [instant]}},
    }}}), encoding="utf-8")
    monkeypatch.setattr(api, "companyfacts_file", lambda *args, **kwargs: (path, "2026-11-01T00:00:00Z"))
    monkeypatch.setattr(api, "sec_submissions", lambda *args, **kwargs: {
        "form": ["10-Q"], "filingDate": ["2026-10-30"], "reportDate": ["2026-09-30"],
        "accessionNumber": [accession], "primaryDocument": ["filing.htm"],
    })
    companies, _ = api.build_primary_companies([{
        "id": "sample", "class": "public", "cik": 1,
        "fact_tags": {"operating_cash_flow": "unused", "capital_expenditures": "unused"},
    }], "fixture", tmp_path)
    facts = {fact["kind"]: fact for fact in companies[0]["facts"]}
    assert set(facts) == {"depreciation_amortization", "remaining_performance_obligations"}
    assert facts["depreciation_amortization"]["period_start"] == "2026-07-01"
    assert facts["remaining_performance_obligations"]["period_start"] is None
    assert all(fact["source_payload_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest() for fact in facts.values())
    result = run_financial_models({"primary_entity": companies,
        "audit_context": [{"generated_date": "2026-11-01"}]})
    observations = {row["concept_id"]: row for row in result["observations"]}
    assert observations["depreciation_amortization"]["scope"] == "consolidated"
    assert observations["remaining_performance_obligations"]["scope"] == "consolidated"
    assert observations["remaining_performance_obligations"]["period_type"] == "instant"


def test_primary_filing_updates_tsm_without_labelling_twd_as_usd(tmp_path) -> None:
    empty = {"companies": [], "content_hash": "fixture"}
    resilience = tmp_path / "resilience.json"
    profit = tmp_path / "profit.json"
    for path in (resilience, profit):
        path.write_text(json.dumps(empty), encoding="utf-8")
    result = api.build_comparison(resilience, profit, api.BENCHMARK_PATH)
    company = next(row for row in result["companies"] if row["id"] == "US:TSM")
    year = company["annual_history"][0]
    assert company["latest_annual_period"] == "2025-12-31"
    assert year["revenue"]["reported_value"] == 3809054300000
    assert year["cash"]["reported_value"] == 2767856400000
    assert year["liabilities"]["reported_value"] == 2536623300000
    assert year["total_debt"]["reported_value"] == 1032987700000
    assert year["total_debt"]["unit"] == "TWD"
    assert year["total_debt"]["derivation"] == 'current_borrowings_plus_noncurrent_bonds_plus_noncurrent_borrowings'
    assert company["metrics"]["total_debt_usd"] is None
    assert year["cash"]["source_payload_sha256"] == "31f25718d864a2327225c8125ab17eb22a1aaef521f94e219551a14ca6c632cf"
    micron = [row for row in result["issue_336"]["product_demand_inputs"]
              if row["entity_id"] == "US:MU" and row["period_end"] == "2026-12-03"]
    assert len([row for row in micron if row["metric_id"] == "operating_income" and row["metric_value"] is not None]) == 4
    assert len([row for row in micron if row["metric_id"] == "post_investment_cash"
                and row["metric_value"] is None and row["null_reason"]]) == 4


def test_total_debt_accepts_combined_tag_but_not_long_term_alone(tmp_path, monkeypatch) -> None:
    accession = "0000000001-26-000001"
    annual = {"start": "2025-01-01", "end": "2025-12-31", "filed": "2026-02-01",
              "form": "10-K", "accn": accession, "fy": 2025, "fp": "FY", "val": 100}
    instant = {key: value for key, value in annual.items() if key != "start"}
    paths = {}
    for cik, debt_tag in [(1, "DebtLongtermAndShorttermCombinedAmount"), (2, "LongTermDebt")]:
        facts = {tag: {"units": {"USD": [value]}} for tag, value in [
            ("Revenues", annual), ("NetCashProvidedByUsedInOperatingActivities", annual),
            ("PaymentsToAcquirePropertyPlantAndEquipment", annual),
            ("CashAndCashEquivalentsAtCarryingValue", instant), (debt_tag, instant),
        ]}
        paths[cik] = tmp_path / f"CIK{cik}.json"
        paths[cik].write_text(json.dumps({"facts": {"us-gaap": facts}}), encoding="utf-8")
    monkeypatch.setattr(api, "companyfacts_file", lambda cik, *args, **kwargs: (paths[int(cik)], "2026-02-02T00:00:00Z"))
    companies, _ = api.build_annual_companies([
        {"id": "combined", "cik": "1", "revenue_tag": "Revenues"},
        {"id": "long-term-only", "cik": "2", "revenue_tag": "Revenues"},
    ], "fixture")
    assert companies[0]["years"][0]["total_debt"]["reported_value"] == 100
    assert companies[0]["years"][0]["debt_total_reported"]["fact_tag"] == "DebtLongtermAndShorttermCombinedAmount"
    assert companies[1]["years"][0]["total_debt"] is None


def test_reported_accounting_life_range_is_not_an_actual_or_midpoint(tmp_path) -> None:
    catalog = api.load(api.CATALOG_PATH)
    manual = api.load(api.MANUAL_PATH)
    manual["observations"] = [row for row in manual["observations"]
                              if row["id"].startswith("US:TSM:2025-12-31:")]
    result = run_financial_models({
        "research_entity": [{"id": "US:TSM", "ticker": "TSM", "cik": "1046179"}], "manual_ledger": [manual],
        "manual_catalog": [{"value_types": catalog["value_types"], "source_tiers": catalog["source_tiers"]}],
        "audit_concept": catalog["concepts"], "audit_context": [{"generated_date": "2026-12-20"}],
    })
    by_concept = {row["concept_id"]: row for row in result["observations"]}
    buildings = by_concept["buildings_useful_life_years"]
    assert buildings["value_type"] == "reported_accounting_estimate" and buildings["value"] is None
    assert (buildings["value_low"], buildings["value_high"]) == (10, 20)
    assert buildings["scope"] == "consolidated" and buildings["ai_attribution"] == "not_disclosed"
    assert buildings["entity_id"] == "US:TSM" and buildings["source_entity_id"] == "tsmc"
    assert not any(row["concept_id"] == "buildings_useful_life_years" for row in result["views"]["latest_actuals"])
    path = tmp_path / "financial.json"
    path.write_text(json.dumps({"schema_version": "financial-database.v3", "content_hash": "fixture",
        "catalog": catalog, "derived_metrics": [], "evaluations": [], **result}), encoding="utf-8")
    star = api.build_star(path)
    value_type = next(row for row in star["dimensions"]["dim_value_type"]
                      if row["value_type"] == "reported_accounting_estimate")
    assert value_type["is_reported"] is True and value_type["is_forward_looking"] is True
