from pathlib import Path

from src.derive_revenue_growth import audit_growth, build_actuals, derive_persisted_growth, derive_qoq, derive_yoy, merge_actuals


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
    metrics, lineage, payloads = _annual_sec_inputs()
    metric = metrics["metrics"][0]
    rows = payloads[metric["source_url"]]["facts"]["us-gaap"][metric["concept"]]["units"]["USD"]
    rows[0]["start"] = "20250630"
    rows[1]["end"] = "2025-W26-7"
    rows.append({**rows[1], "end": "2025-6-29"})  # not an ISO date
    result = derive_yoy(metrics, lineage, payloads)
    assert result["status"] == "PASS"
    assert result["calculated_yoy_total"] == 1
    assert result["growth"][0]["yoy_percent"] == 20.0
    assert result["growth"][0]["prior_period_end"] == "2025-W26-7"


def test_duration_mismatch_is_not_calculated():
    metrics, lineage, payloads = _annual_sec_inputs()
    payload = next(iter(payloads.values()))
    rows = payload["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"]
    rows[1]["start"] = "2025-01-01"
    result = derive_yoy(metrics, lineage, payloads)
    assert result["status"] == "PASS"
    assert result["growth"] == []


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


def test_actual_merge_preserves_history_and_rejects_conflicts():
    base = {
        "company_id": "teradyne", "concept": "Revenues", "accession_number": "0001",
        "period_start": "2025-01-01", "period_end": "2025-12-31", "unit": "USD", "value": 10,
    }
    merged, issues = merge_actuals([base], [base, {**base, "value": 11}])
    assert merged == [base]
    assert [issue["code"] for issue in issues] == ["ACTUAL_CONFLICTING_VALUES"]


def test_actual_merge_keeps_unrelated_historical_rows():
    old = {"company_id": "legacy", "concept": "Revenues", "accession_number": "0001",
           "period_start": "2020-01-01", "period_end": "2020-12-31", "unit": "USD", "value": 10}
    new = {"company_id": "teradyne", "concept": "Revenues", "accession_number": "0002",
           "period_start": "2025-01-01", "period_end": "2025-12-31", "unit": "USD", "value": 20}
    merged, issues = merge_actuals([old], [new])
    assert issues == []
    assert {row["company_id"] for row in merged} == {"legacy", "teradyne"}


def test_missing_prior_is_explicit_not_calculated():
    metrics, lineage, payloads = _persisted_sec_inputs()
    payloads[metrics["metrics"][0]["source_url"]]["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"] = payloads[metrics["metrics"][0]["source_url"]]["facts"]["us-gaap"][metrics["metrics"][0]["concept"]]["units"]["USD"][:1]
    actuals, issues = build_actuals(metrics, lineage, payloads)
    result = derive_persisted_growth(metrics, lineage, {"status": "PASS", "issues": [], "actuals_total": len(actuals)}, actuals)
    assert issues == [] and result["status"] == "PASS" and result["growth"] == []
    assert {row["growth_type"] for row in result["not_calculated"]} == {"QoQ", "YoY"}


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


def test_uncalculated_row_cannot_smuggle_value():
    doc = _growth_audit_input()
    doc["calculated_yoy_total"] = 0
    doc["growth"] = []
    doc["not_calculated"] = [{"event_id": "evt2", "reason": "NO_COMPARABLE", "yoy_percent": 1.0}]
    result = audit_growth(doc)
    assert result["status"] == "FAIL"
    assert "UNCALCULATED_ROW_CONTAINS_GROWTH_VALUE" in _issue_codes(result)
