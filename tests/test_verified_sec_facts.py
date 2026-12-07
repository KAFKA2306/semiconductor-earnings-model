from datetime import datetime, timedelta, timezone


from src import extract_verified_sec as sec


def quarterly_event(published_at, /, **overrides):
    row = {
        "event_id": "evt",
        "company_id": "example",
        "ticker": "EX",
        "cik": 1234,
        "accession_number": "0000001234-26-000001",
        "report_date": "2026-06-30",
        "document_type": "10-Q",
        "source_adapter": "sec_edgar",
        "freshness": "PASS",
        "published_at": published_at,
    }
    row.update(overrides)
    return row


def annual_event(**overrides):
    base = {
        "event_id": "evt1",
        "company_id": "lam-research",
        "ticker": "LRCX",
        "cik": 707549,
        "accession_number": "0000707549-26-000037",
        "report_date": "2026-06-28",
        "document_type": "10-K",
        "source_adapter": "sec_edgar",
        "freshness": "PASS",
    }
    base.update(overrides)
    return base


def quarterly_fact(value=125000000, /, **overrides):
    row = {
        "accn": "0000001234-26-000001",
        "form": "10-Q",
        "start": "2026-01-01",
        "end": "2026-06-30",
        "val": value,
        "filed": "2026-08-09",
        "fy": 2026,
        "fp": "Q2",
    }
    row.update(overrides)
    return row


def annual_payload(tag, value, frame):
    return {
        "facts": {
            "us-gaap": {
                tag: {
                    "units": {
                        "USD": [
                            {
                                "accn": "0000707549-26-000037",
                                "form": "10-K",
                                "end": "2026-06-28",
                                "val": value,
                                "fy": 2026,
                                "fp": "FY",
                                "filed": "2026-08-07",
                                "frame": frame,
                            }
                        ]
                    }
                }
            }
        }
    }


CAPEX_NOW = datetime(2026, 8, 9, 15, 0, tzinfo=timezone.utc)


def capex_event(**overrides):
    return quarterly_event("2026-08-09T14:00:00Z", **overrides)


def capex_payload(facts):
    return {
        "facts": {
            "us-gaap": {
                sec.CAPEX_CONCEPT: {"units": {"USD": facts}}
            }
        }
    }


class TestCapex:
    def test_exact_standard_capex_fact_is_persisted(self):
        result = sec.audit_capex([capex_event()], {1234: capex_payload([quarterly_fact()])}, CAPEX_NOW)
        assert result["status"] == "PASS"
        assert result["verified_metrics_total"] == 1
        metric = result["metrics"][0]
        assert metric["metric"] == "capital_expenditures"
        assert metric["concept"] == "PaymentsToAcquirePropertyPlantAndEquipment"
        assert metric["period_start"] == "2026-01-01"
        assert metric["period_end"] == "2026-06-30"
        assert metric["duration_days"] == 181
        assert metric["value"] == 125000000


    def test_different_duration_contexts_are_ambiguous_even_if_value_matches(self):
        result = sec.audit_capex(
            [capex_event()],
            {1234: capex_payload([quarterly_fact(), quarterly_fact(start="2026-04-01")])},
            CAPEX_NOW,
        )
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"AMBIGUOUS_STANDARD_CAPEX_FACT"}


FCF_NOW = datetime(2026, 8, 9, 18, 0, tzinfo=timezone.utc)


def fcf_event(**overrides):
    return quarterly_event("2026-08-09T17:00:00Z", **overrides)


def fcf_payload(ocf_facts=None, capex_facts=None):
    gaap = {}
    if ocf_facts is not None:
        gaap[sec.OCF_CONCEPT] = {"units": {"USD": ocf_facts}}
    if capex_facts is not None:
        gaap[sec.CAPEX_CONCEPT] = {"units": {"USD": capex_facts}}
    return {"facts": {"us-gaap": gaap}}


