from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.publish_investor2_yahoo_market_cache import (
    CONFIG_SCHEMA,
    MarketCacheConfig,
    annual_prefix,
    assert_converged_sync_plan,
    latest_safe_completed_year,
    load_config,
    parse_args,
    parse_sync_changes,
    validate_extension_contract,
    validate_manifest,
    verify_readback,
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_config(tmp_path: Path) -> MarketCacheConfig:
    path = tmp_path / "cache-config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_SCHEMA,
                "bucket": "example-bucket",
                "base_prefix": "market/base/v7",
                "extensions_prefix": "market/extensions/v7",
                "regions": ["xx", "yy"],
                "start": "2013-04-01",
                "end_exclusive": "2024-09-01",
                "benchmark": "BENCH",
                "investor2_repository": "https://example.invalid/investor2.git",
                "investor2_ref": "research-ref",
                "writer_repository": "example/writer",
                "collection": {
                    "page_size": 17,
                    "batch_size": 13,
                    "request_pause_seconds": 0.07,
                    "max_request_attempts": 3,
                    "retry_base_seconds": 1.25,
                    "download_timeout_seconds": 11.0,
                },
                "annual_release": {"month": 2, "day": 14},
                "evidence_issue": 42,
            }
        ),
        encoding="utf-8",
    )
    return load_config(path)


def make_snapshot(
    root: Path,
    *,
    config: MarketCacheConfig,
    prefix: str,
    start: str,
    end: str,
    include_collection: bool = True,
) -> dict[str, object]:
    price = root / "prices/xx/part-00000.parquet"
    price.parent.mkdir(parents=True)
    price.write_bytes(b"price-bytes")
    universe = root / "universe.parquet"
    universe.write_bytes(b"universe-bytes")
    benchmark = root / "benchmark.parquet"
    benchmark.write_bytes(b"benchmark-bytes")
    files = [
        {"path": path.relative_to(root).as_posix(), "size_bytes": path.stat().st_size, "sha256": sha256(path)}
        for path in (benchmark, price, universe)
    ]
    manifest: dict[str, object] = {
        "schema_version": "investor2.market-snapshot.v2",
        "source": "Yahoo Finance via yfinance",
        "immutable": True,
        "regions": list(config.regions),
        "start": start,
        "end_exclusive": end,
        "benchmark": config.benchmark,
        "ticker_count": 1,
        "files": files,
        "storage_contract": {
            "writer_repository": config.writer_repository,
            "bucket": config.bucket,
            "prefix": prefix,
            "consumer_repository_authentication": False,
        },
    }
    if include_collection:
        manifest["collection_contract"] = config.collection.manifest_contract()
    return manifest


