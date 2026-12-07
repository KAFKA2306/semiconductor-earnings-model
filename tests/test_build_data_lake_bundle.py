from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "build_data_lake_bundle.py"
SPEC = importlib.util.spec_from_file_location("build_data_lake_bundle", MODULE_PATH)
assert SPEC and SPEC.loader
bundle = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bundle
SPEC.loader.exec_module(bundle)


def projection(**overrides):
    payload = {
        "schema_version": "edinetdb.consumer-projection.v1",
        "consumer": "KAFKA2306/factory",
        "projection_id": "factory-toyota-financials",
        "provider": "EDINET DB",
        "attribution": "Powered by EDINET DB",
        "provider_terms": "https://edinetdb.jp/legal/terms",
        "source_endpoint": "/v1/companies/E02144/financials",
        "request_fingerprint": "a" * 64,
        "fetched_at": "2026-08-10T00:00:00Z",
        "response_sha256": "b" * 64,
        "record_count": 1,
        "records": [{"fiscal_year": 2026}],
    }
    payload.update(overrides)
    return payload


def config():
    return {
        "schema_version": "data-lake-publish.v1",
        "bucket": "k4fka/kafka-data-lake",
        "destination_prefix": "central",
        "publish_roots": [
            {
                "source": "data/edinetdb_projections",
                "destination": "edinetdb/projections",
                "required": False,
                "extensions": [".json"],
            }
        ],
        "policy": {
            "allow_list_only": True,
            "raw_provider_responses": False,
            "manifest_required": True,
            "sha256_readback_required": True,
            "consumer_repository_authentication": False,
        },
    }


def quota_plan():
    return {
        "company_master": {
            "projection_fields": ["edinet_code", "name"],
            "code_consumers": {
                "E02144": ["KAFKA2306/factory"],
            },
        },
        "requests": [
            {
                "id": "factory-toyota-financials",
                "consumer": "KAFKA2306/factory",
                "path": "/v1/companies/E02144/financials",
                "projection_fields": ["fiscal_year", "revenue", "source_doc_id"],
            }
        ],
    }


def write_quota_plan(tmp_path: Path) -> None:
    path = tmp_path / "config" / "project.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(quota_plan()), encoding="utf-8")


def test_bundle_contains_only_allow_listed_projection(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bundle, "ROOT", tmp_path)
    write_quota_plan(tmp_path)
    source = tmp_path / "data" / "edinetdb_projections" / "KAFKA2306__factory"
    source.mkdir(parents=True)
    projection_path = source / "factory-toyota-financials.json"
    projection_path.write_text(json.dumps(projection()), encoding="utf-8")
    (source / "ignored.txt").write_text("not published", encoding="utf-8")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config()), encoding="utf-8")

    result = bundle.build_bundle(
        config_path,
        tmp_path / "out",
        source_repo="KAFKA2306/semiconductor-earnings-model",
        source_revision="abc123",
        generated_at="2026-08-10T00:00:00Z",
    )

    assert result["schema_version"] == "data-lake-manifest.v2"
    assert result["file_count"] == 1
    assert result["files"][0]["remote_path"] == (
        "central/edinetdb/projections/KAFKA2306__factory/factory-toyota-financials.json"
    )
    assert len(result["files"][0]["sha256"]) == 64
    assert result["files"][0]["source_repository"] == "KAFKA2306/semiconductor-earnings-model"
    assert not (
        tmp_path
        / "out"
        / "payload"
        / "central"
        / "edinetdb"
        / "projections"
        / "KAFKA2306__factory"
        / "ignored.txt"
    ).exists()


def test_raw_or_unknown_nested_record_field_is_fail_closed(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bundle, "ROOT", tmp_path)
    write_quota_plan(tmp_path)
    source = tmp_path / "data" / "edinetdb_projections"
    source.mkdir(parents=True)
    bad = projection(records=[{"fiscal_year": 2026, "raw_provider_payload": {"secret": True}}])
    path = source / "bad-record.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config()), encoding="utf-8")

    with pytest.raises(ValueError, match="unexpected EDINETDB record fields") as exc_info:
        bundle.build_bundle(
            config_path,
            tmp_path / "out",
            source_repo="KAFKA2306/semiconductor-earnings-model",
            source_revision="abc123",
        )
    assert "raw_provider_payload" in str(exc_info.value)


def test_remote_repository_boundary_rejects_other_owners() -> None:
    bad = config()
    bad["publish_roots"].append(
        {
            "repository": "someone-else/factory",
            "ref": "main",
            "source": "data",
            "destination": "factory",
            "required": True,
            "extensions": [".jsonl"],
        }
    )
    with pytest.raises(ValueError, match="not allow-listed"):
        bundle.validate_config(bad)
