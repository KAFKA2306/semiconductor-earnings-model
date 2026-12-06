from pathlib import Path

from src.derive_revenue_growth import audit_growth, build_actuals, derive_persisted_growth, derive_qoq, derive_yoy


def _annual_sec_inputs():
    metric = {
        "event_id": "evt1",
        "company_id": "lam-research",
        "ticker": "LRCX",
        "accession_number": "0000707549-26-000037",
        "period_end": "2026-06-28",
        "document_type": "10-K",
        "metric": "revenue",
        "value": 120.0,
        "unit": "USD",
        "taxonomy": "us-gaap",
        "concept": "RevenueFromContractWithCustomerExcludingAssessedTax",
        "fiscal_period": "FY",
        "source_url": "https://data.sec.gov/api/xbrl/companyfacts/CIK0000707549.json",
    }
    metrics = {"status": "PASS", "issues": [], "verified_metrics_total": 1, "metrics": [metric]}
    lineage = {"status": "PASS", "issues": [], "checked_metrics_total": 1}
    payload = {
        "facts": {
            "us-gaap": {
                "RevenueFromContractWithCustomerExcludingAssessedTax": {
                    "units": {
                        "USD": [
                            {
                                "accn": "0000707549-26-000037",
                                "form": "10-K",
                                "start": "2025-06-30",
                                "end": "2026-06-28",
                                "val": 120.0,
                                "fp": "FY",
                            },
                            {
                                "accn": "0000707549-26-000037",
                                "form": "10-K",
                                "start": "2024-07-01",
                                "end": "2025-06-29",
                                "val": 100.0,
                                "fp": "FY",
                            },
                        ]
                    }
                }
            }
        }
    }
    return metrics, lineage, {metric["source_url"]: payload}


def test_same_filing_comparable_yoy_is_calculated():
    result = derive_yoy(*_annual_sec_inputs())
    assert result["status"] == "PASS"
    assert result["calculated_yoy_total"] == 1
    assert result["growth"][0]["yoy_percent"] == 20.0
    assert result["growth"][0]["prior_period_end"] == "2025-06-29"


def test_missing_comparable_persists_no_growth_value():
    metrics, lineage, payloads = _annual_sec_inputs()
    payload = next(iter(payloads.values()))
    payload["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"] = [
        payload["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"][0]
    ]
    result = derive_yoy(metrics, lineage, payloads)
    assert result["status"] == "PASS"
    assert result["calculated_yoy_total"] == 0
    assert result["growth"] == []
    assert result["not_calculated"][0]["reason"] == "NO_COMPARABLE_PRIOR_YEAR_FACT_IN_SAME_FILING"


def test_lineage_failure_fails_closed():
    metrics, lineage, payloads = _annual_sec_inputs()
    lineage["status"] = "FAIL"
    result = derive_yoy(metrics, lineage, payloads)
    assert result["status"] == "FAIL"
    assert {issue["code"] for issue in result["issues"]} >= {"VERIFIED_REVENUE_LINEAGE_NOT_PASS"}


def test_non_primary_source_fails_closed():
    metrics, lineage, payloads = _annual_sec_inputs()
    metric = metrics["metrics"][0]
    old_url = metric["source_url"]
    metric["source_url"] = "https://example.com/companyfacts.json"
    payloads[metric["source_url"]] = payloads.pop(old_url)
    result = derive_yoy(metrics, lineage, payloads)
    assert result["status"] == "FAIL"
    assert {issue["code"] for issue in result["issues"]} >= {"UNSAFE_CURRENT_METRIC"}


def test_duration_mismatch_is_not_calculated():
    metrics, lineage, payloads = _annual_sec_inputs()
    payload = next(iter(payloads.values()))
    rows = payload["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"]
    rows[1]["start"] = "2025-01-01"
    result = derive_yoy(metrics, lineage, payloads)
    assert result["status"] == "PASS"
    assert result["growth"] == []