def test_validate_manifest_and_readback_use_runtime_contract(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    root = tmp_path / "snapshot"
    manifest = make_snapshot(
        root,
        config=config,
        prefix=config.base_prefix,
        start=config.start,
        end=config.end_exclusive,
    )

    validate_manifest(
        manifest,
        root,
        config=config,
        prefix=config.base_prefix,
        start=config.start,
        end=config.end_exclusive,
    )

    readback = tmp_path / "readback"
    for entry in manifest["files"]:  # type: ignore[index]
        source = root / entry["path"]  # type: ignore[index]
        target = readback / entry["path"]  # type: ignore[index]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    verify_readback(manifest, readback)


def test_validate_manifest_rejects_mutated_file(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    root = tmp_path / "snapshot"
    manifest = make_snapshot(
        root,
        config=config,
        prefix=config.base_prefix,
        start=config.start,
        end=config.end_exclusive,
    )
    (root / "universe.parquet").write_bytes(b"mutated")

    with pytest.raises(AssertionError, match="size mismatch|SHA-256 mismatch"):
        validate_manifest(
            manifest,
            root,
            config=config,
            prefix=config.base_prefix,
            start=config.start,
            end=config.end_exclusive,
        )


def make_phase_a_config(tmp_path: Path) -> tuple[object, Path]:
    research = importlib.import_module("src.publish_investor2_session_state_research")
    path = tmp_path / "phase-a.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": research.CONFIG_SCHEMA,
                "bucket": "research-bucket",
                "snapshot_prefix": "research/snapshot/v9",
                "evidence_prefix": "research/evidence/v9",
                "region": "zz",
                "tickers": ["AAA", "BBB"],
                "benchmark": "BBB",
                "start": "2010-01-01",
                "end_exclusive": "2025-01-01",
                "investor2_repository": "https://example.invalid/investor2.git",
                "investor2_ref": "frozen-ref",
                "writer_repository": "example/writer",
                "future_phase_status": "PENDING_FUTURE_DATA",
                "evidence_target": {"repository": "example/research", "issue": 77},
                "collection": {
                    "batch_size": 2,
                    "request_pause_seconds": 0.125,
                    "download_timeout_seconds": 19.0,
                },
                "analysis": {
                    "start": "2010-01-01",
                    "end": "2024-12-31",
                    "train_start": "2015-01-01",
                    "test_start": "2022-01-01",
                    "adjustment": "adjusted",
                    "primary_half_life": 17,
                    "sensitivity_half_lives": [9, 33],
                    "min_periods": 12,
                    "trading_days": 240,
                    "costs_bps_per_side": [0.0, 2.0, 9.0],
                    "primary_cost_bps_per_side": 2.0,
                    "stress_cost_bps_per_side": 9.0,
                    "one_way_turnover_per_asset_day": 1.75,
                    "minimum_ic": 0.03,
                    "minimum_mse_improvement": 0.01,
                    "minimum_positive_ic_tickers": 1,
                    "minimum_primary_ann_return": 0.02,
                    "minimum_primary_sharpe": 0.25,
                    "minimum_stress_ann_return": -0.01,
                    "minimum_stress_sharpe": -0.1,
                    "raw_robustness": False,
                    "recent_descriptive_start": "2020-01-01",
                },
                "claim_audit": {
                    "unresolved_claims": ["missing_universe_claim"],
                    "descriptive_analogs": [{"claim": "aaa_long_run", "ticker": "AAA"}],
                    "unresolved_status": "NOT_REPRODUCIBLE_FROM_PUBLISHED_SPEC",
                },
            }
        ),
        encoding="utf-8",
    )
    return research.load_config(path), path


def test_post_publishers_execute_only_repo_local_explicit_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    publisher = importlib.import_module("src.publish_investor2_yahoo_market_cache")
    repo = tmp_path / "repo"
    scripts = repo / "src"
    configs = repo / "config"
    scripts.mkdir(parents=True)
    configs.mkdir(parents=True)
    driver = scripts / "publish_investor2_yahoo_market_cache.py"
    driver.write_text("# marker\n", encoding="utf-8")
    child = scripts / "child.py"
    child.write_text("# child\n", encoding="utf-8")
    child_config = configs / "child.json"
    child_config.write_text("{}\n", encoding="utf-8")
    parent = configs / "parent.json"
    parent.write_text(
        json.dumps({"post_publishers": [{"script": "src/child.py", "config": "config/child.json"}]}),
        encoding="utf-8",
    )
    commands: list[tuple[list[str], Path | None]] = []
    monkeypatch.setattr(publisher, "__file__", str(driver))
    monkeypatch.setattr(publisher, "run", lambda command, *, cwd=None, capture=False: commands.append((command, cwd)) or "")

    publisher.run_post_publishers(parent)

    assert commands == [([sys.executable, "-m", "src.child", "--config", str(child_config)], repo)]

    outside = tmp_path / "outside.py"
    outside.write_text("# outside\n", encoding="utf-8")
    parent.write_text(
        json.dumps({"post_publishers": [{"script": "../outside.py", "config": "config/child.json"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="repository Python file"):
        publisher.run_post_publishers(parent)
