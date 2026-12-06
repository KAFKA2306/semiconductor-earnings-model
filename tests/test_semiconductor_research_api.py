import json
from pathlib import Path

from src import build_semiconductor_resilience_api as module


ROOT = Path(__file__).parents[1]
API_PATH = ROOT / "site/public/api/v2/semiconductor-research/index.json"


def load_api() -> dict:
    return json.loads(API_PATH.read_text(encoding="utf-8"))


def test_research_api_integrates_facts_metrics_evaluations_and_peers():
    api = load_api()
    assert api["schema_version"] == "semiconductor-research-workbench.v2"
    assert api["content_hash"]
    assert api["summary"]["company_count"] >= 12
    assert api["summary"]["reported_fact_count"] >= 250
    assert api["summary"]["derived_metric_count"] >= 180
    assert api["summary"]["evaluation_count"] >= 72
    assert api["summary"]["evidence_edge_count"] >= 100
    assert api["summary"]["benchmark_platform_count"] >= 12

    companies = api["companies"]
    assert len(companies) == api["summary"]["company_count"]
    assert all(company["latest_annual_period"] >= "2024-01-01" for company in companies)
    assert all(len(company["evaluations"]) == 6 for company in companies)
    assert all(len(company["peer_context"]) >= 10 for company in companies)
    assert all(company["metrics"]["data_completeness"] >= 0.0 for company in companies)
    assert all(company["classification"] in {"resilient", "watch", "vulnerable", "incomplete"} for company in companies)
    assert all(
        next(item for item in company["evaluations"] if item["rule_id"] == "minimum_two_year_runway")["result"] == "pass"
        for company in companies
        if company["metrics"]["severe_runway_band"] == "self_funding"
    )


def test_normalized_database_is_traceable_and_has_unique_ids():
    api = load_api()
    database = api["database"]
    for collection_name in ("entities", "reported_facts", "derived_metrics", "evaluations"):
        identifiers = [record["id"] for record in database[collection_name]]
        assert len(identifiers) == len(set(identifiers)), collection_name
    assert len(database["entities"]) == api["summary"]["company_count"]
    assert all(fact["source_url"].startswith("https://www.sec.gov/") for fact in database["reported_facts"])
    relationships = {edge["relationship"] for edge in database["evidence_edges"]}
    assert {"derived_from", "uses_metric"} <= relationships


def test_ontology_and_benchmark_expose_current_and_missing_capabilities():
    api = load_api()
    ontology = api["ontology"]
    benchmark = api["benchmark"]
    entity_types = {item["id"] for item in ontology["entity_types"]}
    relationship_types = {item["id"] for item in ontology["relationship_types"]}
    unsupported = {item["id"] for item in ontology["unsupported_but_modeled_entity_types"]}
    assert {"reported_fact", "normalized_concept", "derived_metric", "evaluation", "evidence"} <= entity_types
    assert {"maps_to", "derived_from", "uses_metric", "supported_by"} <= relationship_types
    assert {"analyst_estimate", "guidance_revision", "earnings_surprise", "transcript_statement"} <= unsupported
    assert len(benchmark["platforms"]) >= 12
    assert len(benchmark["implementation_target"]["implemented"]) >= 8
    assert len(benchmark["implementation_target"]["remaining"]) >= 5
    assert all(platform["sources"] and all(source.startswith("https://") for source in platform["sources"]) for platform in benchmark["platforms"])



def load_primary_api() -> dict:
    return json.loads((ROOT / "site/public/api/v1/index.json").read_text(encoding="utf-8"))


class TestPrimaryFacts:
    def test_api_keeps_reported_values_and_source_provenance(self):
        api = load_primary_api()
        assert len(api["content_hash"]) == 64
        facts = [fact for company in api["companies"] for fact in company["facts"]]
        assert facts
        assert all(isinstance(fact["reported_value"], int) for fact in facts)
        assert all(fact["source_kind"] == "SEC EDGAR Companyfacts / 10-Q" for fact in facts)
        assert all(fact["source_api_url"].startswith("https://data.sec.gov/") for fact in facts)
        assert all("value_usd_billions" not in fact for fact in facts)


    def test_space_x_is_visible_without_estimation(self):
        spacex = next(company for company in load_primary_api()["companies"] if company["id"] == "spacex")
        assert spacex["class"] == "public"
        assert all(filing["form"] != "10-Q" for filing in spacex["recent_filings"])
        assert spacex["quantitative_status"] == "public_no_10q_facts_yet"
        assert spacex["facts"] == []



def load_profit_api() -> dict:
    return json.loads((ROOT / "site/public/api/v1/semiconductor-profit/index.json").read_text(encoding="utf-8"))


