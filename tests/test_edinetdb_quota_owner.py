from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "src" / "edinetdb_quota_owner.py"
SPEC = importlib.util.spec_from_file_location("edinetdb_quota_owner", MODULE_PATH)
assert SPEC and SPEC.loader
quota_owner = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = quota_owner
SPEC.loader.exec_module(quota_owner)


def load_plan() -> dict:
    return json.loads((ROOT / "config" / "project.json").read_text(encoding="utf-8"))["edinetdb_quota_plan"]


def test_company_master_projection_does_not_cross_leak_consumers() -> None:
    plan = quota_owner.build_plan(load_plan())
    master = next(item for item in plan if item.path == "/v1/companies")
    specs = {item.consumer: item for item in master.projections}
    assert specs["KAFKA2306/factory"].edinet_codes == ("E02144",)
    assert specs["KAFKA2306/semiconductor-earnings-model"].edinet_codes == ("E35948",)


def test_same_day_success_reuses_existing_projection(tmp_path: Path) -> None:
    config = load_plan()
    request = quota_owner.build_plan(config)[0]
    projection_root = tmp_path / "projections"
    for spec in request.projections:
        path = quota_owner.projection_path(projection_root, spec)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
    ledger = {
        "schema_version": "edinetdb.quota-ledger.v1",
        "days": {
            "2026-08-10": {
                "requests": {
                    request.fingerprint: {"status": "success"}
                }
            }
        },
    }
    assert quota_owner.already_materialized(
        ledger, "2026-08-10", request, projection_root
    )