def test_ambiguous_prior_year_values_fail_closed():
    metrics, lineage, payloads = _annual_sec_inputs()
    payload = next(iter(payloads.values()))
    rows = payload["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"]
    rows.append({
        "accn": "0000707549-26-000037",
        "form": "10-K",
        "start": "2024-07-01",
        "end": "2025-06-29",
        "val": 101.0,
        "fp": "FY",
    })
    result = derive_yoy(metrics, lineage, payloads)
    assert result["status"] == "FAIL"
    assert {issue["code"] for issue in result["issues"]} >= {"AMBIGUOUS_PRIOR_YEAR_FACT"}


def test_zero_prior_value_fails_closed():
    metrics, lineage, payloads = _annual_sec_inputs()
    payload = next(iter(payloads.values()))
    rows = payload["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"]
    rows[1]["val"] = 0
    result = derive_yoy(metrics, lineage, payloads)
    assert result["status"] == "FAIL"
    assert {issue["code"] for issue in result["issues"]} >= {"ZERO_PRIOR_VALUE"}


def _quarterly_sec_inputs():
    metric = {
        "event_id": "evt-q1",
        "company_id": "example",
        "ticker": "EX",
        "accession_number": "0000000000-26-000010",
        "period_end": "2026-06-30",
        "document_type": "10-Q",
        "metric": "revenue",
        "value": 120.0,
        "unit": "USD",
        "taxonomy": "us-gaap",
        "concept": "RevenueFromContractWithCustomerExcludingAssessedTax",
        "fiscal_period": "Q2",
        "source_url": "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000001.json",
    }
    metrics = {"status": "PASS", "issues": [], "verified_metrics_total": 1, "metrics": [metric]}
    lineage = {"status": "PASS", "issues": [], "checked_metrics_total": 1}
    payload = {
        "facts": {
            "us-gaap": {
                metric["concept"]: {
                    "units": {
                        "USD": [
                            {
                                "accn": metric["accession_number"],
                                "form": "10-Q",
                                "start": "2026-04-01",
                                "end": "2026-06-30",
                                "val": 120.0,
                                "fp": "Q2",
                            },
                            {
                                "accn": "0000000000-26-000005",
                                "form": "10-Q",
                                "start": "2026-01-01",
                                "end": "2026-03-31",
                                "val": 100.0,
                                "fp": "Q1",
                            },
                        ]
                    }
                }
            }
        }
    }
    return metrics, lineage, {metric["source_url"]: payload}


def test_comparable_standalone_quarters_calculate_qoq():
    result = derive_qoq(*_quarterly_sec_inputs())
    assert result["status"] == "PASS"
    assert result["calculated_qoq_total"] == 1
    assert result["growth"][0]["qoq_percent"] == 20.0
    assert result["growth"][0]["prior_period_end"] == "2026-03-31"


def test_non_quarter_current_fact_persists_no_qoq_value():
    metrics, lineage, payloads = _quarterly_sec_inputs()
    metric = metrics["metrics"][0]
    rows = payloads[metric["source_url"]]["facts"]["us-gaap"][metric["concept"]]["units"]["USD"]
    rows[0]["start"] = "2025-07-01"
    result = derive_qoq(metrics, lineage, payloads)
    assert result["status"] == "PASS"
    assert result["growth"] == []
    assert result["not_calculated"][0]["reason"] == "CURRENT_FACT_NOT_STANDALONE_QUARTER"


def test_missing_prior_quarter_persists_no_qoq_value():
    metrics, lineage, payloads = _quarterly_sec_inputs()
    metric = metrics["metrics"][0]
    rows = payloads[metric["source_url"]]["facts"]["us-gaap"][metric["concept"]]["units"]["USD"]
    del rows[1:]
    result = derive_qoq(metrics, lineage, payloads)
    assert result["status"] == "PASS"
    assert result["growth"] == []
    assert result["not_calculated"][0]["reason"] == "NO_COMPARABLE_PRIOR_QUARTER_FACT"


