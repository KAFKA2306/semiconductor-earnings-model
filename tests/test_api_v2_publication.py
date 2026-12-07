import json
from pathlib import Path

from src.build_api_v2 import build


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_gold_all_canonical_row_surfaces_exclude_unverified_and_missing_quality(tmp_path: Path) -> None:
    verified = {"id": "verified", "quality_flag": "primary_source_extracted"}
    unverified = {"id": "unverified", "quality_flag": "imported_unverified"}
    missing = {"id": "missing"}
    unknown = {"id": "unknown", "quality_flag": "future_value"}
    surfaces = {
        "facts": ("facts.jsonl", "facts"),
        "facilities": ("facilities.jsonl", "facilities"),
        "customer-commitments": ("customer_commitments.jsonl", "commitments"),
        "orders-backlog": ("orders_backlog.jsonl", "backlog"),
    }
    for filename, _ in surfaces.values():
        _write_jsonl(tmp_path / "data/canonical" / filename, [verified, unverified, missing, unknown])
    build(tmp_path)
    for route, (_, key) in surfaces.items():
        silver = json.loads((tmp_path / "site/public/api/v2" / route / "index.json").read_text())
        gold = json.loads((tmp_path / "site/public/api/v2/gold" / route / "index.json").read_text())
        assert silver["publication_tier"] == "silver"
        assert [row["id"] for row in silver[key]] == ["verified", "unverified", "missing", "unknown"]
        assert gold["publication_tier"] == "gold"
        assert [row["id"] for row in gold[key]] == ["verified"]
