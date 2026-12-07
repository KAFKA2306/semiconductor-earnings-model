from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))

from update_nand_kpis import (  # noqa: E402
    build_document_state,
    content_sha256,
    collection_snapshot,
    prioritize_candidates,
    select_candidates,
    should_parse_document,
)


def candidate(index: int, year: int = 2025) -> dict[str, object]:
    return {
        "source_url": f"https://example.com/results/{year}-01-{index + 1:02d}/document.pdf",
        "period_end": f"{year}-01-{index + 1:02d}",
        "discovery_rank": index,
    }


def test_new_41st_document_is_selected_before_processed_old_documents() -> None:
    old = [candidate(index) for index in range(40)]
    previous = {
        item["source_url"]: {
            "source_url": item["source_url"],
            "parse_status": "parsed",
            "content_sha256": str(index),
        }
        for index, item in enumerate(old)
    }
    latest = {
        "source_url": "https://example.com/results/2026-08-01/latest.pdf",
        "period_end": "2026-08-01",
        "discovery_rank": 40,
    }

    selected, skipped = select_candidates(old + [latest], previous, limit=40)

    selected_urls = {item["source_url"] for item in selected}
    assert latest["source_url"] in selected_urls
    assert len(skipped) == 1
    assert skipped[0]["previously_processed"] is True
    assert skipped[0]["reason"] == "candidate_limit"


def test_freshness_audit_has_fresh_stale_and_missing_states() -> None:
    source = {
        "entity_id": "micron",
        "require_current_observation": True,
        "max_observation_age_days": 180,
    }
    _, state = collection_snapshot(
        [
            {"entity_id": "micron", "period_end": "2026-05-28"},
            {"entity_id": "stale", "period_end": "2025-01-01"},
        ],
        [source, {**source, "entity_id": "stale"}, {**source, "entity_id": "missing"}],
        today=date(2026, 8, 3),
    )
    fresh, stale, missing = state

    assert fresh["status"] == "fresh"
    assert stale["status"] == "stale"
    assert missing["status"] == "missing"
