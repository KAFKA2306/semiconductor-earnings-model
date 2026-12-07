from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from audit_earnings_contract import audit_registry  # noqa: E402


def load_registry() -> dict:
    return json.loads((ROOT / "data/earnings_ledger/source_registry.json").read_text(encoding="utf-8"))


def issue_codes(result: dict) -> set[str]:
    return {issue["code"] for issue in result["issues"]}


def test_rejects_non_primary_sec_domain() -> None:
    registry = load_registry()
    sec_source = next(source for source in registry["sources"] if source["adapter"] == "sec_edgar")
    sec_source["official_source"] = "https://example.com/company"
    result = audit_registry(registry)
    assert "NON_PRIMARY_OFFICIAL_SOURCE" in issue_codes(result)


def test_rejects_mismatched_sec_url_cik() -> None:
    registry = load_registry()
    sec_source = next(source for source in registry["sources"] if source["adapter"] == "sec_edgar")
    sec_source["official_source"] = "https://www.sec.gov/edgar/browse/?CIK=1"
    result = audit_registry(registry)
    assert "SEC_URL_CIK_MISMATCH" in issue_codes(result)