class TestQuarterlyProfit:
    def test_profit_api_is_direct_and_keeps_five_year_history(self):
        api = load_profit_api()
        assert api["schema_version"] == "semiconductor-profit-api.v1"
        assert api["target"]["id"] == "sox"
        companies = [company for company in api["companies"] if company["quarters"]]
        assert len(companies) >= 10
        assert min(len(company["quarters"]) for company in companies) >= 19
        assert all(
            len(company["quarters"]) <= 20
            and company["quarters"] == sorted(company["quarters"], key=lambda quarter: quarter["period_end"], reverse=True)
            and all(
                quarter["revenue"]["period_start"] == quarter["operating_income"]["period_start"]
                and quarter["revenue"]["period_end"] == quarter["operating_income"]["period_end"]
                for quarter in company["quarters"]
            )
            for company in companies
        )
        assert all(
            isinstance(fact["reported_value"], int)
            and fact["source_kind"] == "SEC EDGAR Companyfacts / 10-Q"
            and fact["source_api_url"].startswith("https://data.sec.gov/")
            and "value_usd_billions" not in fact
            for company in companies
            for fact in company["facts"]
        )


    def test_ambiguous_common_period_is_preserved_without_aggregation(self):
        api = load_profit_api()
        assert api["cohort"]["status"] == "ambiguous"
        assert api["cohort"]["company_ids"] == []



def test_scenario_result_preserves_formula_and_runway_bands():
    self_funding = module.scenario_result(1_000, 1_000, 400, module.SCENARIOS[0])
    assert self_funding["stressed_free_cash_flow_usd"] == 360
    assert self_funding["annual_cash_burn_usd"] == 0
    assert self_funding["liquid_reserve_runway_years"] is None
    assert self_funding["runway_band"] == "self_funding"

    burn = module.scenario_result(1_000, 500, 900, module.SCENARIOS[1])
    assert burn["stressed_operating_cash_flow_usd"] == 200
    assert burn["stressed_capital_expenditures_usd"] == 585
    assert burn["annual_cash_burn_usd"] == 385
    assert burn["liquid_reserve_runway_years"] == 2.6
    assert burn["runway_band"] == "two_to_five_years"


def test_choose_tag_rows_prefers_declared_priority_and_latest_filing():
    facts = {
        "Preferred": {
            "units": {
                "USD": [
                    {"form": "10-K", "start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-01", "accn": "a", "val": 10},
                    {"form": "10-K", "start": "2024-01-01", "end": "2024-12-31", "filed": "2025-03-01", "accn": "b", "val": 11},
                ]
            }
        },
        "Fallback": {
            "units": {
                "USD": [
                    {"form": "10-K", "start": "2024-01-01", "end": "2024-12-31", "filed": "2025-04-01", "accn": "c", "val": 12},
                ]
            }
        },
    }
    tag, rows = module.choose_tag_rows(facts, ("Preferred", "Fallback"), annual=True)
    assert tag == "Preferred"
    assert rows[("2024-01-01", "2024-12-31")]["val"] == 11


def instant(value, end, filed, accession):
    return {"form": "10-K", "end": end, "filed": filed, "accn": accession, "val": value}


def annual(value, start, end, filed, accession):
    return {"form": "10-K", "start": start, "end": end, "filed": filed, "accn": accession, "val": value}


def test_newer_fallback_tag_beats_stale_preferred_tag():
    facts = {
        "Preferred": {"units": {"USD": [instant(10, "2012-01-29", "2012-03-01", "old")]}},
        "Fallback": {"units": {"USD": [
            instant(20, "2024-01-28", "2024-03-01", "new-1"),
            instant(30, "2025-01-26", "2025-03-01", "new-2"),
        ]}},
    }
    tag, rows = module.choose_tag_rows(facts, ("Preferred", "Fallback"), annual=False, prefer_recency=True)
    assert tag == "Fallback"
    assert max(rows) == "2025-01-26"


def test_declared_priority_breaks_equal_recency_and_history_ties():
    facts = {
        "Preferred": {"units": {"USD": [instant(10, "2025-01-26", "2025-03-01", "a")]}},
        "Fallback": {"units": {"USD": [instant(20, "2025-01-26", "2025-03-02", "b")]}},
    }
    tag, rows = module.choose_tag_rows(facts, ("Preferred", "Fallback"), annual=False, prefer_recency=True)
    assert tag == "Preferred"
    assert rows["2025-01-26"]["val"] == 10


def test_legacy_revenues_request_expands_to_newer_standard_revenue_tag():
    facts = {
        "Revenues": {"units": {"USD": [annual(10, "2011-01-31", "2012-01-29", "2012-03-01", "old")]}},
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
            annual(20, "2024-01-29", "2025-01-26", "2025-03-01", "new")
        ]}},
    }
    tag, rows = module.choose_tag_rows(facts, ("Revenues",), annual=True, prefer_recency=True)
    assert tag == "RevenueFromContractWithCustomerExcludingAssessedTax"
    assert max(period[1] for period in rows) == "2025-01-26"


def test_property_plant_equipment_request_expands_to_productive_assets():
    facts = {
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
            annual(10, "2011-01-31", "2012-01-29", "2012-03-01", "old")
        ]}},
        "PaymentsToAcquireProductiveAssets": {"units": {"USD": [
            annual(20, "2024-01-29", "2025-01-26", "2025-03-01", "new-1"),
            annual(30, "2025-01-27", "2026-01-25", "2026-03-01", "new-2"),
        ]}},
    }
    tag, rows = module.choose_tag_rows(
        facts,
        ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsForAdditionsToPropertyPlantAndEquipment"),
        annual=True, prefer_recency=True,
    )
    assert tag == "PaymentsToAcquireProductiveAssets"
    assert max(period[1] for period in rows) == "2026-01-25"
