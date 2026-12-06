import importlib.util
from pathlib import Path


ROOT = Path(__file__).parents[1]
MODULE_PATH = ROOT / "src/build_semiconductor_resilience_api.py"
spec = importlib.util.spec_from_file_location("resilience_builder", MODULE_PATH)
module = importlib.util.module_from_spec(spec)
assert spec.loader
spec.loader.exec_module(module)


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
