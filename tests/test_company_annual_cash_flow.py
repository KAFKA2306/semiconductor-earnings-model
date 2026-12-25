import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def observation(entity, concept, value, hashed=True, start="2025-01-01", end="2025-12-31"):
    return {"entity_id": entity, "concept_id": concept, "value": value, "value_type": "actual",
            "period_start": start, "period_end": end, "unit": "USD", "scope": "consolidated",
            "source_url": "https://example.test/filing", "source_payload_sha256": "a" * 64 if hashed else None}


def test_verdict_needs_a_full_year_and_both_source_hashes(tmp_path: Path) -> None:
    observations = []
    for entity, hashed in (("short", True), ("unhashed", False)):
        observations += [observation(entity, "operating_cash_flow", 1e6, hashed),
                         observation(entity, "capital_expenditures", -3e6)]
    observations += [observation("quarter", concept, 1e6, end="2025-03-31")
                     for concept in ("operating_cash_flow", "capital_expenditures")]
    source = tmp_path / "database.json"
    source.write_text(json.dumps({
        "generated_at": "2026-01-31T00:00:00Z",
        "entities": [{"id": name, "name": name} for name in ("short", "unhashed", "quarter")],
        "observations": observations,
    }), encoding="utf-8")
    output = tmp_path / "rows.json"
    variables = {"annual_cash_flow_input": source.as_posix(), "annual_cash_flow_export": output.as_posix()}
    subprocess.run(
        ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "build", "--profiles-dir", ".",
         "--select", "mart_company_annual_cash_flow", "--target-path", str(tmp_path / "target"),
         "--vars", json.dumps(variables)],
        cwd=ROOT / "dbt", check=True,
        env={**os.environ, "SEMICON_DBT_DATABASE": str(tmp_path / "test.duckdb")},
    )
    rows = {row["entity_id"]: row for row in json.loads(output.read_text(encoding="utf-8"))}
    assert rows["short"]["status"] == "short"
    assert (rows["short"]["capital_expenditures"], rows["short"]["remaining_cash"]) == (3, -2)
    assert rows["unhashed"]["status"] == "unverified"
    assert rows["quarter"]["status"] == "no_annual" and rows["quarter"]["operating_cash_flow"] is None
