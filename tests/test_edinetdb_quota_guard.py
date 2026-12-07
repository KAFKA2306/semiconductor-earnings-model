from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "src" / "edinetdb_quota_guard.py"
SPEC = importlib.util.spec_from_file_location("edinetdb_quota_guard", MODULE_PATH)
assert SPEC and SPEC.loader
guard = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = guard
SPEC.loader.exec_module(guard)


def load_plan() -> dict:
    return json.loads((ROOT / "config" / "project.json").read_text(encoding="utf-8"))["edinetdb_quota_plan"]


def load_registry() -> dict:
    return json.loads((ROOT / "config" / "project.json").read_text(encoding="utf-8"))["edinetdb_consumer_registry"]


def test_monthly_budget_is_fail_closed() -> None:
    config = load_plan()
    usable = config["monthly_limit"] - config["monthly_reserve_requests"]
    usage = {
        "schema_version": "edinetdb.quota-usage.v1",
        "days": {},
        "months": {"2026-08": usable},
        "reservations": [],
    }
    try:
        guard.validate_budget(config, usage, "2026-08-10", 1)
    except ValueError as exc:
        assert "monthly" in str(exc)
    else:
        raise AssertionError("monthly budget overflow must fail before network access")


def test_reservation_counts_attempts_even_before_result() -> None:
    usage = {
        "schema_version": "edinetdb.quota-usage.v1",
        "days": {},
        "months": {},
        "reservations": [],
    }
    guard.reserve_usage(usage, "2026-08-10", 3, "r1")
    assert usage["days"]["2026-08-10"] == 3
    assert usage["months"]["2026-08"] == 3
    assert usage["reservations"][0]["status"] == "reserved"
