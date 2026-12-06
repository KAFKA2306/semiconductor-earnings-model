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


    def test_event_older_than_24_hours_is_skipped_without_fetch_requirement(self):
        stale = capex_event(published_at=(CAPEX_NOW - timedelta(hours=24, microseconds=1)).isoformat())
        result = sec.audit_capex([stale], {}, CAPEX_NOW)
        assert result["status"] == "PASS"
        assert result["eligible_events_total"] == 0
        assert result["stale_events_skipped_total"] == 1
        assert result["metrics"] == []


    def test_exact_24_hour_boundary_is_live(self):
        boundary = capex_event(published_at=(CAPEX_NOW - timedelta(hours=24)).isoformat())
        result = sec.audit_capex([boundary], {1234: capex_payload([quarterly_fact()])}, CAPEX_NOW)
        assert result["status"] == "PASS"
        assert result["verified_metrics_total"] == 1


    def test_future_event_fails_closed(self):
        future = capex_event(published_at=(CAPEX_NOW + timedelta(seconds=1)).isoformat())
        result = sec.audit_capex([future], {}, CAPEX_NOW)
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"FUTURE_PUBLISHED_AT"}


    def test_missing_standard_concept_fails_closed(self):
        result = sec.audit_capex([capex_event()], {1234: {"facts": {"us-gaap": {}}}}, CAPEX_NOW)
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"NO_STANDARD_CAPEX_CONCEPT"}


    def test_different_duration_contexts_are_ambiguous_even_if_value_matches(self):
        result = sec.audit_capex(
            [capex_event()],
            {1234: capex_payload([quarterly_fact(), quarterly_fact(start="2026-04-01")])},
            CAPEX_NOW,
        )
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"AMBIGUOUS_STANDARD_CAPEX_FACT"}


    def test_wrong_accession_is_not_accepted(self):
        result = sec.audit_capex([capex_event()], {1234: capex_payload([quarterly_fact(accn="other")])}, CAPEX_NOW)
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"NO_VERIFIED_STANDARD_CAPEX_FACT"}


    def test_timezone_less_published_at_fails_closed(self):
        result = sec.audit_capex([capex_event(published_at="2026-08-09T14:00:00")], {}, CAPEX_NOW)
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"INVALID_PUBLISHED_AT"}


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


    def test_event_older_than_24_hours_is_skipped(self):
        stale = fcf_event(published_at=(FCF_NOW - timedelta(hours=24, microseconds=1)).isoformat())
        result = sec.audit_fcf([stale], {}, FCF_NOW)
        assert result["status"] == "PASS"
        assert result["eligible_events_total"] == 0
        assert result["stale_events_skipped_total"] == 1
        assert result["metrics"] == []


    def test_exact_24_hour_boundary_is_live(self):
        boundary = fcf_event(published_at=(FCF_NOW - timedelta(hours=24)).isoformat())
        result = sec.audit_fcf([boundary], {1234: fcf_payload([quarterly_fact(500)], [quarterly_fact(125)])}, FCF_NOW)
        assert result["status"] == "PASS"
        assert result["verified_metrics_total"] == 1


    def test_future_event_fails_closed(self):
        future = fcf_event(published_at=(FCF_NOW + timedelta(seconds=1)).isoformat())
        result = sec.audit_fcf([future], {}, FCF_NOW)
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"FUTURE_PUBLISHED_AT"}


    def test_missing_ocf_concept_fails_closed(self):
        result = sec.audit_fcf([fcf_event()], {1234: fcf_payload(None, [quarterly_fact(125)])}, FCF_NOW)
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"NO_STANDARD_FCF_INPUT_CONCEPT"}


    def test_missing_capex_fact_fails_closed(self):
        result = sec.audit_fcf([fcf_event()], {1234: fcf_payload([quarterly_fact(500)], [])}, FCF_NOW)
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"NO_VERIFIED_FCF_INPUT_FACT"}


    def test_mismatched_periods_fail_closed(self):
        result = sec.audit_fcf(
            [fcf_event()],
            {1234: fcf_payload([quarterly_fact(500)], [quarterly_fact(125, start="2026-04-01")])},
            FCF_NOW,
        )
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"FCF_INPUT_PERIOD_MISMATCH"}


    def test_ambiguous_ocf_duration_fails_closed(self):
        result = sec.audit_fcf(
            [fcf_event()],
            {1234: fcf_payload([quarterly_fact(500), quarterly_fact(500, start="2026-04-01")], [quarterly_fact(125)])},
            FCF_NOW,
        )
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"AMBIGUOUS_FCF_INPUT_FACT"}


    def test_wrong_accession_is_not_accepted(self):
        result = sec.audit_fcf(
            [fcf_event()],
            {1234: fcf_payload([quarterly_fact(500, accn="other")], [quarterly_fact(125)])},
            FCF_NOW,
        )
        assert result["status"] == "FAIL"
        assert "NO_VERIFIED_FCF_INPUT_FACT" in {i["code"] for i in result["issues"]}


    def test_timezone_less_published_at_fails_closed(self):
        result = sec.audit_fcf([fcf_event(published_at="2026-08-09T17:00:00")], {}, FCF_NOW)
        assert result["status"] == "FAIL"
        assert {i["code"] for i in result["issues"]} == {"INVALID_PUBLISHED_AT"}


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


    def test_rejects_missing_standard_concept(self):
        metric, issues = sec.extract_event_inventory(annual_event(), {"facts": {"us-gaap": {}}})
        assert metric is None
        assert issues[0]["code"] == "NO_STANDARD_INVENTORY_CONCEPT"


    def test_rejects_conflicting_values_for_same_period(self):
        data = inventory_payload()
        data["facts"]["us-gaap"][sec.INVENTORY_CONCEPT]["units"]["USD"].append(
            {
                "accn": "0000707549-26-000037",
                "form": "10-K",
                "end": "2026-06-28",
                "val": 1,
            }
        )
        metric, issues = sec.extract_event_inventory(annual_event(), data)
        assert metric is None
        assert issues[0]["code"] == "AMBIGUOUS_STANDARD_INVENTORY_FACT"


    def test_does_not_extract_from_non_annual_or_quarterly_form(self):
        metric, issues = sec.extract_event_inventory(annual_event(document_type="8-K"), inventory_payload())
        assert metric is None
        assert issues == []


    def test_audit_ignores_non_fresh_events(self):
        result = sec.audit_inventory([annual_event(freshness="FAIL")], {707549: inventory_payload()})
        assert result["status"] == "PASS"
        assert result["eligible_events_total"] == 0
        assert result["verified_metrics_total"] == 0


    def test_audit_fails_closed_when_companyfacts_missing(self):
        result = sec.audit_inventory([annual_event()], {})
        assert result["status"] == "FAIL"
        assert result["issues"][0]["code"] == "MISSING_COMPANYFACTS_PAYLOAD"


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


    def test_rejects_conflicting_standard_revenue_values(self):
        data = revenue_payload()
        data["facts"]["us-gaap"]["Revenues"] = {
            "units": {"USD": [{"accn": "0000707549-26-000037", "form": "10-K", "end": "2026-06-28", "val": 1}]}
        }
        metric, issues = sec.extract_event_revenue(annual_event(), data)
        assert metric is None
        assert issues[0]["code"] == "AMBIGUOUS_STANDARD_REVENUE_FACT"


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


    def test_rejects_conflicting_values_within_same_reporting_duration(self):
        data = revenue_payload(100)
        facts = data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]
        facts[0]["start"] = "2025-06-30"
        facts.append({**facts[0], "val": 99})

        metric, issues = sec.extract_event_revenue(annual_event(), data)
        assert metric is None
        assert issues[0]["code"] == "AMBIGUOUS_STANDARD_REVENUE_FACT"


    def test_rejects_when_only_wrong_duration_is_reported(self):
        data = revenue_payload(25)
        data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"][0]["start"] = "2026-03-30"

        metric, issues = sec.extract_event_revenue(annual_event(), data)
        assert metric is None
        assert issues[0]["code"] == "NO_MATCHING_REVENUE_DURATION"


    def test_does_not_extract_from_non_annual_or_quarterly_form(self):
        metric, issues = sec.extract_event_revenue(annual_event(document_type="8-K"), revenue_payload())
        assert metric is None
        assert issues == []


    def test_audit_ignores_non_fresh_events(self):
        result = sec.audit_revenue([annual_event(freshness="FAIL")], {707549: revenue_payload()})
        assert result["status"] == "PASS"
        assert result["eligible_events_total"] == 0
        assert result["verified_metrics_total"] == 0


    def test_audit_fails_closed_when_companyfacts_missing(self):
        result = sec.audit_revenue([annual_event()], {})
        assert result["status"] == "FAIL"
        assert result["issues"][0]["code"] == "MISSING_COMPANYFACTS_PAYLOAD"