class TestFcf:
    def test_exact_inputs_are_derived_and_explicitly_non_gaap(self):
        result = sec.audit_fcf([fcf_event()], {1234: fcf_payload([quarterly_fact(500)], [quarterly_fact(125)])}, FCF_NOW)
        assert result["status"] == "PASS"
        assert result["verified_metrics_total"] == 1
        metric = result["metrics"][0]
        assert metric["value"] == 375
        assert metric["accounting_basis"] == "derived-non-gaap"
        assert metric["inputs"]["operating_cash_flow"]["concept"] == sec.OCF_CONCEPT
        assert metric["inputs"]["capital_expenditures"]["concept"] == sec.CAPEX_CONCEPT


    def test_mismatched_periods_fail_closed(self):
        result = sec.audit_fcf(
            [fcf_event()],
            {1234: fcf_payload([quarterly_fact(500)], [quarterly_fact(125, start="2026-04-01")])},
            FCF_NOW,
        )
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"FCF_INPUT_PERIOD_MISMATCH"}


def inventory_payload(value=4100000000):
    return annual_payload(sec.INVENTORY_CONCEPT, value, "CY2026Q2I")


class TestInventory:
    def test_extracts_exact_standard_us_gaap_inventory(self):
        metric, issues = sec.extract_event_inventory(annual_event(), inventory_payload())
        assert issues == []
        assert metric is not None
        assert metric["metric"] == "inventory_net"
        assert metric["value"] == 4100000000
        assert metric["unit"] == "USD"
        assert metric["concept"] == sec.INVENTORY_CONCEPT
        assert metric["accession_number"] == "0000707549-26-000037"


    def test_rejects_fact_from_different_accession(self):
        data = inventory_payload()
        data["facts"]["us-gaap"][sec.INVENTORY_CONCEPT]["units"]["USD"][0]["accn"] = "other"
        metric, issues = sec.extract_event_inventory(annual_event(), data)
        assert metric is None
        assert issues[0]["code"] == "NO_VERIFIED_STANDARD_INVENTORY_FACT"


def revenue_payload(value=18440000000, tag="RevenueFromContractWithCustomerExcludingAssessedTax"):
    return annual_payload(tag, value, "CY2025")


class TestRevenue:
    def test_extracts_exact_standard_us_gaap_revenue(self):
        metric, issues = sec.extract_event_revenue(annual_event(), revenue_payload())
        assert issues == []
        assert metric is not None
        assert metric["metric"] == "revenue"
        assert metric["value"] == 18440000000
        assert metric["unit"] == "USD"
        assert metric["concept"] == "RevenueFromContractWithCustomerExcludingAssessedTax"
        assert metric["accession_number"] == "0000707549-26-000037"


    def test_rejects_fact_from_different_accession(self):
        data = revenue_payload()
        data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"][0]["accn"] = "other"
        metric, issues = sec.extract_event_revenue(annual_event(), data)
        assert metric is None
        assert issues[0]["code"] == "NO_VERIFIED_STANDARD_REVENUE_FACT"


    def test_quarterly_revenue_excludes_ytd_fact_with_same_end_date(self):
        data = revenue_payload(100)
        facts = data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]
        facts[0].update({"form": "10-Q", "start": "2026-03-30"})
        facts.append({**facts[0], "start": "2025-12-29", "val": 300})

        metric, issues = sec.extract_event_revenue(annual_event(document_type="10-Q"), data)
        assert issues == []
        assert metric is not None and metric["value"] == 100


    def test_annual_revenue_excludes_q4_fact_with_same_end_date(self):
        data = revenue_payload(100)
        facts = data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]
        facts[0]["start"] = "2025-06-30"
        facts.append({**facts[0], "start": "2026-03-30", "val": 25})

        metric, issues = sec.extract_event_revenue(annual_event(), data)
        assert issues == []
        assert metric is not None and metric["value"] == 100
