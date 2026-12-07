from __future__ import annotations

import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).parents[1]
FINANCIAL_PATH = ROOT / "site/public/api/v3/financial-database/index.json"
STAR_PATH = ROOT / "site/public/api/v3/financial-database/star-schema.json"
SQLITE_PATH = ROOT / "site/public/api/v3/financial-database/financial.db"


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_star_schema_is_lossless_for_core_fact_sets() -> None:
    financial = load(FINANCIAL_PATH)
    star = load(STAR_PATH)

    assert star["schema_version"] == "financial-star-schema.v1"
    assert star["source_schema_version"] == financial["schema_version"]
    assert star["source_content_hash"] == financial["content_hash"]
    assert star["audit"]["status"] == "PASS"

    counts = star["audit"]["counts"]
    assert counts["fact_observations"] == len(financial["observations"])
    assert counts["fact_derived_metrics"] == len(financial["derived_metrics"])
    assert counts["fact_evaluations"] == len(financial["evaluations"])
    assert counts["fact_evidence_edges"] == len(financial["evidence_edges"])


def test_star_schema_preserves_semantic_value_type_boundary() -> None:
    financial = load(FINANCIAL_PATH)
    star = load(STAR_PATH)
    expected = set(financial["catalog"]["value_types"])
    actual = {row["value_type"] for row in star["dimensions"]["dim_value_type"]}
    assert expected <= actual
    by_name = {row["value_type"]: row for row in star["dimensions"]["dim_value_type"]}
    assert by_name["actual"]["is_reported"] is True
    for name in {"company_guidance", "analyst_consensus", "internal_estimate", "scenario"}:
        assert by_name[name]["is_forward_looking"] is True
