from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "earnings_ledger.py"
SPEC = importlib.util.spec_from_file_location("earnings_ledger", MODULE_PATH)
assert SPEC and SPEC.loader
ledger = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ledger
SPEC.loader.exec_module(ledger)


def test_tdnet_parser_extracts_real_multi_class_cells():
    sample = """
    <table id="main-list-table">
      <tr>
        <td class="oddnew-L kjTime" nowrap>15:30</td>
        <td class="oddnew-M kjCode" nowrap>80350</td>
        <td class="oddnew-M kjName" nowrap>東京エレクトロン</td>
        <td class="oddnew-M kjTitle"><a href="140120260808000001.pdf">2027年3月期 第1四半期決算短信</a></td>
        <td class="oddnew-M kjPlace">東証</td>
      </tr>
    </table>
    """
    rows = ledger.parse_tdnet(sample)
    assert rows == [
        {
            "time": "15:30",
            "code": "80350",
            "company": "東京エレクトロン",
            "title": "2027年3月期 第1四半期決算短信",
            "href": "140120260808000001.pdf",
        }
    ]


def test_audit_fails_on_future_event_and_duplicate():
    now = datetime(2026, 8, 8, 4, 0, tzinfo=timezone.utc)
    event = {
        "event_id": "x",
        "company_id": "amd",
        "published_at": ledger.iso(now + timedelta(hours=1)),
        "source_url": "https://www.sec.gov/example",
        "document_type": "8-K",
    }
    registry = {"sources": []}
    audit = ledger.audit_ledger(registry, [event, event], [], now, [])
    codes = {issue["code"] for issue in audit["issues"]}
    assert "FUTURE_PUBLISHED_AT" in codes
    assert "DUPLICATE_EVENT_ID" in codes
    assert audit["status"] == "FAIL"


def test_disabled_source_is_a_gap_not_a_collection_failure():
    now = datetime(2026, 8, 8, 4, 0, tzinfo=timezone.utc)
    registry = {"sources": [{"id": "kr", "enabled": False}]}
    audit = ledger.audit_ledger(
        registry,
        [],
        [],
        now,
        [{"source_id": "kr", "status": "disabled"}],
    )
    assert audit["status"] == "PASS"
    assert audit["unsupported_or_disabled_sources"] == ["kr"]
