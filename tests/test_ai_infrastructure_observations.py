import json
from pathlib import Path

import pytest

from src.collect_ai_infrastructure_sec import CONCEPT, CONCEPT_ID, quarterly_capex, validate_comparability


REQUIRED = {"id", "entity", "concept_id", "value_type", "value", "unit", "period_end", "as_of", "source_tier", "source_url"}


def manual_rows():
    path = Path(__file__).resolve().parents[1] / "data" / "financial_db" / "ai_infrastructure_observations.json"
    return json.loads(path.read_text(encoding="utf-8"))["observations"]


def test_sec_cumulative_cash_ppe_is_reconstructed_into_quarters_with_lineage():
    def fact(fp, end, val, filed, form):
        return {
            "start": "2025-01-01",
            "end": end,
            "val": val,
            "accn": f"0000000000-25-{len(end):06d}",
            "filed": filed,
            "form": form,
            "fy": 2025,
            "fp": fp,
        }

    payload = {
        "facts": {
            "us-gaap": {
                CONCEPT: {
                    "units": {
                        "USD": [
                            fact("Q1", "2025-03-31", 100, "2025-04-30", "10-Q"),
                            fact("Q2", "2025-06-30", 250, "2025-07-30", "10-Q"),
                            fact("Q3", "2025-09-30", 400, "2025-10-30", "10-Q"),
                            fact("FY", "2025-12-31", 600, "2026-02-15", "10-K"),
                        ]
                    }
                }
            }
        }
    }
    rows = quarterly_capex(payload, "TEST", "Test Corp", 123, "a" * 64)
    assert [row["value"] for row in rows] == [100, 150, 150, 200]
    assert [row["fiscal_period"] for row in rows] == ["Q1", "Q2", "Q3", "Q4"]
    assert rows[1]["formula"] == "Q2 year-to-date - Q1 year-to-date"
    assert len(rows[1]["source_facts"]) == 2
    assert rows[-1]["source_tier"] == "primary_regulatory"
    assert all(row["concept_id"] == CONCEPT_ID for row in rows)
    assert all("cash paid" in row["definition"].lower() for row in rows)


def test_cash_ppe_cannot_be_labeled_total_capex():
    invalid = [{
        "id": "bad",
        "concept_id": "capital_expenditures",
        "sec_concept": CONCEPT,
        "source_tier": "primary_regulatory",
    }]
    with pytest.raises(ValueError, match="cash PP&E"):
        validate_comparability(invalid)
