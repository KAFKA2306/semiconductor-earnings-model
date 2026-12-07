from __future__ import annotations

import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).parents[1]
JSON_PATH = ROOT / "site/public/api/v3/financial-database/index.json"
SQLITE_PATH = ROOT / "site/public/api/v3/financial-database/financial.db"


def load() -> dict:
    return json.loads(JSON_PATH.read_text(encoding="utf-8"))


def test_observations_are_traceable_unique_and_semantically_typed() -> None:
    payload = load()
    observations = payload["observations"]
    ids = [row["id"] for row in observations]
    assert len(ids) == len(set(ids))
    allowed_types = set(payload["catalog"]["value_types"])
    allowed_tiers = set(payload["catalog"]["source_tiers"])
    entity_ids = {row["id"] for row in payload["entities"]}
    assert all(row["entity_id"] in entity_ids for row in observations)
    assert all(row["value_type"] in allowed_types for row in observations)
    assert all(row["source_tier"] in allowed_tiers for row in observations)
    assert all(str(row["source_url"]).startswith("https://") for row in observations)
    assert all(row["period_type"] in {"annual", "quarter", "duration", "instant", "point_in_time", "unknown"} for row in observations)
    assert all(
        row["value_type"] in {"actual", "company_guidance"}
        for row in observations
        if row["source_tier"] == "primary_regulatory"
    )
    assert all(
        row["source_tier"] in {"primary_regulatory", "primary_company"}
        for row in observations
        if row["value_type"] == "company_guidance"
    )


def test_fact_estimate_guidance_and_market_classes_remain_separate() -> None:
    payload = load()
    value_types = payload["catalog"]["value_types"]
    assert value_types == [
        "actual",
        "company_guidance",
        "analyst_consensus",
        "internal_estimate",
        "scenario",
        "market_observation",
    ]
    comparisons = set(payload["catalog"]["comparison_types"])
    assert {"yoy", "qoq", "vs_company_guidance", "vs_analyst_consensus", "vs_prior_estimate"} <= comparisons
    recipes = {item["id"] for item in payload["views"]["recipes"]}
    assert {"latest_company_snapshot", "earnings_comparison", "capex_roi_review", "semiconductor_cycle_review", "downside_resilience"} <= recipes
