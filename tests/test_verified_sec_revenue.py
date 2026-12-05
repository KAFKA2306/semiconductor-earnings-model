from src.extract_verified_sec import audit_revenue, extract_event_revenue


def event(**overrides):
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


def payload(value=18440000000, tag="RevenueFromContractWithCustomerExcludingAssessedTax"):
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
                                "frame": "CY2025",
                            }
                        ]
                    }
                }
            }
        }
    }


def test_extracts_exact_standard_us_gaap_revenue():
    metric, issues = extract_event_revenue(event(), payload())
    assert issues == []
    assert metric is not None
    assert metric["metric"] == "revenue"
    assert metric["value"] == 18440000000
    assert metric["unit"] == "USD"
    assert metric["concept"] == "RevenueFromContractWithCustomerExcludingAssessedTax"
    assert metric["accession_number"] == "0000707549-26-000037"


def test_rejects_fact_from_different_accession():
    data = payload()
    data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"][0]["accn"] = "other"
    metric, issues = extract_event_revenue(event(), data)
    assert metric is None
    assert issues[0]["code"] == "NO_VERIFIED_STANDARD_REVENUE_FACT"


def test_rejects_conflicting_standard_revenue_values():
    data = payload()
    data["facts"]["us-gaap"]["Revenues"] = {
        "units": {"USD": [{"accn": "0000707549-26-000037", "form": "10-K", "end": "2026-06-28", "val": 1}]}
    }
    metric, issues = extract_event_revenue(event(), data)
    assert metric is None
    assert issues[0]["code"] == "AMBIGUOUS_STANDARD_REVENUE_FACT"


def test_quarterly_revenue_excludes_ytd_fact_with_same_end_date():
    data = payload(100)
    facts = data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]
    facts[0].update({"form": "10-Q", "start": "2026-03-30"})
    facts.append({**facts[0], "start": "2025-12-29", "val": 300})

    metric, issues = extract_event_revenue(event(document_type="10-Q"), data)
    assert issues == []
    assert metric is not None and metric["value"] == 100


def test_annual_revenue_excludes_q4_fact_with_same_end_date():
    data = payload(100)
    facts = data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]
    facts[0]["start"] = "2025-06-30"
    facts.append({**facts[0], "start": "2026-03-30", "val": 25})

    metric, issues = extract_event_revenue(event(), data)
    assert issues == []
    assert metric is not None and metric["value"] == 100


def test_rejects_conflicting_values_within_same_reporting_duration():
    data = payload(100)
    facts = data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]
    facts[0]["start"] = "2025-06-30"
    facts.append({**facts[0], "val": 99})

    metric, issues = extract_event_revenue(event(), data)
    assert metric is None
    assert issues[0]["code"] == "AMBIGUOUS_STANDARD_REVENUE_FACT"


def test_rejects_when_only_wrong_duration_is_reported():
    data = payload(25)
    data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"][0]["start"] = "2026-03-30"

    metric, issues = extract_event_revenue(event(), data)
    assert metric is None
    assert issues[0]["code"] == "NO_MATCHING_REVENUE_DURATION"


def test_does_not_extract_from_non_annual_or_quarterly_form():
    metric, issues = extract_event_revenue(event(document_type="8-K"), payload())
    assert metric is None
    assert issues == []


def test_audit_ignores_non_fresh_events():
    result = audit_revenue([event(freshness="FAIL")], {707549: payload()})
    assert result["status"] == "PASS"
    assert result["eligible_events_total"] == 0
    assert result["verified_metrics_total"] == 0


def test_audit_fails_closed_when_companyfacts_missing():
    result = audit_revenue([event()], {})
    assert result["status"] == "FAIL"
    assert result["issues"][0]["code"] == "MISSING_COMPANYFACTS_PAYLOAD"