def test_ambiguous_prior_quarter_fails_closed():
    metrics, lineage, payloads = _quarterly_sec_inputs()
    metric = metrics["metrics"][0]
    rows = payloads[metric["source_url"]]["facts"]["us-gaap"][metric["concept"]]["units"]["USD"]
    rows.append({
        "accn": "0000000000-26-000006",
        "form": "10-Q",
        "start": "2026-01-01",
        "end": "2026-03-31",
        "val": 101.0,
        "fp": "Q1",
    })
    result = derive_qoq(metrics, lineage, payloads)
    assert result["status"] == "FAIL"
    assert "AMBIGUOUS_PRIOR_QUARTER_FACT" in {issue["code"] for issue in result["issues"]}


def test_qoq_zero_prior_value_fails_closed():
    metrics, lineage, payloads = _quarterly_sec_inputs()
    metric = metrics["metrics"][0]
    rows = payloads[metric["source_url"]]["facts"]["us-gaap"][metric["concept"]]["units"]["USD"]
    rows[1]["val"] = 0
    result = derive_qoq(metrics, lineage, payloads)
    assert result["status"] == "FAIL"
    assert "ZERO_PRIOR_VALUE" in {issue["code"] for issue in result["issues"]}


def test_qoq_non_primary_source_fails_closed():
    metrics, lineage, payloads = _quarterly_sec_inputs()
    metric = metrics["metrics"][0]
    old_url = metric["source_url"]
    metric["source_url"] = "https://example.com/companyfacts.json"
    payloads[metric["source_url"]] = payloads.pop(old_url)
    result = derive_qoq(metrics, lineage, payloads)
    assert result["status"] == "FAIL"
    assert "UNSAFE_CURRENT_METRIC" in {issue["code"] for issue in result["issues"]}


def _persisted_sec_inputs():
    metrics, lineage, payloads = _quarterly_sec_inputs()
    metric = metrics["metrics"][0]
    rows = payloads[metric["source_url"]]["facts"]["us-gaap"][metric["concept"]]["units"]["USD"]
    rows[0].update(fy=2026, filed="2026-07-20")
    rows[1].update(fy=2026, filed="2026-04-20")
    rows.append({
        "accn": metric["accession_number"], "form": "10-Q", "start": "2025-04-01", "end": "2025-06-30",
        "val": 80.0, "fy": 2026, "fp": "Q2", "filed": "2026-07-20",
    })
    return metrics, lineage, payloads


def test_builder_persists_multi_period_actuals_then_comparator_joins_them():
    metrics, lineage, payloads = _persisted_sec_inputs()
    actuals, issues = build_actuals(metrics, lineage, payloads)
    assert issues == []
    assert len(actuals) == 3
    manifest = {"status": "PASS", "issues": [], "actuals_total": len(actuals)}
    result = derive_persisted_growth(metrics, lineage, manifest, actuals)
    assert result["status"] == "PASS"
    values = {row["growth_type"]: row for row in result["growth"]}
    assert values["QoQ"]["qoq_percent"] == 20.0
    assert values["YoY"]["yoy_percent"] == 50.0
    assert all(row["actuals_ledger"].endswith("verified_revenue_actuals.ndjson") for row in result["growth"])


def test_missing_prior_is_explicit_not_calculated():
    metrics, lineage, payloads = _persisted_sec_inputs()
    payloads[metrics["metrics"][0]["source_url"]]["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"] = payloads[metrics["metrics"][0]["source_url"]]["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"][:1]
    actuals, issues = build_actuals(metrics, lineage, payloads)
    result = derive_persisted_growth(metrics, lineage, {"status": "PASS", "issues": [], "actuals_total": len(actuals)}, actuals)
    assert issues == [] and result["status"] == "PASS" and result["growth"] == []
    assert {row["growth_type"] for row in result["not_calculated"]} == {"QoQ", "YoY"}


def test_persisted_ambiguous_prior_quarter_fails_closed():
    metrics, lineage, payloads = _persisted_sec_inputs()
    rows = payloads[metrics["metrics"][0]["source_url"]]["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"]
    rows.append({"accn": "0000000000-26-000006", "form": "10-Q", "start": "2026-01-01", "end": "2026-03-31", "val": 101.0, "fp": "Q1"})
    actuals, issues = build_actuals(metrics, lineage, payloads)
    result = derive_persisted_growth(metrics, lineage, {"status": "PASS", "issues": [], "actuals_total": len(actuals)}, actuals)
    assert issues == []
    assert result["status"] == "FAIL"
    assert "AMBIGUOUS_PRIOR_QUARTER_ACTUAL" in {item["code"] for item in result["issues"]}


