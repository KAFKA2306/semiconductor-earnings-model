import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "data" / "financial_analysis" / "sandisk-long-term-financial-model-2026.json"


def build_export(tmp_path: Path, source: Path) -> list[dict]:
    output = tmp_path / "sandisk-investment-policy.json"
    variables = {"sandisk_policy_input": source.as_posix(),
                 "sandisk_investment_policy_export": output.as_posix()}
    subprocess.run(
        ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "build", "--profiles-dir", ".",
         "--select", "+mart_sandisk_investment_policy", "--target-path", str(tmp_path / "target"),
         "--vars", json.dumps(variables)],
        cwd=ROOT / "dbt", check=True,
        env={**os.environ, "SEMICON_DBT_DATABASE": str(tmp_path / "test.duckdb")},
    )
    return json.loads(output.read_text(encoding="utf-8"))


def test_export_keeps_units_types_and_missing_provenance(tmp_path: Path) -> None:
    rows = {row["row_id"]: row for row in build_export(tmp_path, SOURCE)}
    revenue = rows["actual_revenue"]
    assert (revenue["value_type"], revenue["value_number"], revenue["unit_label"]) == ("actual", 5950, "100万米ドル")
    assert rows["actual_revenue_qoq"]["value_number"] == 97
    assert rows["actual_revenue_yoy"]["value_number"] == 251
    target = rows["issuer_revenue_growth"]
    assert (target["value_type"], target["value_text"], target["comparison_basis"]) == (
        "issuer_target", "mid-to-high teens", None)
    assert rows["bit_growth_relation"]["value_text"] == "consistent with bit growth"
    assert rows["bit_growth_relation"]["value_number"] is None
    assert rows["gross_margin"]["approx"] is True and rows["gross_margin"]["value_number"] == 80
    assert rows["excess_cash_return"]["value_number"] == 100
    assert rows["fy2028_contracted_share"]["value_text"] == "approximately two-thirds"
    assert rows["signed_customers"]["value_number"] == 8
    assert any(row["value_type"] == "source" and row["source_url"] for row in rows.values())
    assert all(row["verified"] is False for row in rows.values())
    assert all(row["source_url"] is None for row in rows.values() if row["value_type"] != "source")


def test_export_follows_the_source_capture(tmp_path: Path) -> None:
    source = json.loads(SOURCE.read_text(encoding="utf-8"))
    source["actual_growth_context"]["q3_fy2026"]["revenue_usd_billion"] = 6.1
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps(source), encoding="utf-8")
    rows = {row["row_id"]: row for row in build_export(tmp_path, changed)}
    assert rows["actual_revenue"]["value_number"] == 6100