def test_non_primary_metric_source_fails_closed_before_persistence():
    metrics, lineage, payloads = _persisted_sec_inputs()
    old = metrics["metrics"][0]["source_url"]
    metrics["metrics"][0]["source_url"] = "https://example.com/companyfacts.json"
    payloads[metrics["metrics"][0]["source_url"]] = payloads.pop(old)
    actuals, issues = build_actuals(metrics, lineage, payloads)
    assert actuals == []
    assert "UNSAFE_CURRENT_METRIC" in {item["code"] for item in issues}


def test_comparator_source_contains_no_network_client():
    source = Path("src/derive_revenue_growth.py").read_text(encoding="utf-8")
    assert "urllib.request" not in source
    assert "urlopen(" not in source
    assert "requests." not in source


def _growth_audit_input():
    return {
        "schema_version": "verified-revenue-growth.v1",
        "status": "PASS",
        "issues": [],
        "calculated_yoy_total": 1,
        "growth": [
            {
                "event_id": "evt1",
                "metric": "revenue",
                "growth_type": "YoY",
                "unit": "USD",
                "taxonomy": "us-gaap",
                "concept": "RevenueFromContractWithCustomerExcludingAssessedTax",
                "document_type": "10-K",
                "accession_number": "0000707549-26-000037",
                "source_url": "https://data.sec.gov/api/xbrl/companyfacts/CIK0000707549.json",
                "current_period_start": "2025-06-30",
                "current_period_end": "2026-06-28",
                "prior_period_start": "2024-07-01",
                "prior_period_end": "2025-06-29",
                "current_value": 120.0,
                "prior_value": 100.0,
                "yoy_percent": 20.0,
            }
        ],
        "not_calculated": [],
    }


def _issue_codes(result):
    return {issue["code"] for issue in result["issues"]}


def test_valid_same_duration_yoy_passes():
    result = audit_growth(_growth_audit_input())
    assert result["status"] == "PASS"
    assert result["checked_growth_rows_total"] == 1


def test_period_end_gap_outside_year_fails_closed():
    doc = _growth_audit_input()
    doc["growth"][0]["prior_period_end"] = "2025-02-01"
    result = audit_growth(doc)
    assert result["status"] == "FAIL"
    assert "INVALID_YOY_END_GAP" in _issue_codes(result)


def test_duration_gap_over_seven_days_fails_closed():
    doc = _growth_audit_input()
    doc["growth"][0]["prior_period_start"] = "2024-08-01"
    result = audit_growth(doc)
    assert result["status"] == "FAIL"
    assert "INVALID_YOY_DURATION_GAP" in _issue_codes(result)


def test_non_primary_companyfacts_url_fails_closed():
    doc = _growth_audit_input()
    doc["growth"][0]["source_url"] = "https://example.com/companyfacts.json"
    result = audit_growth(doc)
    assert result["status"] == "FAIL"
    assert "UNSAFE_GROWTH_PROVENANCE" in _issue_codes(result)


def test_uncalculated_row_cannot_smuggle_value():
    doc = _growth_audit_input()
    doc["calculated_yoy_total"] = 0
    doc["growth"] = []
    doc["not_calculated"] = [{"event_id": "evt2", "reason": "NO_COMPARABLE", "yoy_percent": 1.0}]
    result = audit_growth(doc)
    assert result["status"] == "FAIL"
    assert "UNCALCULATED_ROW_CONTAINS_GROWTH_VALUE" in _issue_codes(result)


def test_count_mismatch_fails_closed():
    doc = _growth_audit_input()
    doc["calculated_yoy_total"] = 2
    result = audit_growth(doc)
    assert result["status"] == "FAIL"
    assert "CALCULATED_COUNT_MISMATCH" in _issue_codes(result)
