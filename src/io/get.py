#!/usr/bin/env python3
"""Acquire and verify source-bound SEC EDGAR and TDnet data."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, TextIO
from zoneinfo import ZoneInfo
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import field as dataclass_field, replace
from decimal import Decimal, InvalidOperation
import io
import math
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]

PROJECT_SCHEMA = "semiconductor-project-config.v1"
_MISSING = object()


def project_section(path: Path, key: str) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and payload.get("schema_version") == PROJECT_SCHEMA:
        payload = payload[key]
    if not isinstance(payload, dict):
        raise ValueError(f"expected object for {key}: {path}")
    return payload


def sha256_file(path: Path) -> str:
    return sha256_path(path)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return load_ndjson(path)


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def run_dbt(
    work: Path, *command: str, stdout: TextIO | None = None, env: dict[str, str] | None = None,
) -> None:
    run_source_dbt(work, *command, database="quarters", stdout=stdout, env=env)

ARCHIVES = {
    "companyfacts": "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip",
    "submissions": "https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip",
}
MAX_REQUESTS_PER_SECOND = 10.0
MIN_REQUEST_INTERVAL_SECONDS = 1.0 / MAX_REQUESTS_PER_SECOND

API_URLS = {
    "companyfacts": "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json",
    "submissions": "https://data.sec.gov/submissions/CIK{cik:010d}.json",
}


def run_source_dbt(
    work: Path, *command: str, database: str, stdout: TextIO | None = None,
    env: dict[str, str] | None = None,
) -> None:
    subprocess.run(
        ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", *command,
         "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work)],
        cwd=ROOT / "dbt", stdout=stdout, check=True,
        env={**os.environ, **(env or {}), "SEMICON_DBT_DATABASE": str(work / f"{database}.duckdb")},
    )


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_path(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sec_ciks(registry_path: Path) -> dict[str, str]:
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    wanted: dict[str, str] = {}
    for source in registry["sources"]:
        if source.get("adapter") != "sec_edgar" or not source.get("enabled"):
            continue
        cik = source.get("cik")
        if not isinstance(cik, int) or cik <= 0:
            raise ValueError(f"enabled SEC source {source.get('id')!r} has no valid CIK")
        filename = f"CIK{cik:010d}.json"
        if filename in wanted:
            raise ValueError(f"duplicate SEC CIK in source registry: {cik}")
        wanted[filename] = str(source["id"])
    if not wanted:
        raise ValueError("source registry contains no enabled sec_edgar CIKs")
    return wanted


@dataclass
class RequestPolicy:
    """Enforce SEC fair-access identity and at most 10 requests/second."""

    user_agent: str
    min_interval_seconds: float = MIN_REQUEST_INTERVAL_SECONDS
    monotonic: Callable[[], float] = time.monotonic
    sleeper: Callable[[float], None] = time.sleep
    _last_request_started: float | None = None

    def __post_init__(self) -> None:
        if not self.user_agent.strip():
            raise ValueError("SEC requests require a declared User-Agent")
        if self.min_interval_seconds < MIN_REQUEST_INTERVAL_SECONDS:
            raise ValueError("SEC request interval must enforce <= 10 requests/second")

    def wait(self) -> None:
        now = self.monotonic()
        if self._last_request_started is not None:
            remaining = self.min_interval_seconds - (now - self._last_request_started)
            if remaining > 0:
                self.sleeper(remaining)
                now = self.monotonic()
        self._last_request_started = now


def download(
    url: str,
    destination: Path,
    user_agent: str,
    *,
    policy: RequestPolicy | None = None,
    timeout: int = 600,
) -> dict[str, object]:
    """Download atomically so a failed or invalid transfer cannot replace a good snapshot."""
    policy = policy or RequestPolicy(user_agent)
    policy.wait()
    request = urllib.request.Request(
        url,
        headers={"User-Agent": policy.user_agent, "Accept": "application/zip", "Accept-Encoding": "identity"},
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".part")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, temporary.open("wb") as handle:
            headers = response.headers
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
        if not zipfile.is_zipfile(temporary):
            raise ValueError(f"SEC response is not a ZIP archive: {url}")
        new_sha = sha256_path(temporary)
        old_sha = sha256_path(destination) if destination.exists() else None
        changed = new_sha != old_sha
        if changed:
            os.replace(temporary, destination)
        else:
            temporary.unlink(missing_ok=True)
        return {
            "source_url": url,
            "retrieved_at": utc_now(),
            "content_type": headers.get("Content-Type"),
            "content_length_header": headers.get("Content-Length"),
            "etag": headers.get("ETag"),
            "last_modified": headers.get("Last-Modified"),
            "size_bytes": destination.stat().st_size,
            "sha256": new_sha,
            "changed": changed,
        }
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def extract_selected(zip_path: Path, output_dir: Path, wanted: dict[str, str]) -> list[dict[str, object]]:
    output_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[dict[str, object]] = []
    with zipfile.ZipFile(zip_path) as archive:
        members = {Path(name).name: name for name in archive.namelist() if not name.endswith("/")}
        missing = sorted(set(wanted) - set(members))
        if missing:
            raise ValueError(f"SEC bulk archive is missing configured CIK files: {missing}")
        for filename in sorted(wanted):
            raw = archive.read(members[filename])
            payload = json.loads(raw)
            expected_cik = int(filename.removeprefix("CIK").removesuffix(".json"))
            if int(payload.get("cik", 0)) != expected_cik:
                raise ValueError(f"embedded CIK mismatch for {filename}")
            target = output_dir / filename
            target.write_bytes(raw)
            extracted.append(
                {
                    "source_id": wanted[filename],
                    "cik": expected_cik,
                    "path": target.as_posix(),
                    "size_bytes": len(raw),
                    "sha256": sha256_bytes(raw),
                }
            )
    return extracted


def normalized_snapshot(
    archive: str, selected_dir: Path, wanted: dict[str, str], destination: Path, *, refresh: bool,
) -> tuple[int, int, str]:
    with TemporaryDirectory(prefix="sec-bulk-") as temp:
        work = Path(temp)
        context, output = work / "sources.ndjson", work / "records.ndjson"
        counts = work / "counts.json"
        variables: dict[str, Any] = {"sec_bulk_counts": str(counts)}
        if refresh:
            files = []
            with context.open("wb") as handle:
                for source_order, (filename, source_id) in enumerate(sorted(wanted.items())):
                    path = str((selected_dir / filename).absolute())
                    files.append(path)
                    handle.write(canonical_json({"path": path, "source_id": source_id,
                                                 "source_order": source_order}) + b"\n")
            variables.update(sec_bulk_archive=archive, sec_bulk_context=str(context),
                             sec_bulk_files=files, sec_bulk_export=str(output))
        else:
            variables["sec_bulk_cached"] = str(destination.absolute())
        run_source_dbt(work, "run", "--select", "stg_sec_edgar__bulk_records",
                       "--vars", json.dumps(variables), database="bulk", stdout=sys.stderr)
        summary, = json.loads(counts.read_text(encoding="utf-8"))
        if not refresh:
            return summary["issuer_count"], summary["record_count"], sha256_path(destination)
        digest = hashlib.sha256()
        temporary = destination.with_suffix(".ndjson.part")
        try:
            with output.open(encoding="utf-8") as records, temporary.open("wb") as published:
                for line in records:
                    data = canonical_json(json.loads(line)["record"]) + b"\n"
                    published.write(data)
                    digest.update(data)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        return summary["issuer_count"], summary["record_count"], digest.hexdigest()


def materialize_archive(
    archive: str,
    *,
    registry_path: Path,
    output_dir: Path,
    user_agent: str,
) -> dict[str, Any]:
    wanted = sec_ciks(registry_path)
    archive_dir = output_dir / archive
    zip_path = archive_dir / f"{archive}.zip"
    source = download(ARCHIVES[archive], zip_path, user_agent)
    selected_dir = archive_dir / "selected"
    normalized_path = archive_dir / "normalized.ndjson"

    refresh = source["changed"] or not normalized_path.exists()
    selected = extract_selected(zip_path, selected_dir, wanted) if refresh else []
    issuer_count, record_count, normalized_sha = normalized_snapshot(
        archive, selected_dir, wanted, normalized_path, refresh=refresh,
    )
    if issuer_count < min(10, len(wanted)):
        raise ValueError(f"normalized SEC bulk output covers only {issuer_count} configured issuers")

    manifest = {
        "schema_version": "sec-bulk-snapshot.v2",
        "archive": archive,
        "source": source,
        "configured_sec_issuer_count": len(wanted),
        "normalized_issuer_count": issuer_count,
        "selected_record_count": len(selected) if selected else len(wanted),
        "normalized_record_count": record_count,
        "normalized_path": normalized_path.as_posix(),
        "normalized_sha256": normalized_sha,
        "normalization_schema": "sec-normalized-record.v1",
        "status": "PASS",
    }
    manifest_path = archive_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def _request_document(
    url: str, user_agent: str, retries: int, timeout: int, accept: str, *, include_content_type: bool = False,
) -> tuple[bytes, str | None]:
    if not user_agent.strip():
        raise RuntimeError("SEC_USER_AGENT must not be empty")
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": user_agent, "Accept-Encoding": "identity", "Accept": accept},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return raw, resp.headers.get("Content-Type") if include_content_type else None
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
            if attempt + 1 < retries:
                time.sleep(2**attempt)
    assert last is not None
    raise last


def request_bytes(
    url: str, user_agent: str, retries: int = 3, timeout: int = 30, *, accept: str = "application/json",
) -> bytes:
    return _request_document(url, user_agent, retries, timeout, accept)[0]


def request_json(
    url: str, user_agent: str, retries: int = 3, timeout: int = 30, *, accept: str = "application/json",
) -> dict[str, Any]:
    return json.loads(request_bytes(url, user_agent, retries, timeout, accept=accept).decode("utf-8"))


def download_json(
    url: str,
    destination: Path,
    expected_cik: int,
    *,
    policy: RequestPolicy,
    timeout: int = 60,
) -> dict[str, Any]:
    """Fetch one SEC JSON object atomically and retain request provenance."""
    policy.wait()
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": policy.user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        },
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".part")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            headers = response.headers
            status = getattr(response, "status", 200)
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError(f"SEC API response is not an object: {url}")
        if int(payload.get("cik", 0)) != expected_cik:
            raise ValueError(f"SEC API embedded CIK mismatch for {expected_cik}: {url}")
        temporary.write_bytes(raw)
        new_sha = sha256_bytes(raw)
        old_sha = sha256_path(destination) if destination.exists() else None
        changed = new_sha != old_sha
        if changed:
            os.replace(temporary, destination)
        else:
            temporary.unlink(missing_ok=True)
        return {
            "source_url": url,
            "retrieved_at": utc_now(),
            "http_status": status,
            "content_type": headers.get("Content-Type"),
            "content_length_header": headers.get("Content-Length"),
            "etag": headers.get("ETag"),
            "last_modified": headers.get("Last-Modified"),
            "size_bytes": destination.stat().st_size,
            "sha256": new_sha,
            "changed": changed,
        }
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def materialize_api_subset(
    archive: str,
    *,
    registry_path: Path,
    output_dir: Path,
    user_agent: str,
    bulk_http_status: int,
) -> dict[str, Any]:
    wanted = sec_ciks(registry_path)
    archive_dir = output_dir / archive
    selected_dir = archive_dir / "selected"
    normalized_path = archive_dir / "normalized.ndjson"
    policy = RequestPolicy(user_agent)
    sources: list[dict[str, Any]] = []

    for filename, source_id in sorted(wanted.items()):
        cik = int(filename.removeprefix("CIK").removesuffix(".json"))
        url = API_URLS[archive].format(cik=cik)
        metadata = download_json(url, selected_dir / filename, cik, policy=policy)
        metadata.update({"source_id": source_id, "cik": cik})
        sources.append(metadata)

    issuer_count, record_count, normalized_sha = normalized_snapshot(
        archive, selected_dir, wanted, normalized_path, refresh=True,
    )
    if issuer_count < min(10, len(wanted)):
        raise ValueError(f"normalized SEC API subset covers only {issuer_count} configured issuers")

    manifest = {
        "schema_version": "sec-canonical-snapshot.v2",
        "archive": archive,
        "source_mode": "api_subset_fallback",
        "bulk_source_url": ARCHIVES[archive],
        "bulk_http_status": bulk_http_status,
        "fallback_reason": "official bulk archive returned HTTP 403 in this execution environment",
        "api_template": API_URLS[archive],
        "request_policy": {
            "declared_user_agent": True,
            "max_requests_per_second": MAX_REQUESTS_PER_SECOND,
            "requests_made": len(sources),
            "dedupe_scope": "one request per configured CIK",
        },
        "sources": sources,
        "configured_sec_issuer_count": len(wanted),
        "normalized_issuer_count": issuer_count,
        "selected_record_count": len(sources),
        "normalized_record_count": record_count,
        "normalized_path": normalized_path.as_posix(),
        "normalized_sha256": normalized_sha,
        "normalization_schema": "sec-normalized-record.v1",
        "status": "PASS",
    }
    manifest_path = archive_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


@lru_cache(maxsize=1)
def _request_policy(user_agent: str) -> RequestPolicy:
    return RequestPolicy(user_agent)


def companyfacts(cik: str, user_agent: str, *, timeout: int = 30) -> tuple[dict[str, Any], str]:
    """Read the validated original response and its acquisition time."""
    if snapshot := os.environ.get("SEC_BUILD_SNAPSHOT"):
        _, retrieved_at, cached = _companyfacts_source(cik, user_agent, Path(snapshot), timeout=timeout)
        assert cached is not None
        return cached, retrieved_at
    with TemporaryDirectory(prefix="sec-companyfacts-") as temp:
        path, retrieved_at, _ = _companyfacts_source(cik, user_agent, Path(temp), timeout=timeout)
        return json.loads(path.read_bytes()), retrieved_at


def companyfacts_file(cik: str, user_agent: str, local: Path, *, timeout: int = 30) -> tuple[Path, str]:
    """Provide original SEC bytes for file-based consumers, reusing the build snapshot."""
    path, retrieved_at, _ = _companyfacts_source(cik, user_agent, local, timeout=timeout)
    return path, retrieved_at


def _companyfacts_source(
    cik: str, user_agent: str, local: Path, *, timeout: int
) -> tuple[Path, str, dict[str, Any] | None]:
    issuer = int(cik)
    url = API_URLS["companyfacts"].format(cik=issuer)
    cache_dir = os.environ.get("SEC_BUILD_SNAPSHOT")
    if not cache_dir:
        payload = local / f"CIK{issuer:010d}.json"
        metadata = download_json(url, payload, issuer, policy=_request_policy(user_agent), timeout=timeout)
        return payload, datetime.fromisoformat(metadata["retrieved_at"]).isoformat(), None

    directory = Path(cache_dir)
    payload = directory / f"CIK{issuer:010d}.json"
    metadata_path = payload.with_suffix(".metadata.json")
    if payload.exists() or metadata_path.exists():
        raw = payload.read_bytes()
        metadata = json.loads(metadata_path.read_bytes())
        if metadata["source_url"] != url or metadata["sha256"] != sha256_bytes(raw):
            raise ValueError(f"SEC snapshot provenance mismatch: {url}")
    else:
        metadata = download_json(url, payload, issuer, policy=_request_policy(user_agent), timeout=timeout)
        raw = payload.read_bytes()
        temporary = metadata_path.with_suffix(".part")
        temporary.write_text(json.dumps(metadata), encoding="utf-8")
        os.replace(temporary, metadata_path)
    result = json.loads(raw)
    if int(result["cik"]) != issuer:
        raise ValueError(f"SEC snapshot CIK mismatch: {url}")
    return payload, datetime.fromisoformat(metadata["retrieved_at"]).isoformat(), result


def materialize_auto(
    archive: str,
    *,
    registry_path: Path,
    output_dir: Path,
    user_agent: str,
) -> dict[str, Any]:
    """Prefer SEC bulk and fall back only on an observed HTTP 403."""
    try:
        manifest = materialize_archive(
            archive,
            registry_path=registry_path,
            output_dir=output_dir,
            user_agent=user_agent,
        )
        manifest["source_mode"] = "bulk"
        manifest["bulk_http_status"] = 200
        manifest_path = output_dir / archive / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return manifest
    except urllib.error.HTTPError as exc:
        if exc.code != 403:
            raise
        return materialize_api_subset(
            archive,
            registry_path=registry_path,
            output_dir=output_dir,
            user_agent=user_agent,
            bulk_http_status=exc.code,
        )


CASH_PPE_CONCEPT = "PaymentsToAcquirePropertyPlantAndEquipment"
CASH_PPE_CONCEPT_ID = "cash_paid_for_property_plant_equipment"
AI_INFRASTRUCTURE_COMPANIES = {
    "MSFT": (789019, "Microsoft Corporation"),
    "GOOGL": (1652044, "Alphabet Inc."),
    "AMZN": (1018724, "Amazon.com, Inc."),
    "META": (1326801, "Meta Platforms, Inc."),
    "NVDA": (1045810, "NVIDIA Corporation"),
    "AVGO": (1730168, "Broadcom Inc."),
    "MU": (723125, "Micron Technology, Inc."),
    "AMD": (2488, "Advanced Micro Devices, Inc."),
    "INTC": (50863, "Intel Corporation"),
    "ORCL": (1341439, "Oracle Corporation"),
}


def collect_ai_infrastructure(user_agent: str) -> dict[str, Any]:
    user_agent = user_agent.strip()
    if not user_agent:
        raise RuntimeError("SEC_USER_AGENT is required for SEC automated access")
    with TemporaryDirectory(prefix="sec-cash-ppe-") as temp:
        work = Path(temp)
        context = work / "companies.ndjson"
        paths = []
        with context.open("w", encoding="utf-8") as port:
            for ordinal, (ticker, (cik, entity)) in enumerate(AI_INFRASTRUCTURE_COMPANIES.items()):
                path, _ = companyfacts_file(str(cik), user_agent, work, timeout=60)
                path = path.resolve()
                paths.append(str(path))
                sha256 = sha256_path(path)
                port.write(json.dumps({
                    "company_ordinal": ordinal, "ticker": ticker, "entity": entity,
                    "cik": f"{cik:010d}", "source_url": API_URLS["companyfacts"].format(cik=cik),
                    "source_sha256": sha256, "path": str(path),
                }, ensure_ascii=False) + "\n")
        output = work / "ai-infrastructure.json"
        variables = {
            "ai_infrastructure_sec_context": str(context),
            "ai_infrastructure_sec_companyfacts": paths,
            "ai_infrastructure_sec_concept": CASH_PPE_CONCEPT,
            "ai_infrastructure_sec_concept_id": CASH_PPE_CONCEPT_ID,
            "ai_infrastructure_sec_export": str(output),
        }
        run_source_dbt(work, "run", "--select", "mart_ai_infrastructure_sec_cash_ppe",
                       "--vars", json.dumps(variables), database="infrastructure")
        result, = json.loads(output.read_text(encoding="utf-8"))
    return result["publication"]

def acquire_ai_infrastructure(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="python -m src.io.get sec-ai-infrastructure")
    parser.add_argument("--output", type=Path, default=Path("data/financial_db/ai_infrastructure_sec_cash_ppe.json"))
    args = parser.parse_args(argv)
    payload = collect_ai_infrastructure(os.environ.get("SEC_USER_AGENT", ""))
    if payload["company_count"] < 10:
        raise SystemExit(f"expected 10 companies, got {payload['company_count']}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(payload['observations'])} observations across {payload['company_count']} companies")


def acquire_archive(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="python -m src.io.get sec-archive")
    parser.add_argument("archive", choices=sorted(ARCHIVES))
    parser.add_argument("--registry", type=Path, default=Path("data/earnings_ledger/source_registry.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("data/sec_bulk"))
    parser.add_argument("--user-agent", required=True)
    parser.add_argument("--api-fallback", action="store_true", help="Use per-CIK API only if bulk returns HTTP 403")
    args = parser.parse_args(argv)

    materialize = materialize_auto if args.api_fallback else materialize_archive
    manifest = materialize(
        args.archive,
        registry_path=args.registry,
        output_dir=args.output_dir,
        user_agent=args.user_agent,
    )
    print(json.dumps(manifest, sort_keys=True))


LEDGER_DIR = ROOT / "data" / "earnings_ledger"
EVENTS_PATH = LEDGER_DIR / "events.ndjson"


SEC_COMPANYFACTS_URL = API_URLS["companyfacts"]
SEC_COMPANYFACTS_BULK_URL = ARCHIVES["companyfacts"]
SEC_BULK_COMPANYFACTS_DIR = ROOT / "data" / "sec_bulk" / "companyfacts" / "selected"
SEC_SUBMISSIONS_JSON_URL = API_URLS["submissions"]
RESEARCH_ENTITIES_PATH = ROOT / "data" / "registry" / "entities.json"
VERIFIED_RESEARCH_FINANCIALS_PATH = LEDGER_DIR / "verified_sec_financial_actuals.ndjson"
VERIFIED_RESEARCH_BACKFILL_MANIFEST_PATH = LEDGER_DIR / "verified_research_sec_backfill_manifest.json"
REVENUE_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)
IFRS_REVENUE_TAGS = (
    "RevenueFromContractsWithCustomers",
    "Revenue",
)
RESEARCH_TAXONOMY_SPECS: dict[str, dict[str, tuple[str, ...]]] = {
    "us-gaap": {
        "revenue": REVENUE_TAGS,
        "operating_income": ("OperatingIncomeLoss",),
        "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities",),
        "capital_expenditures": (CASH_PPE_CONCEPT, "PaymentsToAcquireProductiveAssets"),
    },
    "ifrs-full": {
        "revenue": IFRS_REVENUE_TAGS,
        "operating_income": ("ProfitLossFromOperatingActivities",),
        "operating_cash_flow": ("CashFlowsFromUsedInOperatingActivities",),
        "capital_expenditures": ("PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",),
    },
}
RESEARCH_ELIGIBLE_FORMS = {"10-K", "10-Q", "20-F", "40-F", "6-K"}
RESEARCH_ANNUAL_FORMS = {"10-K", "20-F", "40-F"}
RESEARCH_DEFAULT_UNITS = ("USD", "EUR", "TWD")
INVENTORY_CONCEPT = "InventoryNet"
OCF_CONCEPT = "NetCashProvidedByUsedInOperatingActivities"
CAPEX_CONCEPT = CASH_PPE_CONCEPT
ELIGIBLE_FORMS = {"10-K", "10-Q"}
FRESHNESS_HOURS = 24
SEC_CALENDAR_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_ndjson(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def parse_dt(value: str) -> datetime:
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        raise ValueError(f"timezone missing: {value}")
    return dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def is_live_event(event: dict[str, Any], now: datetime) -> tuple[bool, dict[str, Any] | None]:
    event_id = event.get("event_id")
    try:
        published = parse_dt(str(event["published_at"]))
    except (KeyError, TypeError, ValueError) as exc:
        return False, {"code": "INVALID_PUBLISHED_AT", "event_id": event_id, "detail": str(exc)}
    if published > now:
        return False, {"code": "FUTURE_PUBLISHED_AT", "event_id": event_id}
    if now - published > timedelta(hours=FRESHNESS_HOURS):
        return False, None
    return True, None


def companyfacts_contains_accession(payload: dict[str, Any], accession: str) -> bool:
    facts = payload.get("facts")
    if not isinstance(facts, dict):
        return False
    for taxonomy in facts.values():
        if not isinstance(taxonomy, dict):
            continue
        for concept in taxonomy.values():
            if not isinstance(concept, dict):
                continue
            units = concept.get("units")
            if not isinstance(units, dict):
                continue
            for observations in units.values():
                if not isinstance(observations, list):
                    continue
                if any(isinstance(fact, dict) and fact.get("accn") == accession for fact in observations):
                    return True
    return False


def materialized_source(cik: int, bulk_dir: Path, bulk_path: Path) -> dict[str, Any]:
    manifest_path = bulk_dir.parent / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("source_mode") == "api_subset_fallback":
            return {
                "kind": "api_subset_fallback",
                "source": "SEC Company Facts API bounded subset fallback",
                "source_url": SEC_COMPANYFACTS_URL.format(cik=cik),
                "local_path": bulk_path.as_posix(),
                "bulk_http_status": manifest.get("bulk_http_status"),
            }
    return {
        "kind": "bulk",
        "source": "SEC Company Facts bulk ZIP",
        "source_url": SEC_COMPANYFACTS_BULK_URL,
        "local_path": bulk_path.as_posix(),
    }


def load_companyfacts(
    cik: int,
    user_agent: str,
    *,
    required_accessions: set[str] | None = None,
    bulk_dir: Path = SEC_BULK_COMPANYFACTS_DIR,
) -> dict[str, Any]:
    """Prefer the materialized base and use the per-CIK API only as a freshness delta."""
    bulk_path = bulk_dir / f"CIK{cik:010d}.json"
    if bulk_path.exists():
        payload = json.loads(bulk_path.read_text(encoding="utf-8"))
        missing = sorted(
            accession
            for accession in (required_accessions or set())
            if not companyfacts_contains_accession(payload, accession)
        )
        if not missing:
            payload["_canonical_source"] = materialized_source(cik, bulk_dir, bulk_path)
            return payload

    payload = request_json(SEC_COMPANYFACTS_URL.format(cik=cik), user_agent)
    payload["_canonical_source"] = {
        "kind": "api_freshness_delta",
        "source": "SEC Company Facts API freshness delta",
        "source_url": SEC_COMPANYFACTS_URL.format(cik=cik),
    }
    return payload


STANDARD_CONTRACTS = {
    "revenue": "Only standard SEC us-gaap Company Facts revenue facts matching exact accession, form, period end and USD are persisted; an accepted materialized base is preferred and the per-CIK API is used only when a required accession is not yet present.",
    "inventory": "Only SEC us-gaap InventoryNet facts matching exact accession, form, period end and USD are persisted. Missing or conflicting values fail closed; inferred inventory values are never saved.",
}


def standard_result(
    event: dict[str, Any], result: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    event_id = str(event["event_id"])
    accession = str(event["accession_number"])
    form = str(event["document_type"])
    if code := result["issue_code"]:
        issue = {"code": code, "event_id": event_id, "accession_number": accession}
        if code.startswith("AMBIGUOUS_"):
            issue["values"] = sorted(row["value"] for row in result["signatures"])
        if code == "NO_MATCHING_REVENUE_DURATION":
            issue["document_type"] = form
        return None, [issue]
    return result["record"], []


def extract_single_standard(event: dict[str, Any], payload: dict[str, Any], metric: str):
    row, issues = sec_event_input(event, payload, metric)
    if row is None:
        return None, issues
    return standard_result(event, derive_sec_facts({0: row}, metric=metric)[0])


def extract_event_revenue(event: dict[str, Any], payload: dict[str, Any]):
    return extract_single_standard(event, payload, "revenue")


def extract_event_inventory(event: dict[str, Any], payload: dict[str, Any]):
    return extract_single_standard(event, payload, "inventory")


def audit_standard(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], metric: str):
    inputs, issues_by_event, eligible, _ = collect_sec_inputs(events, payloads_by_cik, None, metric=metric)
    metrics = []
    for result in derive_sec_facts(inputs, metric=metric):
        ordinal = result["ordinal"]
        event = events[ordinal]
        fact, issues = standard_result(event, result)
        if issues:
            issues_by_event[ordinal] = issues
        else:
            metrics.append(fact)
    issues = [issue for ordinal in sorted(issues_by_event) for issue in issues_by_event[ordinal]]
    return {
        "schema_version": f"verified-sec-{metric}.v1",
        "run_at": iso_now(),
        "eligible_events_total": eligible,
        "verified_metrics_total": len(metrics),
        "metrics": metrics,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": STANDARD_CONTRACTS[metric],
    }


def sec_facts(
    payload: dict[str, Any], concept_names: tuple[str, ...], metric: str,
) -> list[dict[str, Any]] | None:
    concepts = payload.get("facts", {}).get("us-gaap", {})
    rows = []
    has_concept = metric == "revenue"
    for tag in concept_names:
        concept = concepts.get(tag)
        if not isinstance(concept, dict):
            continue
        has_concept = True
        for fact in concept.get("units", {}).get("USD", []):
            value = fact.get("val")
            start, end = fact.get("start"), fact.get("end")
            if not isinstance(value, (int, float)) or (metric == "fcf" and isinstance(value, bool)):
                continue
            if metric in {"fcf", "capex"} and not (isinstance(start, str) and isinstance(end, str)):
                continue
            legacy_dates = {}
            if metric != "inventory" and not (
                isinstance(start, str) and isinstance(end, str)
                and SEC_CALENDAR_DAY.fullmatch(start) and SEC_CALENDAR_DAY.fullmatch(end)
            ):
                # Preserve accepted legacy ISO week dates, compact dates and timestamps.
                try:
                    parse = date.fromisoformat if metric == "revenue" else lambda v: datetime.fromisoformat(v).date()
                    legacy_dates = {"start_date": parse(str(start)).isoformat(), "end_date": parse(str(end)).isoformat()}
                except ValueError:
                    legacy_dates = {"start_date": None, "end_date": None}
            # Keep exact Python numeric equality without rounding large integers to doubles.
            value_key = (
                str(int(value)) if isinstance(value, bool) or (isinstance(value, float) and value.is_integer())
                else str(value)
            )
            rows.append({
                "tag": tag, "accn": fact.get("accn"), "form": fact.get("form"),
                "start": start, "end": end, "has_start": "start" in fact,
                "frame": fact.get("frame"), "fy": fact.get("fy"), "fp": fact.get("fp"),
                **legacy_dates, "val": value,
                "value_text": str(value), "value_key": value_key, "filed": fact.get("filed"),
            })
    return rows if has_concept else None


def ordered_signatures(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(facts, key=lambda fact: (fact["start"], fact["end"], fact["value"]))


def derive_sec_facts(rows: dict[int, dict[str, Any]], *, metric: str) -> list[dict[str, Any]]:
    if not rows:
        return []
    with TemporaryDirectory(prefix="verified-sec-facts-") as temp:
        root = Path(temp)
        source = root / "inputs.ndjson"
        output = root / "metrics.json"
        with source.open("w", encoding="utf-8") as port:
            for ordinal, row in rows.items():
                port.write(json.dumps({"ordinal": ordinal, **row}) + "\n")
        run_source_dbt(root, "run", "--select", "mart_verified_sec_facts", "--vars", json.dumps({
            "verified_sec_facts_input": str(source),
            "verified_sec_facts_export": str(output),
            "verified_sec_facts_metric": metric,
        }), database="sec_facts", stdout=sys.stderr)
        derived = json.loads(output.read_text(encoding="utf-8"))
    if [result["ordinal"] for result in derived] != list(rows):
        raise ValueError("dbt SEC facts output ordinal does not match the supplied events")
    return derived


def sec_event_input(event: dict[str, Any], payload: dict[str, Any], metric: str):
    event_id = str(event.get("event_id") or "")
    accession = str(event.get("accession_number") or "")
    period_end = str(event.get("report_date") or "")
    form = str(event.get("document_type") or "")
    if not (event_id and accession and period_end):
        return None, [{"code": "MISSING_EVENT_XBRL_KEY", "event_id": event_id or None}]
    if form not in ELIGIBLE_FORMS:
        return None, []
    tag_sets = {"revenue": REVENUE_TAGS, "inventory": (INVENTORY_CONCEPT,)}
    tags = tag_sets.get(metric, (CAPEX_CONCEPT,))
    row = {"accession": accession, "report_date": period_end, "form": form,
           "facts": sec_facts(payload, tags, metric)}
    cik = int(event["cik"])
    source = payload.get("_canonical_source") if metric == "revenue" else None
    if not isinstance(source, dict):
        source = {"kind": "api", "source": "SEC Company Facts API", "source_url": SEC_COMPANYFACTS_URL.format(cik=cik)}
    row["evidence"] = {
        "event_id": event_id, "company_id": event.get("company_id"), "ticker": event.get("ticker"),
        "cik": cik, "source": source,
    }
    if metric == "fcf":
        row["ocf_facts"] = sec_facts(payload, (OCF_CONCEPT,), metric)
    return row, []


def collect_sec_inputs(
    events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], now: datetime | None, *, metric: str,
) -> tuple[dict[int, dict[str, Any]], dict[int, list[dict[str, Any]]], int, int]:
    inputs: dict[int, dict[str, Any]] = {}
    issues_by_event: dict[int, list[dict[str, Any]]] = {}
    eligible = 0
    stale = 0
    for ordinal, event in enumerate(events):
        if event.get("source_adapter") != "sec_edgar" or event.get("freshness") != "PASS":
            continue
        if event.get("document_type") not in ELIGIBLE_FORMS:
            continue
        if now is not None:
            live, freshness_issue = is_live_event(event, now)
            if freshness_issue is not None:
                issues_by_event[ordinal] = [freshness_issue]
                continue
            if not live:
                stale += 1
                continue
        eligible += 1
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            issues_by_event[ordinal] = [{"code": "INVALID_SEC_CIK", "event_id": event.get("event_id")}]
            continue
        payload = payloads_by_cik.get(cik)
        if payload is None:
            issues_by_event[ordinal] = [{"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": event.get("event_id"), "cik": cik}]
            continue
        row, issues = sec_event_input(event, payload, metric)
        if issues:
            issues_by_event[ordinal] = issues
        if row is not None:
            inputs[ordinal] = row
    return inputs, issues_by_event, eligible, stale


DURATION_CONTRACTS = {
    "capex": "Only live <=24h SEC 10-K/10-Q us-gaap PaymentsToAcquirePropertyPlantAndEquipment facts matching exact accession, form, period end, one unambiguous duration and USD are persisted. Missing, stale, future, malformed or conflicting values never become metrics.",
    "fcf": "FCF is a derived non-GAAP metric. Persist it only when live <=24h SEC 10-K/10-Q Company Facts provides one unambiguous USD us-gaap operating-cash-flow fact and one unambiguous USD us-gaap PP&E acquisition fact for the exact same accession, form, period start and period end. Missing, stale, future, malformed, mismatched or conflicting inputs never become metrics.",
}


def audit_durations(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]],
                    now: datetime, *, metric: str) -> dict[str, Any]:
    now = now.astimezone(timezone.utc)
    inputs, issues_by_event, eligible, stale = collect_sec_inputs(events, payloads_by_cik, now, metric=metric)
    metrics = []
    for result in derive_sec_facts(inputs, metric=metric):
        if failures := result["issues"]:
            for issue in failures:
                if "facts" in issue:
                    # Keep exact JSON numeric ordering, including integers above 2**53.
                    issue["facts"] = ordered_signatures(issue["facts"])
            issues_by_event[result["ordinal"]] = failures
        else:
            metrics.append(result["record"])
    issues = [issue for ordinal in sorted(issues_by_event) for issue in issues_by_event[ordinal]]
    return {
        "schema_version": f"verified-sec-{metric}.v1",
        "run_at": iso(now),
        "freshness_gate_hours": FRESHNESS_HOURS,
        "eligible_events_total": eligible,
        "stale_events_skipped_total": stale,
        "verified_metrics_total": len(metrics),
        "metrics": metrics,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": DURATION_CONTRACTS[metric],
    }


def audit_capex(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], now: datetime) -> dict[str, Any]:
    return audit_durations(events, payloads_by_cik, now, metric="capex")


def audit_fcf(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]], now: datetime) -> dict[str, Any]:
    return audit_durations(events, payloads_by_cik, now, metric="fcf")


def verify_companyfacts(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.io.get sec-verify")
    parser.add_argument("metric", choices=("revenue", "inventory", "capex", "fcf"))
    metric = parser.parse_args(argv).metric
    now = datetime.now(timezone.utc)
    events = load_ndjson(EVENTS_PATH)
    user_agent = os.environ.get("SEC_USER_AGENT", "")
    required_by_cik: dict[int, set[str]] = {}
    for event in events:
        if event.get("source_adapter") != "sec_edgar" or event.get("freshness") != "PASS":
            continue
        if event.get("document_type") not in ELIGIBLE_FORMS:
            continue
        if metric in {"capex", "fcf"}:
            live, issue = is_live_event(event, now)
            if issue is not None or not live:
                continue
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            continue
        if metric == "revenue":
            accession = str(event.get("accession_number") or "")
            if accession:
                required_by_cik.setdefault(cik, set()).add(accession)
        else:
            required_by_cik.setdefault(cik, set())

    if metric == "revenue":
        payloads = {
            cik: load_companyfacts(cik, user_agent, required_accessions=accessions)
            for cik, accessions in sorted(required_by_cik.items())
        }
        result = audit_standard(events, payloads, "revenue")
    else:
        payloads = {
            cik: request_json(SEC_COMPANYFACTS_URL.format(cik=cik), user_agent)
            for cik in required_by_cik
        }
        if metric == "inventory":
            result = audit_standard(events, payloads, "inventory")
        else:
            audit = audit_capex if metric == "capex" else audit_fcf
            result = audit(events, payloads, now)

    output = LEDGER_DIR / f"verified_{metric}_latest.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def _sec_fact_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        if re.fullmatch(r"[0-9]{8}", value):
            return datetime.strptime(value, "%Y%m%d").date()
        week = re.fullmatch(r"([0-9]{4})-W([0-9]{2})-([1-7])", value)
        if week:
            return date.fromisocalendar(int(week[1]), int(week[2]), int(week[3]))
        return date.fromisoformat(value)
    except ValueError:
        return None


def _valid_research_duration(row: dict[str, Any], today: date) -> tuple[bool, str | None, int | None]:
    start, end, filed = (_sec_fact_date(row.get(field)) for field in ("start", "end", "filed"))
    accession = row.get("accn")
    value = row.get("val")
    if row.get("form") not in RESEARCH_ELIGIBLE_FORMS:
        return False, "unsupported_filing_form", None
    if not isinstance(accession, str) or not accession:
        return False, "missing_accession", None
    if filed is None or filed > today:
        return False, "invalid_or_future_filed_date", None
    if start is None or end is None or end <= start or end > today:
        return False, "invalid_or_future_period", None
    duration = (end - start).days
    if duration <= 0 or duration > 450:
        return False, "duration_outside_supported_range", duration
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, "non_numeric_value", duration
    return True, None, duration


def _choose_sec_concept(
    facts: dict[str, Any],
    concepts: tuple[str, ...],
    today: date,
    annual_only: bool,
    preferred: str | None = None,
    allowed_units: tuple[str, ...] = RESEARCH_DEFAULT_UNITS,
) -> tuple[str | None, str | None, list[dict[str, Any]], list[dict[str, Any]]]:
    candidates: list[tuple[tuple[date, int, int, int], str, str, list[dict[str, Any]]]] = []
    rejected: list[dict[str, Any]] = []
    for priority, concept in enumerate(concepts):
        units_map = facts.get(concept, {}).get("units", {})
        if not isinstance(units_map, dict):
            continue
        for unit_priority, unit in enumerate(allowed_units):
            unit_rows = units_map.get(unit, [])
            eligible: list[dict[str, Any]] = []
            for row in unit_rows if isinstance(unit_rows, list) else []:
                valid, reason, duration = _valid_research_duration(row, today)
                start, end = _sec_fact_date(row.get("start")), _sec_fact_date(row.get("end"))
                if not valid:
                    rejected.append({"concept": concept, "unit": unit, "accession_number": row.get("accn"), "reason": reason})
                    continue
                if annual_only and (row.get("form") not in RESEARCH_ANNUAL_FORMS or not 300 <= int(duration or 0) <= 450):
                    continue
                if not annual_only and row.get("form") not in RESEARCH_ELIGIBLE_FORMS:
                    continue
                if start is None or end is None:
                    continue
                eligible.append(row)
            if eligible:
                latest = max(_sec_fact_date(row.get("end")) for row in eligible)
                candidates.append(((latest, len(eligible), -unit_priority, -priority), concept, unit, eligible))
                break
    if not candidates:
        return None, None, [], rejected
    if preferred:
        for _, concept, unit, rows in candidates:
            if concept == preferred:
                return concept, unit, rows, rejected
    _, selected, unit, rows = max(candidates, key=lambda item: item[0])
    return selected, unit, rows, rejected


def _select_research_taxonomy(facts_root: Any) -> str | None:
    if not isinstance(facts_root, dict):
        return None
    available = [
        taxonomy
        for taxonomy in ("us-gaap", "ifrs-full")
        if isinstance(facts_root.get(taxonomy), dict)
    ]
    if not available:
        return None
    for taxonomy in available:
        spec = RESEARCH_TAXONOMY_SPECS[taxonomy]
        taxonomy_facts = facts_root[taxonomy]
        if any(concept in taxonomy_facts for concepts in spec.values() for concept in concepts):
            return taxonomy
    return available[0]


def extract_research_sec_company_facts(
    entity: dict[str, Any], payload: dict[str, Any], payload_sha256: str, source_url: str,
    *, today: date | None = None, preferred_revenue_concept: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Project one SEC Company Facts payload using explicit US GAAP or IFRS taxonomy and currency."""
    today = today or datetime.now(timezone.utc).date()
    cik = int(entity["cik"])
    entity_id = str(entity.get("entity_id") or f"US:{entity['ticker'].upper()}")
    if int(payload.get("cik", 0)) != cik:
        raise ValueError(f"Company Facts CIK mismatch for {entity['ticker']}: expected {cik}")
    facts_root = payload.get("facts", {})
    selected_taxonomy = _select_research_taxonomy(facts_root)
    taxonomies = sorted(facts_root) if isinstance(facts_root, dict) else []
    if selected_taxonomy is None:
        ffd_only = "ffd" in taxonomies and set(taxonomies) <= {"ffd", "dei"}
        status = "out_of_scope_no_primary_xbrl" if ffd_only else "unsupported_taxonomy"
        reason = "sec_filing_fee_only_no_primary_xbrl_statements" if ffd_only else "unsupported_taxonomy"
        return ({
            "status": status,
            "entity_id": entity_id,
            "company_id": entity["id"],
            "ticker": entity["ticker"].upper(),
            "cik": cik,
            "entity_name": payload.get("entityName"),
            "taxonomy": taxonomies,
            "selected_tags": {},
            "revenue_source": None,
            "financial_row_counts": {},
            "rejected_candidates": [{"reason": reason, "taxonomy": taxonomies}],
        }, [], [])

    taxonomy_facts = facts_root[selected_taxonomy]
    spec = RESEARCH_TAXONOMY_SPECS[selected_taxonomy]
    reporting_currency = entity.get("reporting_currency")
    allowed_units = (str(reporting_currency).upper(),) if reporting_currency else RESEARCH_DEFAULT_UNITS
    preferred_rev = preferred_revenue_concept if preferred_revenue_concept in spec["revenue"] else None
    revenue_concept, revenue_unit, revenue_rows, revenue_rejected = _choose_sec_concept(
        taxonomy_facts, spec["revenue"], today, False, preferred=preferred_rev, allowed_units=allowed_units,
    )
    selected_tags: dict[str, str | None] = {"revenue": revenue_concept}
    financial_rows: list[dict[str, Any]] = []
    rejected = list(revenue_rejected)
    metric_rows: dict[str, list[dict[str, Any]]] = {}
    for metric in ("operating_income", "operating_cash_flow", "capital_expenditures"):
        concept, unit, rows, invalid = _choose_sec_concept(
            taxonomy_facts, spec[metric], today, True, allowed_units=allowed_units,
        )
        selected_tags[metric] = concept
        rejected.extend(invalid)
        metric_rows[metric] = rows
        for raw in rows:
            start, end, filed = (_sec_fact_date(raw.get(field)) for field in ("start", "end", "filed"))
            duration = (end - start).days if start and end else None
            accession = raw["accn"]
            filing_url = sec_filing_url(cik, accession)
            evidence_id = f"sec-companyfacts:CIK{cik:010d}:{accession}:{selected_taxonomy}:{concept}:{start}:{end}"
            financial_rows.append({
                "schema_version": "verified-sec-financial-actual.v1",
                "entity_id": entity_id,
                "company_id": entity["id"],
                "ticker": entity["ticker"].upper(),
                "cik": cik,
                "metric": metric,
                "taxonomy": selected_taxonomy,
                "concept": concept,
                "document_type": raw["form"],
                "accession_number": accession,
                "fiscal_year": raw.get("fy"),
                "fiscal_period": raw.get("fp"),
                "period_start": start.isoformat() if start else None,
                "period_end": end.isoformat() if end else None,
                "duration_days": duration,
                "filed": filed.isoformat() if filed else None,
                "unit": unit,
                "value": raw["val"],
                "source": "SEC Company Facts API",
                "source_url": source_url,
                "filing_url": filing_url,
                "evidence_id": evidence_id,
                "source_payload_sha256": payload_sha256,
                "collection_mode": "historical_companyfacts_backfill",
            })

    revenue_metric = {
        "company_id": entity["id"],
        "entity_id": entity_id,
        "ticker": entity["ticker"].upper(),
        "taxonomy": selected_taxonomy,
        "unit": revenue_unit,
        "concept": revenue_concept,
        "source_url": source_url,
    }
    return ({
        "status": "covered" if revenue_concept and financial_rows else "partial",
        "entity_id": entity_id,
        "company_id": entity["id"],
        "ticker": entity["ticker"].upper(),
        "cik": cik,
        "entity_name": payload.get("entityName"),
        "taxonomy": selected_taxonomy,
        "currency": revenue_unit,
        "selected_tags": selected_tags,
        "revenue_source": (revenue_metric, revenue_rows) if revenue_concept else None,
        "financial_row_counts": {metric: len(rows) for metric, rows in metric_rows.items()},
        "rejected_candidates": rejected,
    }, financial_rows, rejected)


def backfill_research_sec_actuals(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.io.get sec-research-backfill")
    parser.add_argument("--now", help="ISO date override for deterministic validation")
    args = parser.parse_args(argv)
    user_agent = os.environ.get("SEC_USER_AGENT", "").strip()
    if not user_agent:
        raise RuntimeError("SEC_USER_AGENT is required for SEC Company Facts backfill")
    today = date.fromisoformat(args.now) if args.now else datetime.now(timezone.utc).date()

    registry = json.loads(RESEARCH_ENTITIES_PATH.read_text(encoding="utf-8"))
    universe = next((row for row in registry.get("research_universes", [])
                     if row.get("id") == "semiconductor-research-50"), None)
    if not universe:
        raise ValueError("semiconductor-research-50 universe is missing")
    member_ids = [str(member.get("entity_id", "")) for member in universe.get("members", [])]
    entities = {row.get("id"): row for row in registry.get("entities", [])}
    sources_doc = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    sec_sources = [source for source in sources_doc.get("sources", [])
                   if source.get("adapter") == "sec_edgar"]
    sources_by_ticker = {
        str(source.get("ticker", "")).upper(): source
        for source in sec_sources if source.get("enabled") is True
    }
    sources_by_research_entity = {
        str(source["research_entity_id"]): source
        for source in sec_sources if source.get("research_entity_id")
    }
    target_ids = [entity_id for entity_id in member_ids
                  if entity_id.startswith("US:") or entity_id in sources_by_research_entity]
    targets: list[dict[str, Any]] = []
    hard_issues: list[dict[str, Any]] = []
    for ordinal, entity_id in enumerate(target_ids):
        source = (sources_by_ticker.get(entity_id.split(":", 1)[1].upper())
                  if entity_id.startswith("US:") else sources_by_research_entity.get(entity_id))
        ticker = str(source.get("ticker", "")).upper() if source else entity_id.split(":", 1)[-1].upper()
        entity = entities.get(entity_id)
        if entity is None or source is None or not isinstance(source.get("cik"), int):
            hard_issues.append({"ticker": ticker, "entity_id": entity_id, "code": "SEC_RESEARCH_IDENTITY_MAPPING_MISSING"})
            continue
        cik = int(source["cik"])
        identity_source_url = SEC_SUBMISSIONS_JSON_URL.format(cik=cik)
        if ordinal:
            time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        try:
            identity_raw = request_bytes(identity_source_url, user_agent, timeout=60)
            identity_doc = json.loads(identity_raw.decode("utf-8"))
            official_cik = int(identity_doc.get("cik", 0))
            ticker_values = identity_doc.get("tickers")
            if not isinstance(ticker_values, list):
                raise ValueError("SEC submissions response has no ticker identity list")
            official_tickers = {str(value).upper() for value in ticker_values}
        except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
            hard_issues.append({
                "ticker": ticker, "entity_id": entity_id, "cik": cik,
                "code": "SEC_RESEARCH_IDENTITY_FETCH_FAILED", "detail": str(exc),
            })
            continue
        if official_cik != cik or ticker not in official_tickers:
            hard_issues.append({
                "ticker": ticker, "entity_id": entity_id, "cik": cik,
                "code": "SEC_RESEARCH_TICKER_CIK_IDENTITY_MISMATCH",
                "official_cik": official_cik, "official_tickers": sorted(official_tickers),
            })
            continue
        targets.append({
            "id": source["id"], "entity_id": entity_id, "ticker": ticker, "cik": cik,
            "reporting_currency": source.get("reporting_currency"),
            "identity_source_url": identity_source_url,
            "identity_payload_sha256": sha256_bytes(identity_raw),
        })

    load_revenue_ndjson = load_ndjson

    revenue_path = LEDGER_DIR / "verified_revenue_actuals.ndjson"
    existing_revenue = load_revenue_ndjson(revenue_path) if revenue_path.exists() else []
    existing_financial = load_ndjson(VERIFIED_RESEARCH_FINANCIALS_PATH) if VERIFIED_RESEARCH_FINANCIALS_PATH.exists() else []
    incoming_revenue: list[dict[str, Any]] = []
    revenue_inputs: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    revenue_metadata: dict[str, dict[str, Any]] = {}
    incoming_financial: list[dict[str, Any]] = []
    company_results: list[dict[str, Any]] = []
    revenue_concepts = set(REVENUE_TAGS) | set(IFRS_REVENUE_TAGS)
    revenue_preferences: dict[str, str] = {}
    preferences_by_ticker: dict[str, list[dict[str, Any]]] = {}
    for row in existing_revenue:
        if row.get("metric") == "revenue" and row.get("concept") in revenue_concepts:
            preferences_by_ticker.setdefault(str(row.get("ticker", "")).upper(), []).append(row)
    for ticker, rows in preferences_by_ticker.items():
        selected = max(rows, key=lambda row: (row.get("filed", ""), row.get("period_end", "")))
        revenue_preferences[ticker] = selected["concept"]

    for ordinal, entity in enumerate(targets):
        if ordinal:
            time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        source_url = SEC_COMPANYFACTS_URL.format(cik=entity["cik"])
        try:
            raw = request_bytes(source_url, user_agent, timeout=60)
            payload = json.loads(raw.decode("utf-8"))
            result, financial_rows, _ = extract_research_sec_company_facts(
                entity, payload, sha256_bytes(raw), source_url, today=today,
                preferred_revenue_concept=revenue_preferences.get(entity["ticker"]),
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and not entity["entity_id"].startswith("US:"):
                company_results.append({
                    "status": "out_of_scope_no_sec_companyfacts",
                    "entity_id": entity["entity_id"],
                    "company_id": entity["id"],
                    "ticker": entity["ticker"],
                    "cik": entity["cik"],
                    "entity_name": None,
                    "taxonomy": [],
                    "selected_tags": {},
                    "financial_row_counts": {},
                    "revenue_actual_rows": 0,
                    "source_url": source_url,
                    "identity_source_url": entity["identity_source_url"],
                    "identity_payload_sha256": entity["identity_payload_sha256"],
                    "identity_verified": True,
                    "rejected_candidates": [{"reason": "http_404_no_sec_companyfacts_out_of_scope", "http_status": 404}],
                })
                continue
            hard_issues.append({"ticker": entity["ticker"], "cik": entity["cik"], "code": "SEC_COMPANYFACTS_FETCH_OR_VALIDATION_FAILED", "detail": str(exc)})
            continue
        except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
            hard_issues.append({"ticker": entity["ticker"], "cik": entity["cik"], "code": "SEC_COMPANYFACTS_FETCH_OR_VALIDATION_FAILED", "detail": str(exc)})
            continue
        revenue_source = result.pop("revenue_source")
        if revenue_source:
            metric, raw_facts = revenue_source
            revenue_inputs.append((metric, raw_facts))
            revenue_metadata[entity["id"]] = {
                "entity_id": result["entity_id"], "cik": entity["cik"],
                "taxonomy": metric.get("taxonomy") or "us-gaap",
                "source_payload_sha256": sha256_bytes(raw),
            }
        incoming_financial.extend(financial_rows)
        result["revenue_actual_rows"] = 0
        result["source_url"] = source_url
        result["source_payload_sha256"] = sha256_bytes(raw)
        result["identity_source_url"] = entity["identity_source_url"]
        result["identity_payload_sha256"] = entity["identity_payload_sha256"]
        result["identity_verified"] = True
        company_results.append(result)

    if revenue_inputs:
        incoming_revenue = project_actuals(revenue_inputs)
        for row in incoming_revenue:
            source_meta = revenue_metadata.get(row["company_id"])
            if source_meta is None:
                raise ValueError(f"Revenue projection lost source identity for {row['company_id']}")
            row["entity_id"] = source_meta["entity_id"]
            row["evidence_id"] = (
                f"sec-companyfacts:CIK{source_meta['cik']:010d}:{row['accession_number']}:"
                f"{source_meta['taxonomy']}:{row['concept']}:{row['period_start']}:{row['period_end']}"
            )
            row["source_payload_sha256"] = source_meta["source_payload_sha256"]
            row["collection_mode"] = "historical_companyfacts_backfill"
        by_company = {entity["id"]: 0 for entity in targets}
        for row in incoming_revenue:
            by_company[row["company_id"]] = by_company.get(row["company_id"], 0) + 1
        for company in company_results:
            company["revenue_actual_rows"] = by_company.get(company["company_id"], 0)
            if company["revenue_actual_rows"] > 0:
                company["status"] = "covered"
            elif company.get("status") not in {
                "unsupported_taxonomy", "out_of_scope_no_primary_xbrl", "out_of_scope_no_sec_companyfacts",
            }:
                company["status"] = "partial"

    merged_revenue, revenue_conflicts = merge_actuals(existing_revenue, incoming_revenue)
    financial_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    financial_conflicts: list[dict[str, Any]] = []
    for row in [*existing_financial, *incoming_financial]:
        key = (row.get("entity_id"), row.get("metric"), row.get("concept"), row.get("accession_number"),
               row.get("period_start"), row.get("period_end"), row.get("unit"))
        previous = financial_by_key.get(key)
        if any(value in (None, "") for value in key):
            financial_conflicts.append({"code": "FINANCIAL_ACTUAL_MISSING_MERGE_KEY", "entity_id": row.get("entity_id")})
        elif previous is not None and previous.get("value") != row.get("value"):
            financial_conflicts.append({"code": "FINANCIAL_ACTUAL_CONFLICTING_VALUES", "entity_id": row.get("entity_id"), "metric": row.get("metric"), "accession_number": row.get("accession_number"), "period_end": row.get("period_end")})
        else:
            financial_by_key.setdefault(key, row)
    if revenue_conflicts or financial_conflicts:
        raise RuntimeError("SEC Company Facts backfill conflicts; no files were written: " + json.dumps(revenue_conflicts + financial_conflicts, ensure_ascii=False))

    merged_financial = sorted(financial_by_key.values(), key=lambda row: (
        row.get("entity_id", ""), row.get("metric", ""), row.get("period_end", ""), row.get("accession_number", ""),
    ))
    revenue_path.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in merged_revenue), encoding="utf-8")
    VERIFIED_RESEARCH_FINANCIALS_PATH.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in merged_financial), encoding="utf-8")
    issues = [*hard_issues]
    out_of_scope: list[dict[str, Any]] = []
    for company in company_results:
        if not company["revenue_actual_rows"]:
            status = company.get("status")
            if status == "out_of_scope_no_sec_companyfacts":
                item = {
                    "ticker": company["ticker"], "entity_id": company["entity_id"],
                    "code": "OUT_OF_SCOPE_NO_SEC_COMPANYFACTS",
                    "reason": "HTTP 404 on data.sec.gov/api/xbrl/companyfacts (no public SEC XBRL Company Facts)",
                }
                issues.append(item)
                out_of_scope.append(item)
            elif status == "out_of_scope_no_primary_xbrl":
                item = {
                    "ticker": company["ticker"], "entity_id": company["entity_id"],
                    "code": "OUT_OF_SCOPE_NO_PRIMARY_XBRL_STATEMENTS",
                    "reason": "SEC Company Facts contains only filing-fee disclosure taxonomy (ffd); primary statements require OpenDART API key",
                }
                issues.append(item)
                out_of_scope.append(item)
            elif status == "unsupported_taxonomy":
                issues.append({"ticker": company["ticker"], "entity_id": company["entity_id"], "code": "UNSUPPORTED_SEC_TAXONOMY"})
            else:
                issues.append({"ticker": company["ticker"], "entity_id": company["entity_id"], "code": "NO_SUPPORTED_SEC_REVENUE_FACTS"})
    covered_count = sum(row["revenue_actual_rows"] > 0 for row in company_results)
    all_targets_covered = (len(targets) == len(target_ids) == covered_count and not issues)
    manifest = {
        "schema_version": "verified-research-sec-backfill.v1",
        "run_at": utc_now(),
        "identity_source": SEC_SUBMISSIONS_JSON_URL,
        "collection_policy": "Historical 10-K/10-Q/20-F/40-F/6-K SEC Company Facts rows are retained with filing date and accession across US GAAP (us-gaap) and IFRS (ifrs-full) in declared reporting currency (USD/EUR/TWD); non-XBRL or 404 foreign issuers (e.g., SKHY ffd-only, KXHCF 404) are explicitly classified out_of_scope.",
        "target_issuer_count": len(target_ids),
        "identity_verified_count": len(targets),
        "revenue_covered_count": covered_count,
        "revenue_actual_rows_added": len(merged_revenue) - len(existing_revenue),
        "financial_actual_rows_added": len(merged_financial) - len(existing_financial),
        "financial_metrics": {metric: sum(row.get("metric") == metric for row in incoming_financial) for metric in ("operating_income", "operating_cash_flow", "capital_expenditures")},
        "out_of_scope": out_of_scope,
        "companies": company_results,
        "issues": issues,
        "status": "PASS" if all_targets_covered else "PARTIAL" if covered_count else "FAIL",
    }
    VERIFIED_RESEARCH_BACKFILL_MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    revenue_manifest_path = LEDGER_DIR / "verified_revenue_actuals_manifest.json"
    revenue_manifest = json.loads(revenue_manifest_path.read_text(encoding="utf-8")) if revenue_manifest_path.exists() else {}
    backfills = revenue_manifest.get("backfill_sources", [])
    backfills = [entry for entry in backfills if entry.get("mode") != "historical_companyfacts_backfill"]
    backfills.append({"mode": "historical_companyfacts_backfill", "manifest": VERIFIED_RESEARCH_BACKFILL_MANIFEST_PATH.relative_to(ROOT).as_posix(), "actuals_added": manifest["revenue_actual_rows_added"], "verified_at": manifest["run_at"]})
    revenue_manifest.update({"run_at": manifest["run_at"], "actuals_total": len(merged_revenue), "backfill_sources": backfills, "status": "PASS"})
    revenue_manifest_path.write_text(json.dumps(revenue_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: manifest[key] for key in ("target_issuer_count", "identity_verified_count", "revenue_covered_count", "revenue_actual_rows_added", "financial_actual_rows_added", "financial_metrics", "status")}, ensure_ascii=False))
    return 1 if not covered_count else 0



REGISTRY_PATH = LEDGER_DIR / "source_registry.json"
REJECTED_PATH = LEDGER_DIR / "rejected.ndjson"
STATE_PATH = LEDGER_DIR / "state.json"
AUDIT_PATH = LEDGER_DIR / "audit_latest.json"

JST = ZoneInfo("Asia/Tokyo")
SEC_SUBMISSIONS_URL = API_URLS["submissions"]
EARNINGS_ACCEPT = "application/json,text/html,application/xhtml+xml,*/*"
TDNET_BASE = "https://www.release.tdnet.info/inbs/"
EARNINGS_FORMS = {"10-Q", "10-K", "20-F"}
TDNET_KEYWORDS = (
    "決算短信",
    "決算",
    "業績予想",
    "業績",
    "四半期",
    "通期",
    "売上高",
    "営業利益",
)
SIX_K_KEYWORDS = (
    "financial results",
    "quarterly results",
    "earnings release",
    "results for the",
    "results of operations",
)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime


def in_window(dt: datetime, window: Window) -> bool:
    return window.start <= dt <= window.end


def event_id(*parts: str) -> str:
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def load_json(path: Path, default: Any = _MISSING) -> Any:
    if not path.exists() and default is not _MISSING:
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_ndjson(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(rows, key=lambda r: (r.get("published_at", ""), r.get("event_id", "")))
    text = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8")


def merge_ledger(
    events: list[dict[str, Any]], new_events: list[dict[str, Any]],
    rejected: list[dict[str, Any]], new_rejected: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    with TemporaryDirectory(prefix="earnings-merge-") as temp:
        work = Path(temp)
        source, output = work / "ledger.json", work / "merged.json"
        source.write_text(json.dumps([events, new_events, rejected, new_rejected],
                                     ensure_ascii=False), encoding="utf-8")
        run_source_dbt(work, "run-operation", "export_merged_earnings_ledger", "--args", json.dumps({
            "source": str(source), "output": str(output),
        }), database="quarters", stdout=sys.stderr, env={"DBT_SEND_ANONYMOUS_USAGE_STATS": "false"})
        merged, = json.loads(output.read_text(encoding="utf-8"))
    return merged["accepted"], merged["rejected"]


def decode_html(raw: bytes) -> str:
    for encoding in ("utf-8", "cp932", "shift_jis"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")


def sec_filing_url(cik: int, accession: str) -> str:
    accession_flat = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession_flat}/{accession}-index.html"


def sec_document_url(cik: int, accession: str, primary_document: str) -> str:
    accession_flat = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession_flat}/{primary_document}"


def looks_like_earnings_6k(text: str) -> bool:
    cleaned = re.sub(r"<[^>]+>", " ", text)
    cleaned = html.unescape(cleaned).lower()
    return any(k in cleaned for k in SIX_K_KEYWORDS) and (
        "revenue" in cleaned or "net income" in cleaned or "operating income" in cleaned
    )


def collect_sec(
    source: dict[str, Any],
    window: Window,
    user_agent: str,
    retrieved_at: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ticker = source["ticker"].upper()
    if source.get("cik") is None:
        raise RuntimeError(f"verified CIK missing for enabled SEC source: {source['id']}")
    cik = int(source["cik"])
    payload = request_json(SEC_SUBMISSIONS_URL.format(cik=cik), user_agent, accept=EARNINGS_ACCEPT)
    recent = payload.get("filings", {}).get("recent", {})
    if not recent:
        return [], []
    fields = {
        k: recent.get(k, [])
        for k in (
            "accessionNumber",
            "filingDate",
            "reportDate",
            "acceptanceDateTime",
            "form",
            "primaryDocument",
            "items",
        )
    }
    count = len(fields["accessionNumber"])
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for i in range(count):
        accession = fields["accessionNumber"][i]
        form = fields["form"][i]
        accepted_at_raw = fields["acceptanceDateTime"][i]
        if not accepted_at_raw:
            continue
        published = parse_dt(accepted_at_raw)
        if not in_window(published, window):
            continue
        primary_document = fields["primaryDocument"][i] if i < len(fields["primaryDocument"]) else ""
        items = fields["items"][i] if i < len(fields["items"]) else ""
        report_date = fields["reportDate"][i] if i < len(fields["reportDate"]) else ""
        reason = None
        if form == "8-K":
            if "2.02" not in (items or ""):
                reason = "NOT_EARNINGS_RELATED"
        elif form == "6-K":
            if not primary_document:
                reason = "UNVERIFIED_6K"
            else:
                doc_url = sec_document_url(cik, accession, primary_document)
                try:
                    text = decode_html(request_bytes(doc_url, user_agent, accept=EARNINGS_ACCEPT))[:500_000]
                except Exception:
                    reason = "SOURCE_FETCH_FAILED"
                else:
                    if not looks_like_earnings_6k(text):
                        reason = "NOT_EARNINGS_RELATED"
        elif form not in EARNINGS_FORMS:
            reason = "NOT_EARNINGS_RELATED"
        filing_url = sec_filing_url(cik, accession)
        eid = event_id("SEC", str(cik), accession, form)
        base = {
            "schema_version": "earnings-event.v1",
            "event_id": eid,
            "company_id": source["id"],
            "company_name": source["name"],
            "ticker": ticker,
            "cik": cik,
            "source_adapter": "sec_edgar",
            "document_type": form,
            "published_at": iso(published),
            "published_timezone": "UTC",
            "retrieved_at": iso(retrieved_at),
            "source_url": filing_url,
            "accession_number": accession,
            "report_date": report_date or None,
            "title": f"{form} filing",
            "freshness": "PASS",
        }
        if reason:
            rejected.append({**base, "freshness": "REJECTED", "rejection_reason": reason})
        else:
            accepted.append(base)
    return accepted, rejected


class TDNetParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows: list[dict[str, str]] = []
        self.current: dict[str, str] | None = None
        self.capture_key: str | None = None
        self.buf: list[str] = []
        self.title_href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        attrs_d = dict(attrs)
        if tag == "tr":
            self.current = {}
        if tag == "td" and self.current is not None:
            classes = set((attrs_d.get("class") or "").split())
            mapping = {
                "kjTime": "time",
                "kjCode": "code",
                "kjName": "company",
                "kjTitle": "title",
            }
            for marker, key in mapping.items():
                if marker in classes:
                    self.capture_key = key
                    self.buf = []
                    break
        if tag == "a" and self.capture_key == "title":
            href = attrs_d.get("href")
            if href:
                self.title_href = href

    def handle_data(self, data: str):
        if self.capture_key:
            self.buf.append(data)

    def handle_endtag(self, tag: str):
        if tag == "td" and self.capture_key and self.current is not None:
            self.current[self.capture_key] = " ".join("".join(self.buf).split())
            if self.capture_key == "title" and self.title_href:
                self.current["href"] = self.title_href
            self.capture_key = None
            self.buf = []
            self.title_href = None
        if tag == "tr" and self.current is not None:
            if {"time", "code", "company", "title"} <= self.current.keys():
                self.rows.append(self.current)
            self.current = None


def parse_tdnet(html_text: str) -> list[dict[str, str]]:
    parser = TDNetParser()
    parser.feed(html_text)
    return parser.rows


def collect_tdnet(
    source: dict[str, Any],
    window: Window,
    user_agent: str,
    retrieved_at: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    codes = {str(c)[:4] for c in source["codes"]}
    target_companies = source["companies"]
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    start_date = window.start.astimezone(JST).date()
    end_date = window.end.astimezone(JST).date()
    dates = []
    d = start_date
    while d <= end_date:
        dates.append(d)
        d += timedelta(days=1)
    for date_ in dates:
        found_any_page = False
        for page in range(1, 30):
            url = f"{TDNET_BASE}I_list_{page:03d}_{date_.strftime('%Y%m%d')}.html"
            try:
                raw = request_bytes(url, user_agent, retries=2, accept=EARNINGS_ACCEPT)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    break
                raise
            text = decode_html(raw)
            rows = parse_tdnet(text)
            if not rows:
                if "開示された情報はありません" in text or "開示情報はありません" in text:
                    found_any_page = True
                    break
                if page == 1:
                    sample = re.sub(r"\s+", " ", text[:600])
                    raise RuntimeError(
                        f"TDnet parse failure or unexpected empty page: {url}; sample={sample!r}"
                    )
                break
            found_any_page = True
            for row in rows:
                code = row["code"].strip()[:4]
                if code not in codes:
                    continue
                try:
                    local_dt = datetime.strptime(
                        f"{date_.isoformat()} {row['time']}", "%Y-%m-%d %H:%M"
                    ).replace(tzinfo=JST)
                except ValueError:
                    continue
                published = local_dt.astimezone(timezone.utc)
                if not in_window(published, window):
                    continue
                company_meta = target_companies.get(code, {})
                title = row["title"]
                url_abs = urllib.parse.urljoin(TDNET_BASE, row.get("href", ""))
                eid = event_id("TDNET", code, date_.isoformat(), row["time"], title, url_abs)
                base = {
                    "schema_version": "earnings-event.v1",
                    "event_id": eid,
                    "company_id": company_meta.get("id", code),
                    "company_name": row["company"] or company_meta.get("name", code),
                    "ticker": company_meta.get("ticker"),
                    "source_adapter": "tdnet_public",
                    "document_type": "TDNET_DISCLOSURE",
                    "published_at": iso(published),
                    "published_timezone": "Asia/Tokyo",
                    "retrieved_at": iso(retrieved_at),
                    "source_url": url_abs,
                    "title": title,
                    "security_code": code,
                    "freshness": "PASS",
                }
                if any(k in title for k in TDNET_KEYWORDS):
                    accepted.append(base)
                else:
                    rejected.append(
                        {**base, "freshness": "REJECTED", "rejection_reason": "NOT_EARNINGS_RELATED"}
                    )
            if len(rows) < 100:
                break
        if not found_any_page:
            raise RuntimeError(f"TDnet unavailable for {date_}")
    return accepted, rejected


def audit_ledger(
    registry: dict[str, Any],
    events: list[dict[str, Any]],
    rejected: list[dict[str, Any]],
    run_at: datetime,
    source_status: list[dict[str, Any]],
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    ids: set[str] = set()
    allowed_domains = {"www.sec.gov", "www.release.tdnet.info"}
    for row in events:
        missing = [
            k
            for k in ("event_id", "company_id", "published_at", "source_url", "document_type")
            if not row.get(k)
        ]
        if missing:
            issues.append(
                {"code": "MISSING_REQUIRED_FIELD", "event_id": row.get("event_id"), "fields": missing}
            )
            continue
        if row["event_id"] in ids:
            issues.append({"code": "DUPLICATE_EVENT_ID", "event_id": row["event_id"]})
        ids.add(row["event_id"])
        try:
            published = parse_dt(row["published_at"])
        except Exception:
            issues.append({"code": "INVALID_PUBLISHED_AT", "event_id": row["event_id"]})
            continue
        if published > run_at + timedelta(minutes=5):
            issues.append({"code": "FUTURE_PUBLISHED_AT", "event_id": row["event_id"]})
        domain = urllib.parse.urlparse(row["source_url"]).netloc
        if domain not in allowed_domains:
            issues.append(
                {"code": "NON_PRIMARY_DOMAIN", "event_id": row["event_id"], "domain": domain}
            )
    for source in registry.get("sources", []):
        if source.get("enabled", True) and source.get("adapter") == "sec_edgar" and source.get("cik") is None:
            issues.append({"code": "MISSING_VERIFIED_CIK", "source_id": source.get("id")})
    unsupported = [s["id"] for s in registry["sources"] if not s.get("enabled", True)]
    failures = [s for s in source_status if s["status"] == "error"]
    return {
        "schema_version": "earnings-ledger-audit.v1",
        "run_at": iso(run_at),
        "accepted_events_total": len(events),
        "rejected_events_total": len(rejected),
        "source_status": source_status,
        "unsupported_or_disabled_sources": unsupported,
        "issues": issues,
        "status": "PASS" if not issues and not failures else "FAIL",
    }


def run_earnings_ledger(now: datetime | None = None, audit_only: bool = False) -> int:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    window = Window(start=now - timedelta(hours=24), end=now)
    registry = load_json(REGISTRY_PATH, {})
    events = load_ndjson(EVENTS_PATH)
    rejected = load_ndjson(REJECTED_PATH)
    source_status: list[dict[str, Any]] = []
    if not audit_only:
        user_agent = os.environ.get("SEC_USER_AGENT", "").strip()
        if not user_agent:
            raise RuntimeError("SEC_USER_AGENT is required for primary-source collection")
        new_events: list[dict[str, Any]] = []
        new_rejected: list[dict[str, Any]] = []
        for source in registry.get("sources", []):
            if not source.get("enabled", True):
                source_status.append(
                    {
                        "source_id": source["id"],
                        "status": "disabled",
                        "reason": source.get("disabled_reason"),
                    }
                )
                continue
            try:
                if source["adapter"] == "sec_edgar":
                    a, r = collect_sec(source, window, user_agent, now)
                elif source["adapter"] == "tdnet_public":
                    a, r = collect_tdnet(source, window, user_agent, now)
                else:
                    raise RuntimeError(f"unsupported adapter {source['adapter']}")
                new_events.extend(a)
                new_rejected.extend(r)
                source_status.append(
                    {
                        "source_id": source["id"],
                        "status": "success",
                        "accepted": len(a),
                        "rejected": len(r),
                    }
                )
            except Exception as exc:
                source_status.append(
                    {
                        "source_id": source["id"],
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
        events, rejected = merge_ledger(events, new_events, rejected, new_rejected)
        write_ndjson(EVENTS_PATH, events)
        write_ndjson(REJECTED_PATH, rejected)
    else:
        previous_audit = load_json(AUDIT_PATH, {})
        source_status = previous_audit.get("source_status", [])
    audit = audit_ledger(registry, events, rejected, now, source_status)
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_PATH.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state = {
        "schema_version": "earnings-ledger-state.v1",
        "last_run_at": iso(now),
        "window_start": iso(window.start),
        "window_end": iso(window.end),
        "audit_status": audit["status"],
        "accepted_total": len(events),
        "rejected_total": len(rejected),
    }
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if audit["status"] != "PASS":
        print(json.dumps(audit, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "window_start": iso(window.start),
                "window_end": iso(window.end),
                "new_window_events": sum(
                    1 for e in events if in_window(parse_dt(e["published_at"]), window)
                ),
                "audit": audit["status"],
            },
            ensure_ascii=False,
        )
    )
    return 0


def check_repository_contract() -> int:
    REQUIRED = (
        "data/earnings_ledger/events.ndjson",
        "data/earnings_ledger/rejected.ndjson",
        "data/earnings_ledger/state.json",
        "data/earnings_ledger/audit_latest.json",
        "src/io/get.py",
        "docs/canonical-earnings-flow.md",
    )
    FORBIDDEN = (".github/workflows/weekly-repo-research.yml",)
    KPIS = ("acquisition_success_rate", "freshness_pass_rate", "audit_pass_rate")

    missing = [path for path in REQUIRED if not (ROOT / path).is_file()]
    forbidden = [path for path in FORBIDDEN if (ROOT / path).exists()]

    contract = (ROOT / "docs/canonical-earnings-flow.md").read_text(encoding="utf-8")

    errors: list[str] = []
    if missing:
        errors.append(f"missing canonical files: {missing}")
    if forbidden:
        errors.append(f"non-canonical automation reintroduced: {forbidden}")

    for token in ("events.ndjson", "rejected.ndjson", "audit_latest.json", "state.json"):
        if token not in contract:
            errors.append(f"canonical flow token is not documented in canonical flow: {token}")

    present_kpis = [kpi for kpi in KPIS if kpi in contract]
    if len(present_kpis) != 3:
        errors.append(f"expected exactly 3 canonical KPIs, found {present_kpis}")

    if errors:
        raise SystemExit("repository ratchet failed:\n- " + "\n- ".join(errors))

    print("repository ratchet passed: canonical earnings flow and 3-KPI contract are intact")
    return 0


def acquire_earnings_ledger(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.io.get earnings-ledger")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--audit-only", action="store_true")
    mode.add_argument("--check-repository-contract", action="store_true")
    parser.add_argument("--now", help="ISO8601 override for deterministic tests/manual audit")
    args = parser.parse_args(argv)
    if args.check_repository_contract:
        return check_repository_contract()
    now = parse_dt(args.now) if args.now else None
    return run_earnings_ledger(now=now, audit_only=args.audit_only)


EVIDENCE_OUTPUT_PATH = LEDGER_DIR / "evidence_latest.json"
VERIFIED_REVENUE_PATH = LEDGER_DIR / "verified_revenue_latest.json"
EVIDENCE_DOMAINS = {"data.sec.gov", "www.release.tdnet.info"}


def required_metric_event_ids(metrics_doc: dict[str, Any]) -> set[str]:
    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues"):
        return set()
    return {
        event_id
        for metric in metrics_doc.get("metrics", [])
        if isinstance(metric, dict)
        for event_id in [metric.get("event_id")]
        if isinstance(event_id, str) and event_id
    }


def select_evidence_events(
    events: list[dict[str, Any]], state: dict[str, Any], required_event_ids: set[str],
) -> tuple[list[dict[str, Any]], set[str]]:
    window = Window(start=parse_dt(state["window_start"]), end=parse_dt(state["window_end"]))
    selected = []
    window_ids = set()
    for event in events:
        if event.get("freshness") != "PASS":
            continue
        live = in_window(parse_dt(event["published_at"]), window)
        if live:
            window_ids.add(event["event_id"])
        if live or event.get("event_id") in required_event_ids:
            selected.append(event)
    selected.sort(key=lambda event: (event["published_at"], event["event_id"]))
    return selected, window_ids


def evidence_target(event: dict[str, Any]) -> tuple[str, str]:
    adapter = event.get("source_adapter")
    if adapter == "sec_edgar":
        cik = event.get("cik")
        if cik is None:
            raise RuntimeError(f"SEC evidence event missing CIK: {event.get('event_id')}")
        return SEC_SUBMISSIONS_URL.format(cik=int(cik)), "SEC_SUBMISSIONS_JSON"
    if adapter == "tdnet_public":
        return event["source_url"], "TDNET_DISCLOSURE_DOCUMENT"
    raise RuntimeError(f"unsupported evidence adapter: {adapter}")


def verify_event(event: dict[str, Any], user_agent: str, verified_at: datetime) -> dict[str, Any]:
    evidence_url, evidence_scope = evidence_target(event)
    if not user_agent.strip():
        raise RuntimeError("SEC_USER_AGENT is required for primary evidence verification")
    domain = urllib.parse.urlparse(evidence_url).netloc
    if domain not in EVIDENCE_DOMAINS:
        raise RuntimeError(f"non-primary evidence domain: {domain}")
    raw, content_type = _request_document(
        evidence_url, user_agent, 1, 30, "application/json,application/pdf,text/html,*/*",
        include_content_type=True,
    )
    if not raw:
        raise RuntimeError(f"empty primary evidence: {event['event_id']}")
    if evidence_scope == "SEC_SUBMISSIONS_JSON":
        payload = json.loads(raw.decode("utf-8"))
        accessions = payload.get("filings", {}).get("recent", {}).get("accessionNumber", [])
        if event.get("accession_number") not in accessions:
            raise RuntimeError(f"SEC accession missing from submissions evidence: {event['event_id']}")
    return {
        "event_id": event["event_id"],
        "company_id": event["company_id"],
        "document_type": event["document_type"],
        "published_at": event["published_at"],
        "source_url": event["source_url"],
        "evidence_url": evidence_url,
        "evidence_scope": evidence_scope,
        "source_content_sha256": hashlib.sha256(raw).hexdigest(),
        "source_content_bytes": len(raw),
        "content_type": content_type,
        "verified_at": iso(verified_at),
        "status": "PASS",
    }


def reusable_evidence(event: dict[str, Any], row: Any) -> bool:
    if not isinstance(row, dict) or row.get("status") != "PASS":
        return False
    if row.get("event_id") != event.get("event_id"):
        return False
    if row.get("company_id") != event.get("company_id"):
        return False
    if row.get("document_type") != event.get("document_type"):
        return False
    digest = row.get("source_content_sha256", "")
    if not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        return False
    return isinstance(row.get("source_content_bytes"), int) and row["source_content_bytes"] > 0


def audit_evidence(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        event_id = row.get("event_id")
        if not event_id:
            issues.append({"code": "MISSING_EVENT_ID"})
            continue
        if event_id in seen:
            issues.append({"code": "DUPLICATE_EVIDENCE_EVENT_ID", "event_id": event_id})
        seen.add(event_id)
        digest = row.get("source_content_sha256", "")
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            issues.append({"code": "INVALID_SOURCE_SHA256", "event_id": event_id})
        if not isinstance(row.get("source_content_bytes"), int) or row["source_content_bytes"] <= 0:
            issues.append({"code": "EMPTY_SOURCE_CONTENT", "event_id": event_id})
        domain = urllib.parse.urlparse(row.get("evidence_url", "")).netloc
        if domain not in EVIDENCE_DOMAINS:
            issues.append({"code": "NON_PRIMARY_DOMAIN", "event_id": event_id, "domain": domain})
        if row.get("evidence_scope") not in {"SEC_SUBMISSIONS_JSON", "TDNET_DISCLOSURE_DOCUMENT"}:
            issues.append({"code": "INVALID_EVIDENCE_SCOPE", "event_id": event_id})
    return issues


def run_earnings_evidence(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    state = load_json(STATE_PATH, {})
    if state.get("audit_status") != "PASS":
        raise RuntimeError("earnings ledger must PASS before evidence verification")
    if not state.get("window_start") or not state.get("window_end"):
        raise RuntimeError("ledger window is missing")

    events = load_ndjson(EVENTS_PATH)
    metrics_doc = load_json(VERIFIED_REVENUE_PATH, {})
    required_ids = required_metric_event_ids(metrics_doc)
    selected, window_ids = select_evidence_events(events, state, required_ids)

    selected_ids = {event.get("event_id") for event in selected}
    missing_required = sorted(required_ids - selected_ids)
    if missing_required:
        raise RuntimeError(
            "verified revenue metric references missing fresh accepted event: "
            + ", ".join(missing_required)
        )

    previous_doc = load_json(EVIDENCE_OUTPUT_PATH, {})
    previous_by_id = {
        row.get("event_id"): row
        for row in previous_doc.get("evidence", [])
        if isinstance(row, dict) and row.get("event_id")
    }
    user_agent = os.environ.get("SEC_USER_AGENT", "").strip()
    rows: list[dict[str, Any]] = []
    reused = 0
    for event in selected:
        event_id = event["event_id"]
        prior = previous_by_id.get(event_id)
        if event_id not in window_ids and reusable_evidence(event, prior):
            rows.append(prior)
            reused += 1
        else:
            rows.append(verify_event(event, user_agent, now))

    issues = audit_evidence(rows)
    payload = {
        "schema_version": "earnings-evidence-audit.v1",
        "verified_at": iso(now),
        "window_start": state["window_start"],
        "window_end": state["window_end"],
        "verified_events": len(rows),
        "required_metric_events": len(required_ids),
        "reused_evidence_events": reused,
        "evidence": rows,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
    }
    EVIDENCE_OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "verified_events": len(rows),
                "required_metric_events": len(required_ids),
                "reused_evidence_events": reused,
                "status": payload["status"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if payload["status"] == "PASS" else 1


def acquire_earnings_evidence(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.io.get earnings-evidence")
    parser.add_argument("--now", help="ISO8601 override for deterministic tests")
    args = parser.parse_args(argv)
    return run_earnings_evidence(now=parse_dt(args.now) if args.now else None)


# === Consolidated section: infrastructure_ledger ===
NULL_REASONS = {
    "not_disclosed",
    "not_applicable",
    "extraction_failed",
    "not_available_for_period",
    "stale_source",
    "not_provided_in_source",
}

SOURCE_PRIORITY = {
    "sec_edgar": 1,
    "edinet": 1,
    "company_ir": 2,
    "canonical_existing": 3,
    "google_sheets": 4,
    "xlsx_import": 4,
}

DERIVED_METRICS = {
    "capex_to_revenue",
    "capex_to_depreciation",
    "cip_to_ppe",
    "free_cash_flow",
    "free_cash_flow_proxy",
    "fcf_proxy",
    "required_revenue",
    "payback",
    "roic",
    "irr",
    "evidence_status",
    "plan_vs_actual",
    "gross_margin",
    "operating_margin",
    "capex_to_operating_cf",
}

CANONICAL_FACT_METRICS = {
    "revenue",
    "gross_profit",
    "operating_income",
    "net_income",
    "operating_cf",
    "investing_cf",
    "capex",
    "depreciation",
    "ppe",
    "construction_in_progress",
    "rnd",
    "inventory",
    "order_backlog",
    "orders_received",
    "capacity",
    "utilization",
    "yield",
    "cash",
    "debt",
}

CANONICAL_EVENT_TYPES = {
    "capacity_expansion",
    "new_factory",
    "production_start",
    "qualification",
    "long_term_agreement",
    "customer_commitment",
    "prepayment",
    "delay",
    "capex_plan",
    "capex_avoidance",
}


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_hash(value: Any, length: int = 24) -> str:
    return hashlib.sha256(json_dumps(value).encode("utf-8")).hexdigest()[:length]


def normalize_header(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.strip().lower()
    text = re.sub(r"[\s\-/]+", "_", text)
    text = re.sub(r"[^0-9a-z_]+", "_", text)
    return re.sub(r"_+", "_", text).strip("_")


def blank_to_none(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return value


def coerce_number(value: Any) -> int | float | None:
    value = blank_to_none(value)
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def normalize_date(value: Any) -> str | None:
    value = blank_to_none(value)
    if value is None:
        return None
    text = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    if re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", text):
        y, m, d = text.split("/")
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    return text


def fiscal_year_from_value(value: Any) -> int | None:
    value = blank_to_none(value)
    if value is None:
        return None
    text = str(value).strip().upper()
    m = re.search(r"(?:FY)?\s*(20\d{2})", text)
    return int(m.group(1)) if m else None








def write_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(records, key=lambda r: str(r.get("fact_id") or r.get("event_id") or r.get("project_id") or r.get("facility_id") or r.get("commitment_id") or r.get("record_id") or ""))
    path.write_text("".join(json_dumps(record) + "\n" for record in ordered), encoding="utf-8")


def source_rank(source_system: str | None) -> int:
    return SOURCE_PRIORITY.get((source_system or "").lower(), 99)


def semantic_equal(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        try:
            return json_dumps(a) == json_dumps(b)
        except (TypeError, ValueError):
            return a == b
    na = coerce_number(a)
    nb = coerce_number(b)
    if na is not None and nb is not None:
        return Decimal(str(na)) == Decimal(str(nb))
    return str(a).strip() == str(b).strip()


def provenance_identity(item: dict[str, Any]) -> tuple[Any, ...]:
    """Identity of one imported raw row, excluding volatile/enrichable fields.

    doc_id is deliberately excluded: an old importer may have used the Sheet
    row as a fallback document id while a newer importer can recover a stable
    primary-document id from the same source URL. That is a schema upgrade of
    the same raw row, not a second provenance record. Direct citations have
    no import coordinates; their URL and locator identify the evidence.
    """
    if item.get("source_url") and item.get("source_locator"):
        return ("direct_citation", item["source_url"], item["source_locator"])
    return (
        item.get("import_source"),
        item.get("spreadsheet_id"),
        item.get("sheet_name"),
        item.get("source_row"),
        item.get("original_source_url"),
        item.get("raw_snapshot_sha256"),
    )


def merge_provenance(existing: list[dict[str, Any]] | None, incoming: dict[str, Any]) -> list[dict[str, Any]]:
    by_identity: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in [*(existing or []), incoming]:
        key = provenance_identity(item)
        current = by_identity.get(key)
        if current is None:
            by_identity[key] = dict(item)
            continue

        merged = dict(current)
        for field, value in item.items():
            if merged.get(field) in (None, "") and value not in (None, ""):
                merged[field] = value

        current_doc = str(merged.get("doc_id") or "")
        incoming_doc = str(item.get("doc_id") or "")
        if current_doc.startswith("gsheet:") and incoming_doc and not incoming_doc.startswith("gsheet:"):
            merged["doc_id"] = incoming_doc

        times = [str(value) for value in (current.get("imported_at"), item.get("imported_at")) if value]
        if times:
            merged["imported_at"] = min(times)
        by_identity[key] = merged
    return sorted(by_identity.values(), key=lambda item: tuple("" if value is None else str(value) for value in provenance_identity(item)))


def same_import_origin(a: dict[str, Any], b: dict[str, Any]) -> bool:
    left = {provenance_identity(item) for item in (a.get("provenance") or [])}
    right = {provenance_identity(item) for item in (b.get("provenance") or [])}
    return bool(left & right)


@dataclass(frozen=True)
class Conflict:
    record_type: str
    key: str
    existing: dict[str, Any]
    incoming: dict[str, Any]
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "record_type": self.record_type,
            "key": self.key,
            "reason": self.reason,
            "existing": self.existing,
            "incoming": self.incoming,
        }


def validate_fact(record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    required = [
        "fact_id",
        "entity_id",
        "metric",
        "unit",
        "period_start",
        "period_end",
        "fiscal_year",
        "source_system",
        "source_doc_id",
        "source_url",
        "native_concept",
        "quality_flag",
    ]
    for field in required:
        if record.get(field) in (None, ""):
            errors.append(f"missing:{field}")
    if record.get("metric") not in CANONICAL_FACT_METRICS:
        errors.append(f"unsupported_metric:{record.get('metric')}")
    if record.get("metric") in DERIVED_METRICS:
        errors.append(f"derived_metric_in_canonical:{record.get('metric')}")
    if record.get("value") is None and not record.get("null_reason"):
        errors.append("null_without_reason")
    if record.get("value") == 0 and record.get("null_reason"):
        errors.append("zero_with_null_reason")
    return errors


def validate_provenance(record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    provenance = record.get("provenance")
    if not isinstance(provenance, list) or not provenance:
        return ["missing:provenance"]
    for idx, item in enumerate(provenance):
        if record.get("metric") and record.get("side") in ("supplier", "buyer", "industry") and item.get("source_locator") and item.get("source_url"):
            fields = ("doc_id", "source_locator", "source_url")
        else:
            fields = ("import_source", "spreadsheet_id", "sheet_name", "source_row", "imported_at", "original_source_url", "doc_id")
        for field in fields:
            if field not in item:
                errors.append(f"provenance[{idx}].missing:{field}")
    return errors


BACKLOG_NUMERIC_FIELDS = (
    "value", "new_orders_gross", "backlog_consumed", "cancellations", "fx_scope_adjustment",
    "nand_new_equipment_sales_share_pct", "nand_equipment_revenue_share_pct",
)
BACKLOG_OBSERVATION_FIELDS = (
    "company", "side", "metric", "end_market", "frequency", "period_start", "period_end",
    "published_at", "unit", "basis", "definition", "source_locator", "null_reason",
    "order_activity", *BACKLOG_NUMERIC_FIELDS,
)


def canonical_key(record_type: str, record: dict[str, Any]) -> str:
    if record_type == "fact":
        return "|".join(
            str(record.get(k) or "")
            for k in ("entity_id", "metric", "period_start", "period_end", "unit", "native_concept")
        )
    fields = {
        "event": ("event_id",),
        "project": ("project_id",),
        "facility": ("facility_id",),
        "commitment": ("commitment_id",),
        "backlog": ("record_id",),
    }.get(record_type, ("id",))
    return "|".join(str(record.get(k) or "") for k in fields)


def dedupe_or_conflict(
    record_type: str,
    existing_records: list[dict[str, Any]],
    incoming_records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, list[Conflict]]:
    index = {canonical_key(record_type, r): dict(r) for r in existing_records}
    duplicates = 0
    conflicts: list[Conflict] = []
    for incoming in incoming_records:
        key = canonical_key(record_type, incoming)
        current = index.get(key)
        if current is None:
            index[key] = incoming
            continue

        compare_fields = {
            "fact": ("value", "unit", "period_start", "period_end", "native_concept"),
            "event": ("event_type", "entity_id", "announcement_date", "status"),
            "project": ("entity_id", "project_name", "capex_plan", "capex_actual", "capacity_before", "capacity_after", "status"),
            "facility": ("entity_id", "facility_name", "fiscal_year", "book_value_total"),
            "commitment": ("entity_id", "customer_name", "commitment_type", "amount", "volume", "period_start", "period_end"),
            "backlog": ("entity_id", "fiscal_year", "segment", "orders_received", "order_backlog", "currency", *BACKLOG_OBSERVATION_FIELDS),
        }.get(record_type, ())
        equal = all(semantic_equal(current.get(field), incoming.get(field)) for field in compare_fields)
        if equal:
            duplicates += 1

            # The exact same archived raw row may be replayed after the schema
            # gains a new optional field. Backfill only missing values from
            # that identical source row; never use this path to combine
            # unrelated lower-priority evidence.
            if same_import_origin(current, incoming):
                for field, value in incoming.items():
                    if field == "provenance":
                        continue
                    if current.get(field) in (None, "") and value not in (None, ""):
                        current[field] = value
                current_doc = str(current.get("source_doc_id") or "")
                incoming_doc = str(incoming.get("source_doc_id") or "")
                if current_doc.startswith("gsheet:") and incoming_doc and not incoming_doc.startswith("gsheet:"):
                    current["source_doc_id"] = incoming_doc

            for p in incoming.get("provenance") or []:
                current["provenance"] = merge_provenance(current.get("provenance"), p)
            index[key] = current
            continue

        current_rank = source_rank(current.get("source_system"))
        incoming_rank = source_rank(incoming.get("source_system"))
        conflicts.append(
            Conflict(
                record_type=record_type,
                key=key,
                existing=current,
                incoming=incoming,
                reason=f"value_mismatch existing_priority={current_rank} incoming_priority={incoming_rank}",
            )
        )
    return list(index.values()), duplicates, conflicts


def ingest_primary_seeds(root: Path, rel: Path, *, dry_run: bool = False) -> dict[str, Any]:
    path = rel if rel.is_absolute() else root / rel
    raw = load_json(path, {}) or {}
    if raw.get("schema_version") != "company-ir-capex-seed.v1":
        raise ValueError(f"unsupported seed schema: {raw.get('schema_version')!r}")

    if not isinstance(raw.get("extracted_at"), str):
        raise ValueError("Company IR seed needs an extraction timestamp")
    source_count = len({str(item["source_ref"]) for item in raw.get("sources", [])})
    target_files = {
        "event": root / "data/canonical/events.jsonl",
        "project": root / "data/canonical/capex_projects.jsonl",
        "facility": root / "data/canonical/facilities.jsonl",
        "commitment": root / "data/canonical/customer_commitments.jsonl",
    }
    incoming_by_type: dict[str, list[dict[str, Any]]] = {kind: [] for kind in target_files}
    relative_source = path.relative_to(root) if path.is_relative_to(root) else path
    repo_root = ROOT
    with TemporaryDirectory(prefix="company-ir-seeds-") as directory:
        work = Path(directory)
        output = work / "seeds.json"
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "stg_company_ir__infrastructure_seeds", "--vars", json.dumps({
                 "company_ir_seed_input": str(path.resolve()),
                 "company_ir_seed_export": str(output),
                 "company_ir_seed_source_path": relative_source.as_posix(),
             })], cwd=repo_root / "dbt", check=True, stdout=sys.stderr,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "seeds.duckdb"),
                 "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
        )
        for item in load_json(output):
            kind, record = item["kind"], item["record"]
            if errors := validate_provenance(record):
                raise ValueError(f"{kind}: invalid provenance: {errors}")
            incoming_by_type[kind].append(record)

    results: dict[str, list[dict[str, Any]]] = {}
    conflicts: list[dict[str, Any]] = []
    duplicate_count = 0
    created_count = 0

    for record_type, target in target_files.items():
        existing = load_jsonl(target)
        merged, duplicates, found_conflicts = dedupe_or_conflict(record_type, existing, incoming_by_type[record_type])
        results[record_type] = merged
        duplicate_count += duplicates
        created_count += max(len(merged) - len(existing), 0)
        conflicts.extend(conflict.as_dict() for conflict in found_conflicts)

    report = {
        "schema_version": "company-ir-capex-seed-report.v1",
        "source_file": str(relative_source),
        "sources": source_count,
        "records_created": created_count,
        "duplicates": duplicate_count,
        "conflicts": len(conflicts),
        "event_count": len(results["event"]),
        "project_count": len(results["project"]),
        "facility_count": len(results["facility"]),
        "commitment_count": len(results["commitment"]),
    }

    if conflicts:
        if not dry_run:
            write_json(root / "data/conflicts/company_ir_seed_conflicts.json", conflicts)
        raise RuntimeError(json.dumps(report, ensure_ascii=False, sort_keys=True))

    if not dry_run:
        write_jsonl(target_files["event"], results["event"])
        write_jsonl(target_files["project"], results["project"])
        write_jsonl(target_files["facility"], results["facility"])
        write_jsonl(target_files["commitment"], results["commitment"])
        write_json(root / "data/raw/company_ir/capex_project_seed_v1_report.json", report)

    return report




# === Consolidated section: ingest_google_sheets ===
DEFAULT_SPREADSHEET_ID = "1lClRXXTUW8-yJtC_PxwvzQ03llC08nW6ovMzQMk5XDQ"
WorkbookRow = tuple[int, dict[str, Any], str | None]
ProjectedWorkbookRow = tuple[WorkbookRow, dict[str, Any]]

FINANCIAL_METRIC_ALIASES = {
    "revenue": "revenue", "revenue_mm": "revenue", "sales": "revenue", "net_sales": "revenue",
    "gross_profit": "gross_profit", "gross_profit_mm": "gross_profit",
    "operating_income": "operating_income", "operating_income_mm": "operating_income",
    "net_income": "net_income", "net_income_mm": "net_income",
    "operating_cf": "operating_cf", "operating_cf_mm": "operating_cf",
    "cash_flow_from_operations": "operating_cf",
    "investing_cf": "investing_cf", "investing_cf_mm": "investing_cf",
    "capex": "capex", "capex_mm": "capex", "latest_capex": "capex",
    "depreciation": "depreciation", "depreciation_mm": "depreciation",
    "ppe": "ppe", "ppe_mm": "ppe", "property_plant_equipment": "ppe",
    "construction_in_progress": "construction_in_progress",
    "construction_in_progress_mm": "construction_in_progress",
    "cip": "construction_in_progress", "cip_mm": "construction_in_progress",
    "rnd": "rnd", "r_d": "rnd", "research_and_development": "rnd",
    "inventory": "inventory", "inventory_mm": "inventory",
    "orders_received": "orders_received", "orders_received_mm": "orders_received",
    "order_backlog": "order_backlog", "backlog": "order_backlog", "backlog_mm": "order_backlog",
    "cash": "cash", "cash_mm": "cash", "debt": "debt", "debt_mm": "debt",
}


def _column_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    result = 0
    for ch in letters:
        result = result * 26 + (ord(ch) - 64)
    return result - 1


def _date_style_ids(zf: zipfile.ZipFile) -> set[int]:
    try:
        root = ET.fromstring(zf.read("xl/styles.xml"))
    except KeyError:
        return set()
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    custom = {}
    for fmt in root.findall("x:numFmts/x:numFmt", ns):
        try:
            custom[int(fmt.attrib["numFmtId"])] = fmt.attrib.get("formatCode", "")
        except (KeyError, ValueError):
            pass
    builtin_date_ids = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))
    date_styles: set[int] = set()
    xfs = root.find("x:cellXfs", ns)
    if xfs is None:
        return date_styles
    for idx, xf in enumerate(list(xfs)):
        num_fmt_id = int(xf.attrib.get("numFmtId", "0"))
        code = custom.get(num_fmt_id, "").lower()
        code_without_literals = re.sub(r'"[^"]*"', "", code)
        if num_fmt_id in builtin_date_ids or bool(re.search(r"[ymdhis]", code_without_literals)):
            date_styles.add(idx)
    return date_styles


def _excel_date(value: str) -> str:
    base = datetime(1899, 12, 30, tzinfo=timezone.utc)
    dt = base + timedelta(days=float(value))
    if abs(float(value) - int(float(value))) < 1e-9:
        return dt.date().isoformat()
    return dt.isoformat().replace("+00:00", "Z")


def read_xlsx_sheets(blob: bytes) -> list[dict[str, Any]]:
    zf = zipfile.ZipFile(io.BytesIO(blob))
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main", "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
    rel_ns = {"r": "http://schemas.openxmlformats.org/package/2006/relationships"}
    workbook = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rel_map = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels.findall("r:Relationship", rel_ns)}

    shared: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        for si in root.findall("x:si", ns):
            shared.append("".join(t.text or "" for t in si.iterfind(".//x:t", ns)))

    date_styles = _date_style_ids(zf)
    sheets: list[dict[str, Any]] = []
    for sheet_el in workbook.findall("x:sheets/x:sheet", ns):
        name = sheet_el.attrib["name"]
        rel_id = sheet_el.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"]
        target = rel_map[rel_id].lstrip("/")
        path = target if target.startswith("xl/") else f"xl/{target}"
        root = ET.fromstring(zf.read(path))
        parsed_rows: list[list[Any]] = []
        max_col = 0
        for row_el in root.findall("x:sheetData/x:row", ns):
            cells: dict[int, Any] = {}
            for c in row_el.findall("x:c", ns):
                ref = c.attrib.get("r", "A1")
                col = _column_index(ref)
                max_col = max(max_col, col + 1)
                cell_type = c.attrib.get("t")
                style_id = int(c.attrib.get("s", "0"))
                inline = c.find("x:is", ns)
                v = c.find("x:v", ns)
                value: Any = None
                if inline is not None:
                    value = "".join(t.text or "" for t in inline.iterfind(".//x:t", ns))
                elif v is not None:
                    raw = v.text or ""
                    if cell_type == "s":
                        try:
                            value = shared[int(raw)]
                        except (ValueError, IndexError):
                            value = raw
                    elif cell_type == "b":
                        value = raw == "1"
                    elif cell_type in {"str", "inlineStr"}:
                        value = raw
                    elif style_id in date_styles and raw:
                        try:
                            value = _excel_date(raw)
                        except ValueError:
                            value = raw
                    else:
                        number = coerce_number(raw)
                        value = number if number is not None else raw
                cells[col] = value
            if cells:
                width = max(max_col, max(cells) + 1)
                row = [None] * width
                for col, value in cells.items():
                    row[col] = value
                parsed_rows.append(row)
        width = max((len(row) for row in parsed_rows), default=0)
        rows = [row + [None] * (width - len(row)) for row in parsed_rows]
        sheets.append({"name": name, "rows": rows})
    return sheets


def prepare_xlsx(blob: bytes, *, spreadsheet_id: str, imported_at: str, source_name: str) -> tuple[dict[str, Any], WorkbookTables]:
    sheets = read_xlsx_sheets(blob)
    tables = _workbook_tables(sheets)
    for sheet, classification in zip(sheets, tables[-1], strict=True):
        sheet["classification"] = classification

    binary_digest = hashlib.sha256(blob).hexdigest()
    semantic_bytes = json.dumps(sheets, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    semantic_digest = hashlib.sha256(semantic_bytes).hexdigest()
    return {
        "schema_version": "google-sheets-raw.v1",
        "spreadsheet_id": spreadsheet_id,
        "source_name": source_name,
        "imported_at": imported_at,
        "source_sha256": semantic_digest,
        "source_binary_sha256": binary_digest,
        "sheets": sheets,
    }, tables


def fetch_google_sheet_xlsx(spreadsheet_id: str, token: str | None = None) -> bytes:
    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/export?format=xlsx"
    headers = {"User-Agent": "semiconductor-earnings-model/0.1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        hint = " Set GOOGLE_OAUTH_ACCESS_TOKEN for a private Sheet." if exc.code in {401, 403} else ""
        raise RuntimeError(f"Google Sheets export failed: HTTP {exc.code}.{hint}") from exc


def _get(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        key = normalize_header(name)
        if key in row and row[key] is not None:
            return row[key]
    return None


def _source_url(row: dict[str, Any]) -> str | None:
    return _get(row, "source_url", "url", "original_source_url", "source")


def _provenance(snapshot: dict[str, Any], sheet: str, source_row: int, row: dict[str, Any]) -> dict[str, Any]:
    original_url = _source_url(row)
    import_record_id = f"gsheet:{snapshot['spreadsheet_id']}:{sheet}:{source_row}"
    doc_id = _get(row, "source_doc_id", "doc_id", "accession", "edinet_doc_id")
    if doc_id is None and original_url:
        doc_id = "urlsha256:" + hashlib.sha256(str(original_url).encode("utf-8")).hexdigest()
    if doc_id is None:
        doc_id = import_record_id
    return {
        "import_source": "google_sheets" if snapshot.get("source_name") == "google_sheets" else "xlsx_import",
        "spreadsheet_id": snapshot.get("spreadsheet_id"),
        "sheet_name": sheet,
        "source_row": source_row,
        "imported_at": snapshot.get("imported_at"),
        "original_source_url": original_url,
        "doc_id": str(doc_id),
        "import_record_id": import_record_id,
        "raw_snapshot_sha256": snapshot.get("source_sha256"),
    }


def _source_system(row: dict[str, Any], snapshot: dict[str, Any]) -> str:
    explicit = _get(row, "source_system", "source_type")
    text = str(explicit or "").lower()
    url = str(_source_url(row) or "").lower()
    if "sec.gov" in url or "edgar" in text:
        return "sec_edgar"
    if "edinet" in url or "edinet" in text:
        return "edinet"
    if url and any(x in url for x in ("investor", "ir.", "/ir/", "newsrelease", "coherent.com", "jx-nmm.com", "kioxia", "intc.com", "micron.com", "tsmc.com")):
        return "company_ir"
    return "google_sheets" if snapshot.get("source_name") == "google_sheets" else "xlsx_import"


def _entity_from_row(
    item: WorkbookRow, issuer: dict[str, Any], snapshot: dict[str, Any], sheet_name: str,
) -> dict[str, Any]:
    source_row, row, entity_id = item
    return {
        **issuer, "entity_id": entity_id, "id": entity_id, "name": issuer["company_name"],
        "provenance": [_provenance(snapshot, sheet_name, source_row, row)],
    }


def _merge_entities(existing: dict[str, Any], incoming: dict[str, Any], conflicts: list[dict[str, Any]]) -> dict[str, Any]:
    out = dict(existing)
    out.setdefault("entity_id", out.get("id"))
    out.setdefault("id", out.get("entity_id"))
    if out.get("name") and not out.get("company_name"):
        out["company_name"] = out["name"]
    if out.get("company_name") and not out.get("name"):
        out["name"] = out["company_name"]
    for field in ("company_name", "name", "ticker", "security_code", "cik", "edinet_code", "country", "currency", "role"):
        old, new = out.get(field), incoming.get(field)
        if old in (None, "") and new not in (None, ""):
            out[field] = new
        elif new not in (None, "") and old not in (None, "") and str(old) != str(new):
            if field in {"company_name", "name"}:
                aliases = set(out.get("aliases") or [])
                aliases.add(str(new))
                out["aliases"] = sorted(aliases)
            elif field == "ticker":
                aliases = set(out.get("ticker_aliases") or [])
                aliases.add(str(new))
                out["ticker_aliases"] = sorted(aliases)
            elif field == "security_code":
                aliases = set(out.get("security_codes") or [])
                aliases.add(str(new))
                out["security_codes"] = sorted(aliases)
            elif field == "role":
                roles = set(out.get("role_aliases") or [])
                roles.add(str(new))
                out["role_aliases"] = sorted(roles)
            else:
                conflicts.append({"record_type": "entity", "key": out.get("entity_id"), "field": field, "existing": old, "incoming": new})
    memberships = list(out.get("index_membership") or [])
    for item in incoming.get("index_membership") or []:
        if item not in memberships:
            memberships.append(item)
    out["index_membership"] = sorted(memberships, key=lambda x: (str(x.get("index_name")), str(x.get("as_of_date")), str(x.get("security_ticker_or_code"))))
    provenance = list(out.get("provenance") or [])
    for item in incoming.get("provenance") or []:
        provenance = merge_provenance(provenance, item)
    out["provenance"] = provenance
    return out


def _fact_records(
    name: str, rows: list[WorkbookRow], fact_inputs: dict[int, list[dict[str, Any]]],
    snapshot: dict[str, Any], invalid: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for source_row, row, entity_id in rows:
        source_url = _source_url(row)
        source_system = _source_system(row, snapshot)
        provenance = _provenance(snapshot, name, source_row, row)

        for item in fact_inputs.get(source_row, []):
            header = item["header"]
            if header is not None and item["value"] is None:
                invalid.append({"sheet": name, "row": source_row, "errors": [f"non_numeric:{header}"], "value": item["raw"]})
                continue
            rec = _make_fact(
                entity_id, item["metric"], item["value"], item["unit"], item["period_start"], item["period_end"],
                item["fiscal_year"], item["period_type"], source_system, source_url, item["native"], provenance, row,
            )
            errs = validate_fact(rec)
            if errs:
                invalid.append({"sheet": name, "row": source_row, "errors": errs, "record": rec})
            else:
                out.append(rec)
    return out


def _make_fact(entity_id: str | None, metric: str, value: Any, unit: Any, period_start: str | None, period_end: str | None, fiscal_year: int | None, period_type: Any, source_system: str, source_url: str | None, native: Any, provenance: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    quality = _get(row, "quality_flag", "status") or "imported_unverified"
    source_doc_id = _get(row, "source_doc_id", "doc_id", "accession", "edinet_doc_id") or provenance["doc_id"]
    return {
        "fact_id": "fact:" + stable_hash([entity_id, metric, period_start, period_end, unit, native]),
        "entity_id": entity_id, "metric": metric, "value": value, "unit": unit,
        "period_start": period_start, "period_end": period_end, "fiscal_year": fiscal_year,
        "period_type": period_type, "source_system": source_system,
        "source_doc_id": str(source_doc_id) if source_doc_id is not None else None,
        "source_url": source_url, "native_concept": native,
        "accounting_standard": _get(row, "accounting_standard"),
        "quality_flag": quality, "null_reason": _get(row, "null_reason"),
        "provenance": [provenance],
    }


def _event_and_project_records(name: str, rows: list[ProjectedWorkbookRow], snapshot: dict[str, Any], invalid: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    events, projects = [], []
    for (source_row, row, entity_id), projection in rows:
        event_type = projection["event_type"]
        record = projection["event"]
        if entity_id is None or event_type is None:
            invalid.append({"sheet": name, "row": source_row, "errors": ["missing entity_id or recognized event_type"], "record": row})
            continue
        if record is None:
            raise ValueError(f"Missing dbt event projection: {name}:{source_row}")

        provenance = _provenance(snapshot, name, source_row, row)
        event_id = str(_get(row, "event_id") or f"event:{stable_hash([entity_id, event_type, _get(row, 'announcement_date'), _get(row, 'project_name'), source_row, name])}")
        identity = {
            "event_id": event_id, "entity_id": entity_id, "event_type": event_type,
            "source_system": _source_system(row, snapshot),
            "source_doc_id": str(_get(row, "source_doc_id", "doc_id") or provenance["doc_id"]),
            "source_url": _source_url(row), "provenance": [provenance],
        }
        if projection["emit_event"]:
            events.append({**record, **identity})

        if (project := projection["project"]) is not None:
            events_fields = ("announcement_date", "period_start", "period_end", "status", "quality_flag")
            projects.append({
                **project, **identity, **{field: record[field] for field in events_fields},
                "project_id": str(_get(row, "project_id") or event_id.replace("event:", "project:")),
                "project_name": project["project_name"] or event_id,
            })
    return events, projects


def _inventory_records(
    sheet_name: str, rows: list[ProjectedWorkbookRow], snapshot: dict[str, Any], invalid: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    out = []
    for (source_row, row, entity_id), projection in rows:
        kind = projection["kind"]
        if projection["skip"]:
            continue
        record = projection["record"]
        if record is None:
            field = {"facility": "facility_name", "commitment": "customer_name", "backlog": "fiscal_year"}[kind]
            invalid.append({"sheet": sheet_name, "row": source_row, "errors": [f"missing entity_id/{field}"]})
            continue
        id_name = f"{kind}_id"
        if kind == "facility":
            key = [entity_id, record["facility_name"], record["location"]]
        elif kind == "backlog":
            id_name = "record_id"
            key = [entity_id, record["fiscal_year"], _get(row, "segment")]
            record = {**record, **projection["observation"]}
        else:
            key = [entity_id, record["customer_name"], projection["key_type"], _get(row, "period_start"), _get(row, "period_end")]
        provenance = _provenance(snapshot, sheet_name, source_row, row)
        out.append({
            **record, id_name: str(_get(row, id_name) or f"{kind}:{stable_hash(key)}"),
            "entity_id": entity_id, "source_system": _source_system(row, snapshot),
            "source_doc_id": str(_get(row, "source_doc_id", "doc_id") or provenance["doc_id"]),
            "source_url": _source_url(row), "provenance": [provenance],
        })
    return out


def _capacity_metric_records(
    name: str,
    rows: list[ProjectedWorkbookRow],
    snapshot: dict[str, Any],
    invalid: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    facts: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    projects: list[dict[str, Any]] = []

    for (source_row, row, entity_id), projection in rows:
        as_of_date = projection["as_of"]
        metric_label = projection["metric_label"]
        unit = projection["unit"]
        source_url = _source_url(row)
        source_system = _source_system(row, snapshot)
        provenance = _provenance(snapshot, name, source_row, row)
        source_doc_id = str(_get(row, "source_doc_id", "doc_id") or provenance["doc_id"])

        if entity_id is None or as_of_date is None or metric_label is None:
            invalid.append({
                "sheet": name, "row": source_row,
                "errors": ["missing entity_id/as_of_date/metric"], "record": row,
            })
            continue

        business, site = projection["business"], projection["site"]
        native_prefix = ":".join(
            part for part in ("capacity_metric", str(business or ""), str(site or ""), str(metric_label)) if part
        )
        for fact in projection["facts"]:
            rec = _make_fact(
                entity_id, fact["metric"], fact["value"], fact["unit"], as_of_date, as_of_date,
                projection["fiscal_year"], "point_in_time", source_system, source_url,
                native_prefix + fact["suffix"], provenance, row,
            )
            if errs := validate_fact(rec):
                invalid.append({"sheet": name, "row": source_row, "errors": errs, "record": rec})
            else:
                facts.append(rec)

        target = projection["expansion"]
        if target is None:
            continue

        capacity_id = str(
            _get(row, "capacity_id")
            or f"capacity:{stable_hash([entity_id, business, site, metric_label, as_of_date, _get(row, 'target_date')])}"
        )
        project_name = " / ".join(str(x) for x in (business, site, metric_label) if x) or capacity_id
        event = {
            "event_id": capacity_id,
            "entity_id": entity_id,
            "event_type": "capacity_expansion",
            "announcement_date": as_of_date,
            "period_start": as_of_date,
            "period_end": target["target_date"],
            "project_name": project_name,
            "status": "capacity_target_disclosed",
            "evidence_text": target["evidence"],
            "source_system": source_system,
            "source_doc_id": source_doc_id,
            "source_url": source_url,
            "quality_flag": target["quality_flag"],
            "provenance": [provenance],
        }
        events.append(event)
        projects.append({
            "project_id": capacity_id,
            "event_id": capacity_id,
            "event_type": "capacity_expansion",
            "entity_id": entity_id,
            "project_name": project_name,
            "product": business,
            "technology": None,
            "facility_id": None,
            "location": site,
            "announcement_date": as_of_date,
            "period_start": as_of_date,
            "period_end": target["target_date"],
            "capex_plan": None,
            "capex_actual": None,
            "currency": None,
            "capacity_metric": metric_label,
            "capacity_before": target["before"],
            "capacity_after": target["after"],
            "capacity_change": target["change"],
            "capacity_unit": unit,
            "planned_start": None,
            "production_start": None,
            "demand_evidence": target["evidence"],
            "customer_commitment": None,
            "orders_backlog_reference": None,
            "funding_source": None,
            "subsidy": None,
            "debt": None,
            "customer_deposit": None,
            "status": "capacity_target_disclosed",
            "source_system": source_system,
            "source_doc_id": source_doc_id,
            "source_url": source_url,
            "quality_flag": target["quality_flag"],
            "provenance": [provenance],
        })

    return facts, events, projects


WorkbookTables = tuple[
    dict[int, list[WorkbookRow]], dict[tuple[int, int], dict[str, Any]],
    dict[int, dict[int, list[dict[str, Any]]]],
    dict[int, list[ProjectedWorkbookRow]],
    dict[int, list[ProjectedWorkbookRow]],
    dict[int, list[ProjectedWorkbookRow]],
    dict[tuple[int, int], dict[str, Any]],
    list[str],
]


def _workbook_tables(sheets: list[dict[str, Any]]) -> WorkbookTables:
    tables = []
    for sheet in sheets:
        raw = sheet.get("rows") or [[]]
        tables.append({
            "name": normalize_header(sheet.get("name", "")),
            "headers": [normalize_header(value) for value in raw[0]],
            "cells": [[blank_to_none(value) for value in row] for row in raw[1:]],
        })
    if not tables:
        return {}, {}, {}, {}, {}, {}, {}, []
    with TemporaryDirectory(prefix="sheets-tables-") as temp:
        work = Path(temp)
        source, output = work / "workbook.json", work / "tables.json"
        source.write_text(json.dumps(tables, ensure_ascii=False), encoding="utf-8")
        run_dbt(work, "run-operation", "export_google_sheets_tables", "--args",
                json.dumps({"source": str(source), "output": str(output),
                            "aliases": FINANCIAL_METRIC_ALIASES, "derived_metrics": sorted(DERIVED_METRICS),
                            "event_types": sorted(CANONICAL_EVENT_TYPES),
                            "backlog_fields": BACKLOG_OBSERVATION_FIELDS, "backlog_numeric_fields": BACKLOG_NUMERIC_FIELDS}),
                stdout=sys.stderr,
                env={"DBT_SEND_ANONYMOUS_USAGE_STATS": "false"})
        projection, = json.loads(output.read_text(encoding="utf-8"))
    rows: dict[int, list[WorkbookRow]] = defaultdict(list)
    memberships: dict[tuple[int, int], dict[str, Any]] = {}
    fact_inputs: dict[int, dict[int, list[dict[str, Any]]]] = defaultdict(dict)
    project_events: dict[int, list[ProjectedWorkbookRow]] = defaultdict(list)
    capacity_rows: dict[int, list[ProjectedWorkbookRow]] = defaultdict(list)
    inventory_rows: dict[int, list[ProjectedWorkbookRow]] = defaultdict(list)
    issuers: dict[tuple[int, int], dict[str, Any]] = {}
    for item in projection["rows"]:
        sheet, source_row, row = item["sheet"], item["source_row"], item["row"]
        value = item["entity_value"]
        record = (source_row, row, item["entity_prefix"] + str(value) if value is not None else None)
        rows[sheet].append(record)
        if inventory := item["inventory"]:
            inventory_rows[sheet].append((record, inventory))
        if event := item["project_event"]:
            project_events[sheet].append((record, event))
        if capacity := item["capacity_metrics"]:
            capacity_rows[sheet].append((record, capacity))
        if facts := item["facts"]:
            fact_inputs[sheet][source_row] = facts
        if issuer := item["issuer"]:
            issuers[sheet, source_row] = issuer
        if membership := item["membership"]:
            memberships[sheet, source_row] = {
                "company_name": item["company_name"],
                "membership": membership,
            }
    return rows, memberships, fact_inputs, project_events, capacity_rows, inventory_rows, issuers, projection["classifications"]


def archived_membership_exclusions(root: Path) -> set[tuple[str, str]]:
    policy = load_json(root / "data/registry/indexes.json", {}) or {}
    return {(entry["index_name"], entry["source_url"]) for entry in policy.get("archived_membership_exclusions", [])}


def build_import(snapshot: dict[str, Any], *, root: Path = ROOT, tables: WorkbookTables | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    invalid: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    sheets = snapshot.get("sheets") or []
    table_rows, membership_rows, financial_rows, project_events, capacity_rows, inventory_rows, issuers, classifications = (
        _workbook_tables(sheets) if tables is None else tables
    )

    legacy = load_json(root / "data/primary/entities.json", {"entities": []}) or {"entities": []}
    registry_existing = load_json(root / "data/registry/entities.json", {"entities": []}) or {"entities": []}
    excluded_memberships = archived_membership_exclusions(root)
    entities_by_id: dict[str, dict[str, Any]] = {}
    sheet_entity_ids = {
        entity_id
        for i, sheet in enumerate(sheets)
        if normalize_header(sheet.get("name", "")) in {"issuer_master", "company_master"}
        for _, _, entity_id in table_rows.get(i, [])
        if entity_id
    }
    for source_idx, source in enumerate((legacy.get("entities", []), registry_existing.get("entities", []))):
        for item in source:
            entity_id = str(item.get("entity_id") or item.get("id") or "")
            if source_idx == 0 and ":" not in entity_id and item.get("ticker"):
                candidate = f"US:{item['ticker']}"
                if candidate in sheet_entity_ids:
                    entity_id = candidate
            if not entity_id:
                continue
            normalized = dict(item)
            original_id = str(item.get("entity_id") or item.get("id") or "")
            normalized["entity_id"] = entity_id
            normalized["id"] = entity_id
            if original_id and original_id != entity_id:
                normalized["legacy_ids"] = sorted(set((normalized.get("legacy_ids") or []) + [original_id]))
            normalized.setdefault("company_name", normalized.get("name"))
            normalized.setdefault("name", normalized.get("company_name"))
            normalized.setdefault("index_membership", [])
            normalized.setdefault("provenance", [])
            entities_by_id[entity_id] = _merge_entities(entities_by_id.get(entity_id, {"entity_id": entity_id, "id": entity_id}), normalized, conflicts)

    facts: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    projects: list[dict[str, Any]] = []
    facilities: list[dict[str, Any]] = []
    commitments: list[dict[str, Any]] = []
    backlog: list[dict[str, Any]] = []
    derived_source_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for sheet_index, sheet in enumerate(sheets):
        name = sheet.get("name", "")
        normalized = normalize_header(name)
        rows = table_rows.get(sheet_index, [])

        if normalized in {"issuer_master", "company_master"}:
            for item in rows:
                issuer = issuers.get((sheet_index, item[0]))
                if issuer is None:
                    invalid.append({"sheet": name, "row": item[0], "errors": ["missing entity_id"]})
                    continue
                entity = _entity_from_row(item, issuer, snapshot, name)
                key = entity["entity_id"]
                entities_by_id[key] = _merge_entities(entities_by_id.get(key, {"entity_id": key, "id": key}), entity, conflicts)
        elif normalized in {"index_membership", "us_index_master"}:
            for source_row, row, entity_id in rows:
                if not entity_id:
                    continue
                membership = membership_rows[sheet_index, source_row]
                index = membership["membership"]
                if (_norm(index.get("index_name")), _norm(index.get("source_url"))) in excluded_memberships:
                    continue
                current = entities_by_id.get(entity_id, {
                    "entity_id": entity_id, "id": entity_id,
                    "company_name": membership["company_name"], "name": membership["company_name"],
                    "index_membership": [], "provenance": [],
                })
                shell = {
                    "entity_id": entity_id, "id": entity_id,
                    "index_membership": [membership["membership"]],
                    "provenance": [_provenance(snapshot, name, source_row, row)],
                }
                entities_by_id[entity_id] = _merge_entities(current, shell, conflicts)
        elif normalized in {"financials", "annual_financials", "latest_capex"}:
            facts.extend(_fact_records(name, rows, financial_rows.get(sheet_index, {}), snapshot, invalid))
        elif normalized in {"capex_events", "capex_plans", "project_capex", "capex_projects", "project_lifecycle"}:
            e, p = _event_and_project_records(name, project_events.get(sheet_index, []), snapshot, invalid)
            events.extend(e)
            projects.extend(p)
        elif normalized in {"facilities", "demand_commitments", "customer_commitments", "main_customers", "orders_backlog"}:
            ledger_rows = _inventory_records(name, inventory_rows.get(sheet_index, []), snapshot, invalid)
            destination = {"facilities": facilities, "orders_backlog": backlog}.get(normalized, commitments)
            destination.extend(ledger_rows)
        elif normalized == "capacity_metrics":
            capacity_facts, capacity_events, capacity_projects = _capacity_metric_records(
                name, capacity_rows.get(sheet_index, []), snapshot, invalid
            )
            facts.extend(capacity_facts)
            events.extend(capacity_events)
            projects.extend(capacity_projects)
        elif classifications[sheet_index] == "derived":
            derived_source_rows[name] = [{"source_row": n, **row} for n, row, _ in rows]

    existing_sets = {
        "fact": load_jsonl(root / "data/canonical/facts.jsonl"),
        "event": load_jsonl(root / "data/canonical/events.jsonl"),
        "project": load_jsonl(root / "data/canonical/capex_projects.jsonl"),
        "facility": load_jsonl(root / "data/canonical/facilities.jsonl"),
        "commitment": load_jsonl(root / "data/canonical/customer_commitments.jsonl"),
        "backlog": load_jsonl(root / "data/canonical/orders_backlog.jsonl"),
    }
    incoming_sets = {"fact": facts, "event": events, "project": projects, "facility": facilities, "commitment": commitments, "backlog": backlog}
    final_sets: dict[str, list[dict[str, Any]]] = {}
    duplicate_count = 0
    for record_type, incoming in incoming_sets.items():
        merged, duplicates, found_conflicts = dedupe_or_conflict(record_type, existing_sets[record_type], incoming)
        final_sets[record_type] = merged
        duplicate_count += duplicates
        conflicts.extend(c.as_dict() for c in found_conflicts)

    for record_type, records in incoming_sets.items():
        for record in records:
            errs = validate_provenance(record)
            if errs:
                invalid.append({"record_type": record_type, "key": canonical_key(record_type, record), "errors": errs})

    enrichment = load_json(root / "data/registry/entity_enrichment.json", {"entities": []}) or {"entities": []}
    for item in enrichment.get("entities", []):
        entity_id = str(item.get("entity_id") or item.get("id") or "")
        if not entity_id:
            continue
        normalized = dict(item)
        normalized.setdefault("id", entity_id)
        normalized.setdefault("company_name", normalized.get("name"))
        normalized.setdefault("name", normalized.get("company_name"))
        normalized.setdefault("index_membership", [])
        normalized.setdefault("provenance", [])
        entities_by_id[entity_id] = _merge_entities(entities_by_id.get(entity_id, {"entity_id": entity_id, "id": entity_id}), normalized, conflicts)

    registry = {
        **registry_existing,
        "schema_version": "semiconductor-entity-registry.v2",
        "source_policy": "Primary filings/IR outrank canonical existing records; imported spreadsheet values never overwrite conflicting primary data.",
        "entities": sorted(entities_by_id.values(), key=lambda x: str(x.get("entity_id"))),
    }
    classification = [{"sheet_name": s.get("name"), "classification": classification, "rows_read": max(len(s.get("rows") or []) - 1, 0)}
                      for s, classification in zip(sheets, classifications, strict=True)]
    report = {
        "schema_version": "google-sheets-import-report.v1",
        "spreadsheet_id": snapshot.get("spreadsheet_id"), "source_sha256": snapshot.get("source_sha256"),
        "sheets_read": len(sheets), "rows_read": sum(max(len(s.get("rows") or []) - 1, 0) for s in sheets),
        "facts_created": len(facts), "events_created": len(events), "projects_created": len(projects),
        "facilities_created": len(facilities), "commitments_created": len(commitments),
        "backlog_rows_created": len(backlog), "duplicates": duplicate_count,
        "conflicts": len(conflicts), "invalid_rows": len(invalid), "sheet_classification": classification,
    }
    payload = {
        "registry": registry, "facts": final_sets["fact"], "events": final_sets["event"],
        "projects": final_sets["project"], "facilities": final_sets["facility"],
        "commitments": final_sets["commitment"], "backlog": final_sets["backlog"],
        "derived_source_rows": dict(derived_source_rows), "conflicts": conflicts,
        "invalid": invalid, "report": report,
    }
    return report, payload


def persist_import(snapshot: dict[str, Any], payload: dict[str, Any], *, root: Path = ROOT, raw_blob: bytes | None = None) -> None:
    digest = snapshot.get("source_sha256") or stable_hash(snapshot, 64)
    raw_dir = root / "data/raw/google_sheets_import" / str(snapshot.get("spreadsheet_id")) / str(digest)
    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest = raw_dir / "source_manifest.json"
    if raw_blob is not None:
        (raw_dir / "source.xlsx").write_bytes(raw_blob)
    if not manifest.exists():
        write_json(manifest, {
            "schema_version": "google-sheets-raw-manifest.v1",
            "spreadsheet_id": snapshot.get("spreadsheet_id"), "source_name": snapshot.get("source_name"),
            "source_sha256": snapshot.get("source_sha256"),
            "source_binary_sha256": snapshot.get("source_binary_sha256"),
            "imported_at": snapshot.get("imported_at"),
            "sheet_names": [sheet.get("name") for sheet in snapshot.get("sheets", [])],
            "rows_read": sum(max(len(sheet.get("rows") or []) - 1, 0) for sheet in snapshot.get("sheets", [])),
            "native_archive": "source.xlsx",
        })
    write_json(raw_dir / "import_report.json", payload["report"])
    write_json(root / "data/registry/entities.json", payload["registry"])
    write_jsonl(root / "data/canonical/facts.jsonl", payload["facts"])
    write_jsonl(root / "data/canonical/events.jsonl", payload["events"])
    write_jsonl(root / "data/canonical/capex_projects.jsonl", payload["projects"])
    write_jsonl(root / "data/canonical/facilities.jsonl", payload["facilities"])
    write_jsonl(root / "data/canonical/customer_commitments.jsonl", payload["commitments"])
    write_jsonl(root / "data/canonical/orders_backlog.jsonl", payload["backlog"])
    write_json(root / "data/derived/imported_sheet_derived_rows.json", payload["derived_source_rows"])
    if payload["conflicts"]:
        write_json(root / "data/conflicts/google_sheets_import_conflicts.json", payload["conflicts"])
    if payload["invalid"]:
        write_json(root / "data/conflicts/google_sheets_invalid_rows.json", payload["invalid"])


def main_ingest_google_sheets(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import Google Sheets CapEx DB into canonical Semiconductor Infrastructure Ledger.")
    parser.add_argument("--spreadsheet-id", default=DEFAULT_SPREADSHEET_ID)
    parser.add_argument("--xlsx", type=Path, help="Optional local XLSX source, used for archived workbook imports such as v0.4.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-conflicts", action="store_true", help="Persist non-conflicting records while reporting conflicts. Default is fail-closed.")
    args = parser.parse_args(argv)

    imported_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if args.xlsx:
        blob = args.xlsx.read_bytes()
        source_name = "google_sheets" if args.spreadsheet_id == DEFAULT_SPREADSHEET_ID else "xlsx_import"
    else:
        token = os.getenv("GOOGLE_OAUTH_ACCESS_TOKEN") or os.getenv("GOOGLE_SHEETS_BEARER_TOKEN")
        blob = fetch_google_sheet_xlsx(args.spreadsheet_id, token)
        source_name = "google_sheets"
    snapshot, tables = prepare_xlsx(blob, spreadsheet_id=args.spreadsheet_id, imported_at=imported_at, source_name=source_name)

    raw_dir = (
        args.root / "data/raw/google_sheets_import" / args.spreadsheet_id / snapshot["source_sha256"]
    )
    manifest_path, archive_path = raw_dir / "source_manifest.json", raw_dir / "source.xlsx"
    if manifest_path.exists() or archive_path.exists():
        archived = load_json(manifest_path)
        if not (
            isinstance(archived, dict)
            and archived.get("schema_version") == "google-sheets-raw-manifest.v1"
            and archived.get("spreadsheet_id") == args.spreadsheet_id
            and archived.get("source_sha256") == snapshot["source_sha256"]
            and archived.get("native_archive") == "source.xlsx"
            and isinstance(archived.get("imported_at"), str) and archived["imported_at"]
            and archive_path.is_file()
            and hashlib.sha256(archive_path.read_bytes()).hexdigest() == archived.get("source_binary_sha256")
        ):
            print("Existing Sheets archive is incomplete or does not match its manifest; restore the original archive before replaying.", file=sys.stderr)
            return 4
        # Equivalent exports can have different ZIP metadata. Keep the original evidence.
        snapshot["imported_at"] = archived["imported_at"]
        blob = None

    report, payload = build_import(snapshot, root=args.root, tables=tables)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))

    if report["conflicts"] and not args.allow_conflicts:
        if not args.dry_run:
            write_json(args.root / "data/conflicts/google_sheets_import_conflicts.json", payload["conflicts"])
        return 2
    if report["invalid_rows"]:
        if not args.dry_run:
            write_json(args.root / "data/conflicts/google_sheets_invalid_rows.json", payload["invalid"])
        return 3
    if not args.dry_run:
        persist_import(snapshot, payload, root=args.root, raw_blob=blob)
    return 0


# === Consolidated section: validate_canonical ===
DATASETS = {
    "fact": "data/canonical/facts.jsonl",
    "event": "data/canonical/events.jsonl",
    "project": "data/canonical/capex_projects.jsonl",
    "facility": "data/canonical/facilities.jsonl",
    "commitment": "data/canonical/customer_commitments.jsonl",
    "backlog": "data/canonical/orders_backlog.jsonl",
}


def validate(root: Path = ROOT) -> dict[str, Any]:
    errors: list[str] = []
    counts: dict[str, int] = {}
    for record_type, rel in DATASETS.items():
        records = load_jsonl(root / rel)
        counts[record_type] = len(records)
        keys = [canonical_key(record_type, row) for row in records]
        dupes = [key for key, count in Counter(keys).items() if count > 1]
        if dupes:
            errors.append(f"{record_type}: duplicate keys: {dupes[:10]}")
        for row in records:
            if record_type == "fact":
                for err in validate_fact(row):
                    errors.append(f"fact:{row.get('fact_id')}:{err}")
                if row.get("metric") in DERIVED_METRICS:
                    errors.append(f"fact:{row.get('fact_id')}:derived metric in canonical")
            if record_type == "backlog" and row.get("order_activity") is not None:
                if (row["order_activity"] != "production_order_received"
                        or row.get("metric") != "new_orders" or row.get("basis") != "reported"
                        or not row.get("period_start") or not row.get("period_end")
                        or not row.get("published_at") or not row.get("source_url")):
                    errors.append(f"backlog:{row.get('record_id')}:invalid order activity evidence")
            for err in validate_provenance(row):
                errors.append(f"{record_type}:{canonical_key(record_type, row)}:{err}")
            if row.get("value") is None and row.get("null_reason") is None and record_type == "fact":
                errors.append(f"fact:{row.get('fact_id')}:NULL without null_reason")
    registry = load_json(root / "data/registry/entities.json", {"entities": []}) or {"entities": []}
    entity_ids = [str(x.get("entity_id") or x.get("id") or "") for x in registry.get("entities", [])]
    if len(entity_ids) != len(set(entity_ids)):
        errors.append("entity registry contains duplicate entity_id")
    return {"status": "PASS" if not errors else "FAIL", "counts": counts, "entity_count": len(entity_ids), "errors": errors}


def _projection_snapshot(projection: dict[str, list[list[Any]]], spreadsheet_id: str = "canonical-regenerated") -> dict[str, Any]:
    body = json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema_version": "google-sheets-raw.v1",
        "spreadsheet_id": spreadsheet_id,
        "source_name": "google_sheets",
        "imported_at": "1970-01-01T00:00:00Z",
        "source_sha256": hashlib.sha256(body).hexdigest(),
        "sheets": [{"name": name, "classification": "projection", "rows": rows} for name, rows in projection.items()],
    }


def _signature(record_type: str, row: dict[str, Any]) -> tuple[Any, ...]:
    if record_type == "fact":
        return (canonical_key(record_type, row), row.get("value"), row.get("unit"))
    if record_type == "event":
        return (row.get("event_id"), row.get("entity_id"), row.get("event_type"), row.get("announcement_date"), row.get("status"))
    if record_type == "project":
        plan = row.get("capex_plan") or {}
        return (row.get("project_id"), row.get("entity_id"), row.get("event_type"), row.get("project_name"), plan.get("low"), plan.get("high"), row.get("capacity_before"), row.get("capacity_after"), row.get("status"))
    if record_type == "facility":
        return (row.get("facility_id"), row.get("entity_id"), row.get("facility_name"), row.get("fiscal_year"))
    if record_type == "commitment":
        return (row.get("commitment_id"), row.get("entity_id"), row.get("customer_name"), row.get("commitment_type"), row.get("amount"), row.get("volume"))
    if record_type == "backlog":
        return tuple(row.get(key) for key in ("record_id", "entity_id", "fiscal_year", "segment",
            "orders_received", "order_backlog", "currency", *BACKLOG_OBSERVATION_FIELDS))
    raise KeyError(record_type)


def validate_round_trip(
    root: Path = ROOT, *, projection: dict[str, list[list[Any]]] | None = None,
) -> dict[str, Any]:
    if projection is None:
        from src.io.api import build_projection
        projection = build_projection(root)
    snapshot = _projection_snapshot(projection)
    original = {
        "fact": load_jsonl(root / "data/canonical/facts.jsonl"),
        "event": load_jsonl(root / "data/canonical/events.jsonl"),
        "project": load_jsonl(root / "data/canonical/capex_projects.jsonl"),
        "facility": load_jsonl(root / "data/canonical/facilities.jsonl"),
        "commitment": load_jsonl(root / "data/canonical/customer_commitments.jsonl"),
        "backlog": load_jsonl(root / "data/canonical/orders_backlog.jsonl"),
    }
    with tempfile.TemporaryDirectory() as td:
        temp_root = Path(td)
        write_json(temp_root / "data/primary/entities.json", {"entities": []})
        _, payload = build_import(snapshot, root=temp_root)
    regenerated = {
        "fact": payload["facts"],
        "event": payload["events"],
        "project": payload["projects"],
        "facility": payload["facilities"],
        "commitment": payload["commitments"],
        "backlog": payload["backlog"],
    }
    mismatches: dict[str, Any] = {}
    for record_type in original:
        before = sorted(_signature(record_type, row) for row in original[record_type])
        after = sorted(_signature(record_type, row) for row in regenerated[record_type])
        if before != after:
            mismatches[record_type] = {"before_count": len(before), "after_count": len(after), "before_only": [x for x in before if x not in after][:10], "after_only": [x for x in after if x not in before][:10]}
    return {"status": "PASS" if not mismatches else "FAIL", "mismatches": mismatches, "tabs": list(projection)}


def _dict_rows(rows: list[list[Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    headers = [normalize_header(value) for value in rows[0]]
    out: list[dict[str, Any]] = []
    for raw in rows[1:]:
        row = {
            headers[i]: blank_to_none(raw[i] if i < len(raw) else None)
            for i in range(len(headers))
            if headers[i]
        }
        if any(value is not None for value in row.values()):
            out.append(row)
    return out


def _sheet(snapshot: dict[str, Any], name: str) -> list[dict[str, Any]]:
    for sheet in snapshot.get("sheets", []):
        if normalize_header(sheet.get("name")) == normalize_header(name):
            return _dict_rows(sheet.get("rows") or [])
    return []


def _projection_rows(projection: dict[str, list[list[Any]]], name: str) -> list[dict[str, Any]]:
    return _dict_rows(projection.get(name, []))


def _norm(value: Any) -> str | None:
    value = blank_to_none(value)
    return None if value is None else str(value)


def validate_source_round_trip(
    root: Path = ROOT, *, projection: dict[str, list[list[Any]]] | None = None,
) -> dict[str, Any]:
    matches = sorted((root / "data/raw/google_sheets_import" / DEFAULT_SPREADSHEET_ID).glob("*/source.xlsx"))
    if not matches:
        return {"status": "FAIL", "errors": ["archived source.xlsx not found"], "checks": {}}

    source_path = matches[-1]
    snapshot = {"sheets": read_xlsx_sheets(source_path.read_bytes())}
    if projection is None:
        from src.io.api import build_projection
        projection = build_projection(root)
    errors: list[str] = []
    checks: dict[str, int] = {}

    # 1) Every source issuer must survive in regenerated Company_Master.
    source_entities = _sheet(snapshot, "Issuer_Master")
    projected_entities = {
        str(row.get("entity_id")): row
        for row in _projection_rows(projection, "Company_Master")
        if row.get("entity_id") is not None
    }
    registry = load_json(root / "data/registry/entities.json", {"entities": []}) or {"entities": []}
    canonical_entities = {
        str(row.get("entity_id") or row.get("id")): row
        for row in registry.get("entities", [])
        if row.get("entity_id") or row.get("id")
    }
    for row in source_entities:
        entity_id = _norm(row.get("issuer_id") or row.get("entity_id"))
        target = projected_entities.get(entity_id or "")
        canonical = canonical_entities.get(entity_id or "")
        if target is None or canonical is None:
            errors.append(f"missing projected entity:{entity_id}")
            continue

        source_name = _norm(row.get("company_name"))
        name_values = {_norm(canonical.get("company_name")), _norm(canonical.get("name"))}
        name_values.update(_norm(value) for value in (canonical.get("aliases") or []))
        if source_name and source_name not in name_values:
            errors.append(f"entity:{entity_id}:company_name_not_preserved:{source_name!r}")

        for field, source_field, aliases_field in (
            ("country", "country", None),
            ("currency", "reporting_currency", None),
            ("role", "primary_role", "role_aliases"),
        ):
            before = _norm(row.get(source_field) or (row.get("currency") if field == "currency" else None))
            if before is None:
                continue
            values = {_norm(canonical.get(field))}
            if aliases_field:
                values.update(_norm(value) for value in (canonical.get(aliases_field) or []))
            if before not in values:
                errors.append(f"entity:{entity_id}:{field}_not_preserved:{before!r}")
    checks["source_entities"] = len(source_entities)

    # 2) Index membership is canonicalized into Company_Master.index_membership.
    membership_index: dict[str, set[tuple[str | None, str | None, str | None, str | None]]] = {}
    for entity_id, row in projected_entities.items():
        raw = row.get("index_membership")
        try:
            memberships = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except json.JSONDecodeError:
            memberships = []
        membership_index[entity_id] = {
            (
                _norm(item.get("index_name")),
                _norm(item.get("as_of_date")),
                _norm(item.get("security_ticker_or_code")),
                _norm(item.get("source_url")),
            )
            for item in memberships
        }
    excluded_memberships = archived_membership_exclusions(root)
    if any(
        (signature[0], signature[3]) in excluded_memberships
        for entries in membership_index.values() for signature in entries
    ):
        errors.append("archived third-party index membership reached the generated projection")
    source_memberships = _sheet(snapshot, "Index_Membership")
    checks["excluded_archived_index_memberships"] = 0
    for row in source_memberships:
        if (_norm(row.get("index_name")), _norm(row.get("source_url"))) in excluded_memberships:
            checks["excluded_archived_index_memberships"] += 1
            continue
        entity_id = _norm(row.get("issuer_id") or row.get("entity_id"))
        signature = (
            _norm(row.get("index_name")),
            _norm(row.get("as_of_date")),
            _norm(row.get("security_ticker_or_code")),
            _norm(row.get("source_url")),
        )
        if signature not in membership_index.get(entity_id or "", set()):
            errors.append(f"missing index membership:{entity_id}:{signature}")
    checks["source_index_memberships"] = len(source_memberships)

    # 3) Every CapEx event must survive in lifecycle and project views with key quantitative fields.
    lifecycle = {
        str(row.get("event_id")): row
        for row in _projection_rows(projection, "Project_Lifecycle")
        if row.get("event_id") is not None
    }
    projects = {
        str(row.get("event_id") or row.get("project_id")): row
        for row in _projection_rows(projection, "CapEx_Projects")
        if row.get("event_id") is not None or row.get("project_id") is not None
    }
    source_events = _sheet(snapshot, "CapEx_Events")
    for row in source_events:
        event_id = _norm(row.get("event_id"))
        event = lifecycle.get(event_id or "")
        project = projects.get(event_id or "")
        if event is None:
            errors.append(f"missing lifecycle event:{event_id}")
            continue
        if project is None:
            errors.append(f"missing capex project:{event_id}")
            continue
        for field, before, after in (
            ("entity_id", row.get("issuer_id"), event.get("entity_id")),
            ("announcement_date", row.get("announced_date"), event.get("announcement_date")),
            ("project_name", row.get("project_name"), event.get("project_name")),
            ("status", row.get("status"), event.get("status")),
            ("source_url", row.get("source_url"), event.get("source_url")),
            ("capex_plan_low", row.get("amount_low_local_mm"), project.get("capex_plan_low")),
            ("capex_plan_high", row.get("amount_high_local_mm"), project.get("capex_plan_high")),
            ("currency", row.get("currency"), project.get("currency")),
            ("capacity_metric", row.get("capacity_metric"), project.get("capacity_metric")),
            ("capacity_before", row.get("capacity_current"), project.get("capacity_before")),
            ("capacity_after", row.get("capacity_target"), project.get("capacity_after")),
            ("capacity_unit", row.get("capacity_unit"), project.get("capacity_unit")),
        ):
            if _norm(before) != _norm(after):
                errors.append(f"event:{event_id}:{field}:{before!r}!={after!r}")
    checks["source_capex_events"] = len(source_events)

    # 4) Sources for retained records must survive; excluded roster evidence stays in the archive.
    excluded_roster_urls = {url for _, url in excluded_memberships}
    source_urls = {
        _norm(row.get("source_url"))
        for sheet_name in ("Index_Membership", "CapEx_Events", "Sources")
        for row in _sheet(snapshot, sheet_name)
        if _norm(row.get("source_url")) and _norm(row.get("source_url")) not in excluded_roster_urls
    }
    projected_urls = {
        _norm(row.get("source_url"))
        for row in _projection_rows(projection, "Sources")
        if _norm(row.get("source_url"))
    }
    missing_urls = sorted(url for url in source_urls if url not in projected_urls)
    for url in missing_urls:
        errors.append(f"missing regenerated source_url:{url}")
    checks["source_urls"] = len(source_urls)

    # Header-only canonical/derived tabs must not gain fabricated source records during migration.
    for tab in ("Financials", "Demand_Commitments", "Capacity_Metrics", "Decision_View"):
        count = len(_sheet(snapshot, tab))
        if count:
            errors.append(f"unexpected non-header source rows in {tab}:{count}")
        checks[f"source_{normalize_header(tab)}_rows"] = count

    return {
        "status": "PASS" if not errors else "FAIL",
        "source_archive": str(source_path.relative_to(root)),
        "checks": checks,
        "errors": errors,
    }


def validation_results(root: Path, *, with_round_trip: bool) -> Iterator[dict[str, Any]]:
    yield validate(root)
    if with_round_trip:
        from src.io.api import build_projection
        projection = build_projection(root)
        yield validate_round_trip(root, projection=projection)
        yield validate_source_round_trip(root, projection=projection)


def main_validate_canonical(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--with-round-trip", action="store_true")
    mode.add_argument("--round-trip-only", action="store_true")
    mode.add_argument("--source-round-trip-only", action="store_true")
    args = parser.parse_args(argv)
    if args.round_trip_only:
        results = (validate_round_trip(args.root),)
    elif args.source_round_trip_only:
        results = (validate_source_round_trip(args.root),)
    else:
        results = validation_results(args.root, with_round_trip=args.with_round_trip)
    for result in results:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        if result["status"] != "PASS":
            return 1
    return 0


# === Consolidated section: derive_revenue_growth ===
def _dbt_export(model: str, work: Path, **variables: str | bool) -> None:
    run_source_dbt(work, "run", "--select", model, "--vars", json.dumps(variables), database="publication", stdout=sys.stderr, env={"DBT_SEND_ANONYMOUS_USAGE_STATS": "false"})

METRICS_PATH = LEDGER_DIR / "verified_revenue_latest.json"
LINEAGE_PATH = LEDGER_DIR / "verified_revenue_lineage_audit_latest.json"
ACTUALS_PATH = LEDGER_DIR / "verified_revenue_actuals.ndjson"
MANIFEST_PATH = LEDGER_DIR / "verified_revenue_actuals_manifest.json"
DURATION_OUTPUT = LEDGER_DIR / "verified_revenue_growth_duration_audit_latest.json"
GROWTH_OUTPUTS = {
    "persisted": LEDGER_DIR / "verified_revenue_persisted_growth_latest.json",
    "yoy": LEDGER_DIR / "verified_revenue_growth_latest.json",
    "qoq": LEDGER_DIR / "verified_revenue_qoq_latest.json",
}








def project_actuals(metrics: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    if not metrics:
        return []
    with TemporaryDirectory(prefix="verified-revenue-") as temp:
        work = Path(temp)
        source, output = work / "candidates.ndjson", work / "actuals.json"
        with source.open("w", encoding="utf-8") as sink:
            for metric_ordinal, (metric, rows) in enumerate(metrics):
                for row_ordinal, row in enumerate(rows):
                    value = row.get("val")
                    if not isinstance(value, (int, float)):
                        continue
                    value_key = value.as_integer_ratio() if isinstance(value, float) else (int(value), 1)
                    sink.write(json.dumps({
                        "metric_ordinal": metric_ordinal, "row_ordinal": row_ordinal,
                        "company_id": metric.get("company_id"),
                        "entity_id": metric.get("entity_id"),
                        "concept": metric.get("concept"),
                        "ticker": metric.get("ticker"),
                        "unit": metric.get("unit") or "USD",
                        "taxonomy": metric.get("taxonomy") or "us-gaap",
                        "source_url": str(metric.get("source_url") or ""),
                        "value_key": str(value_key),
                        "fact": row,
                    }) + "\n")
        _dbt_export(
            "int_sec_verified_revenue_durations", work,
            verified_revenue_duration_input=str(source),
            verified_revenue_duration_export=str(output),
        )
        return [item["record"] for item in json.loads(output.read_text(encoding="utf-8"))]


def build_actuals(metrics_doc: dict[str, Any], lineage_doc: dict[str, Any], payloads_by_url: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    eligible: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    metrics = metrics_doc.get("metrics", [])
    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues") or metrics_doc.get("verified_metrics_total") != len(metrics):
        return [], [{"code": "VERIFIED_REVENUE_NOT_PASS"}]
    if lineage_doc.get("status") != "PASS" or lineage_doc.get("issues") or lineage_doc.get("checked_metrics_total") != len(metrics):
        return [], [{"code": "VERIFIED_REVENUE_LINEAGE_NOT_PASS"}]

    for metric in metrics:
        source_url = str(metric.get("source_url") or "")
        parsed = urlparse(source_url)
        if metric.get("metric") != "revenue" or metric.get("unit") != "USD" or metric.get("taxonomy") != "us-gaap" or parsed.scheme != "https" or parsed.netloc != "data.sec.gov" or not parsed.path.startswith("/api/xbrl/companyfacts/CIK"):
            issues.append({"code": "UNSAFE_CURRENT_METRIC", "event_id": metric.get("event_id")})
            continue
        payload = payloads_by_url.get(source_url)
        if payload is None:
            issues.append({"code": "MISSING_COMPANYFACTS_PAYLOAD", "event_id": metric.get("event_id")})
            continue
        concept = metric.get("concept")
        rows = payload.get("facts", {}).get("us-gaap", {}).get(concept, {}).get("units", {}).get("USD", [])
        if not isinstance(rows, list):
            issues.append({"code": "MISSING_REVENUE_FACTS", "event_id": metric.get("event_id")})
            continue
        eligible.append((metric, rows))

    return project_actuals(eligible), issues


def merge_actuals(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Preserve verified historical Company Facts rows across incremental event runs."""
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    issues: list[dict[str, Any]] = []
    for row in [*existing, *incoming]:
        key = (
            row.get("company_id"), row.get("concept"), row.get("accession_number"),
            row.get("period_start"), row.get("period_end"), row.get("unit"),
        )
        if any(value in (None, "") for value in key):
            issues.append({"code": "ACTUAL_MISSING_MERGE_KEY", "company_id": row.get("company_id")})
            continue
        previous = merged.get(key)
        if previous is not None and previous.get("value") != row.get("value"):
            issues.append({
                "code": "ACTUAL_CONFLICTING_VALUES",
                "company_id": row.get("company_id"),
                "accession_number": row.get("accession_number"),
                "period_end": row.get("period_end"),
                "concept": row.get("concept"),
            })
            continue
        # Preserve the canonical row on replay, but enrich older rows when a verified
        # backfill supplies the Company Facts payload hash and evidence identifier.
        if previous is None:
            merged[key] = row
        elif row.get("source_payload_sha256") and not previous.get("source_payload_sha256"):
            merged[key] = {**previous, **row}
    return sorted(merged.values(), key=lambda row: (
        str(row.get("company_id", "")), str(row.get("period_end", "")),
        str(row.get("accession_number", "")), str(row.get("concept", "")),
    )), issues


def select_periods(metrics: list[dict[str, Any]], actuals: list[dict[str, Any]], *, live_sec: bool = False) -> list[dict[str, Any]]:
    with TemporaryDirectory(prefix="revenue-growth-") as temp:
        root = Path(temp)
        source = root / "input.ndjson"
        output = root / "growth.json"
        with source.open("w", encoding="utf-8") as port:
            for kind, rows in (("metric", metrics), ("actual", actuals)):
                for ordinal, record in enumerate(rows):
                    port.write(json.dumps({"kind": kind, "ordinal": ordinal, "record": record}) + "\n")
        _dbt_export(
            "int_persisted_revenue_growth", root,
            persisted_revenue_growth_input=str(source),
            persisted_revenue_growth_export=str(output),
            revenue_growth_live_sec=live_sec,
        )
        return json.loads(output.read_text(encoding="utf-8"))


def sec_fact_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def sec_metric_is_eligible(metric: dict[str, Any], growth_type: str) -> bool:
    source_url = metric.get("source_url")
    if not isinstance(source_url, str):
        return False
    parsed = urlparse(source_url)
    return (metric.get("metric") == "revenue" and metric.get("unit") == "USD"
            and metric.get("taxonomy") == "us-gaap" and isinstance(metric.get("value"), (int, float))
            and (growth_type != "QoQ" or metric.get("document_type") in {"10-Q", "10-K"})
            and parsed.scheme == "https" and parsed.netloc == "data.sec.gov"
            and parsed.path.startswith("/api/xbrl/companyfacts/CIK"))


def select_sec_periods(
    metrics: list[dict[str, Any]], payloads: dict[str, dict[str, Any]], growth_types: tuple[str, ...],
) -> dict[str, dict[int, dict[str, Any]]]:
    available = []
    facts = []
    results: dict[str, dict[int, dict[str, Any]]] = {growth_type: {} for growth_type in growth_types}
    result_slots: list[tuple[str, int]] = []
    seen: set[tuple[str, Any, Any]] = set()
    for index, metric in enumerate(metrics):
        source_url = metric.get("source_url")
        accepted = False
        for growth_type in growth_types:
            if not sec_metric_is_eligible(metric, growth_type):
                code = "UNSAFE_CURRENT_METRIC"
            elif payloads.get(source_url) is None:
                code = "MISSING_COMPANYFACTS_PAYLOAD"
            else:
                accepted = True
                available.append({**metric, "requested_growth_type": growth_type, "input_index": len(result_slots)})
                result_slots.append((growth_type, index))
                continue
            results[growth_type][index] = {"kind": "issues", "record": {"code": code, "event_id": metric.get("event_id")}}
        if not accepted:
            continue
        payload = payloads[source_url]
        company, concept = metric.get("company_id"), metric.get("concept")
        key = (source_url, company, concept)
        if key not in seen:
            seen.add(key)
            units = payload.get("facts", {}).get("us-gaap", {}).get(concept, {}).get("units", {}).get("USD", [])
            for row in units if isinstance(units, list) else ():
                facts.append({
                    "company_id": company, "concept": concept, "unit": "USD", "source_url": source_url,
                    "raw": row,
                })
    if available:
        for row in select_periods(available, facts, live_sec=True):
            growth_type, index = result_slots[row["input_index"]]
            results[growth_type][index] = row
    return results


def derive_persisted_growth(metrics_doc: dict[str, Any], lineage_doc: dict[str, Any], manifest: dict[str, Any], actuals: list[dict[str, Any]]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    growth: list[dict[str, Any]] = []
    not_calculated: list[dict[str, Any]] = []
    metrics = metrics_doc.get("metrics", [])
    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues") or metrics_doc.get("verified_metrics_total") != len(metrics):
        issues.append({"code": "VERIFIED_REVENUE_NOT_PASS"})
    if lineage_doc.get("status") != "PASS" or lineage_doc.get("issues") or lineage_doc.get("checked_metrics_total") != len(metrics):
        issues.append({"code": "VERIFIED_REVENUE_LINEAGE_NOT_PASS"})
    if manifest.get("status") != "PASS" or manifest.get("issues") or manifest.get("actuals_total") != len(actuals):
        issues.append({"code": "PERSISTED_ACTUALS_NOT_PASS"})

    for row in actuals:
        parsed = urlparse(str(row.get("source_url") or ""))
        if (
            row.get("schema_version") != "verified-revenue-actual.v1"
            or row.get("metric") != "revenue"
            or row.get("unit") not in {"USD", "EUR", "TWD"}
            or row.get("taxonomy") not in {"us-gaap", "ifrs-full"}
            or parsed.scheme != "https"
            or parsed.netloc != "data.sec.gov"
            or not parsed.path.startswith("/api/xbrl/companyfacts/CIK")
            or not isinstance(row.get("value"), (int, float))
            or not isinstance(row.get("duration_days"), int)
        ):
            issues.append({"code": "UNSAFE_PERSISTED_ACTUAL", "company_id": row.get("company_id"), "period_end": row.get("period_end")})

    output = {"issues": issues, "not_calculated": not_calculated, "growth": growth}
    for row in select_periods(metrics, actuals):
        output[row["kind"]].append(row["record"])

    return {"schema_version": "verified-revenue-persisted-growth.v1", "run_at": iso_now(), "eligible_metrics_total": len(metrics), "calculated_growth_total": len(growth), "growth": growth, "not_calculated": not_calculated, "issues": issues, "status": "PASS" if not issues else "FAIL", "contract": "QoQ/YoY compares persisted verified actuals only. The comparator has no HTTP client and missing/ambiguous comparables produce no fabricated value."}


def derive_live_growth(
    metrics_doc: dict[str, Any],
    lineage_doc: dict[str, Any],
    payloads_by_url: dict[str, dict[str, Any]],
    growth_type: str,
    *,
    selections: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    growth: list[dict[str, Any]] = []
    not_calculated: list[dict[str, Any]] = []
    metrics = metrics_doc.get("metrics", [])

    if metrics_doc.get("status") != "PASS" or metrics_doc.get("issues"):
        issues.append({"code": "VERIFIED_REVENUE_NOT_PASS"})
    if lineage_doc.get("status") != "PASS" or lineage_doc.get("issues"):
        issues.append({"code": "VERIFIED_REVENUE_LINEAGE_NOT_PASS"})
    if metrics_doc.get("verified_metrics_total") != len(metrics):
        issues.append({"code": "VERIFIED_REVENUE_COUNT_MISMATCH"})
    if lineage_doc.get("checked_metrics_total") != len(metrics):
        issues.append({"code": "LINEAGE_COUNT_MISMATCH"})

    output = {"issues": issues, "not_calculated": not_calculated, "growth": growth}
    if selections is None:
        selections = select_sec_periods(metrics, payloads_by_url, (growth_type,))[growth_type]
    for index in range(len(metrics)):
        row = selections[index]
        output[row["kind"]].append(row["record"])

    if growth_type == "YoY":
        return {
            "schema_version": "verified-revenue-growth.v1",
            "run_at": iso_now(),
            "eligible_metrics_total": len(metrics),
            "calculated_yoy_total": len(growth),
            "growth": growth,
            "not_calculated": not_calculated,
            "issues": issues,
            "status": "PASS" if not issues else "FAIL",
            "contract": "YoY is persisted only from comparable revenue duration facts contained in the same SEC filing accession; missing comparables produce no value, ambiguity fails closed, and QoQ remains uncomputed until an equally strict quarter-duration contract is implemented.",
        }
    return {
        "schema_version": "verified-revenue-qoq.v1",
        "run_at": iso_now(),
        "eligible_metrics_total": len(metrics),
        "calculated_qoq_total": len(growth),
        "growth": growth,
        "not_calculated": not_calculated,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "QoQ is persisted only for comparable standalone quarter-duration us-gaap revenue facts from the primary SEC Company Facts payload; missing comparables produce no value and ambiguity fails closed.",
    }


def derive_yoy(
    metrics_doc: dict[str, Any],
    lineage_doc: dict[str, Any],
    payloads_by_url: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return derive_live_growth(metrics_doc, lineage_doc, payloads_by_url, "YoY")


def derive_qoq(
    metrics_doc: dict[str, Any],
    lineage_doc: dict[str, Any],
    payloads_by_url: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return derive_live_growth(metrics_doc, lineage_doc, payloads_by_url, "QoQ")


def audit_growth(doc: dict[str, Any]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    growth = doc.get("growth")
    if not isinstance(growth, list):
        growth = []
        issues.append({"code": "GROWTH_NOT_LIST"})

    if doc.get("status") != "PASS" or doc.get("issues"):
        issues.append({"code": "GROWTH_ARTIFACT_NOT_PASS"})
    if doc.get("schema_version") != "verified-revenue-growth.v1":
        issues.append({"code": "UNEXPECTED_SCHEMA_VERSION"})
    if doc.get("calculated_yoy_total") != len(growth):
        issues.append({"code": "CALCULATED_COUNT_MISMATCH"})

    candidates: list[dict[str, Any]] = []
    for ordinal, row in enumerate(growth):
        item = {"ordinal": ordinal, "event_id": row.get("event_id") if isinstance(row, dict) else None}
        candidates.append(item)
        if not isinstance(row, dict):
            item["guard_code"] = "GROWTH_ROW_NOT_OBJECT"
            continue

        parsed = urlparse(str(row.get("source_url") or ""))
        if (
            row.get("growth_type") != "YoY"
            or row.get("metric") != "revenue"
            or row.get("unit") != "USD"
            or row.get("taxonomy") != "us-gaap"
            or row.get("document_type") not in {"10-K", "10-Q"}
            or not row.get("accession_number")
            or parsed.scheme != "https"
            or parsed.netloc != "data.sec.gov"
            or not parsed.path.startswith("/api/xbrl/companyfacts/CIK")
        ):
            item["guard_code"] = "UNSAFE_GROWTH_PROVENANCE"
            continue

        for slot in ("current_start", "current_end", "prior_start", "prior_end"):
            side, bound = slot.split("_")
            parsed_date = sec_fact_date(row.get(f"{side}_period_{bound}"))
            item[slot] = parsed_date.isoformat() if parsed_date else None

    candidates.extend(
        {"ordinal": ordinal, "not_calculated": True, "uncomputed": row}
        for ordinal, row in enumerate(doc.get("not_calculated", []), start=len(growth))
    )
    if candidates:
        with TemporaryDirectory(prefix="revenue-yoy-duration-") as directory:
            work = Path(directory)
            source, output = work / "growth.ndjson", work / "report.json"
            source.write_text("".join(json.dumps(row) + "\n" for row in candidates), encoding="utf-8")
            _dbt_export("mart_verified_revenue_yoy_duration_audit", work,
                        verified_growth_audit_input=str(source), verified_growth_audit_export=str(output))
            report, = load_json(output)
        checked = report["checked"]
        issues.extend(report["issues"])
    else:
        checked = 0

    return {
        "schema_version": "verified-revenue-growth-duration-audit.v1",
        "run_at": iso_now(),
        "growth_rows_total": len(growth),
        "checked_growth_rows_total": checked,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": {
            "same_primary_sec_companyfacts_provenance_required": True,
            "yoy_period_end_gap_days": [350, 380],
            "maximum_duration_difference_days": 7,
            "non_positive_durations_rejected": True,
            "uncalculated_rows_must_not_contain_values": True,
        },
    }


def collect_companyfacts(metrics_doc: dict[str, Any]) -> dict[str, dict[str, Any]]:

    user_agent = os.environ.get("SEC_USER_AGENT", "")
    payloads: dict[str, dict[str, Any]] = {}
    for metric in metrics_doc.get("metrics", []):
        source_url = str(metric.get("source_url") or "")
        if source_url and source_url not in payloads:
            if not user_agent.strip():
                raise RuntimeError("SEC_USER_AGENT must not be empty")
            parsed = urlparse(source_url)
            if parsed.scheme != "https" or parsed.netloc != "data.sec.gov" or not parsed.path.startswith("/api/xbrl/companyfacts/CIK"):
                raise RuntimeError(f"non-primary SEC Company Facts URL rejected: {source_url}")
            payloads[source_url] = request_json(source_url, user_agent)
    return payloads


def run_mode(
    mode: str,
    inputs: tuple[dict[str, Any], dict[str, Any]] | None = None,
    payloads: dict[str, dict[str, Any]] | None = None,
    *,
    live_selections: dict[int, dict[str, Any]] | None = None,
) -> int:
    if mode == "audit-yoy-duration":
        result = audit_growth(load_json(GROWTH_OUTPUTS["yoy"]))
        DURATION_OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] == "PASS" else 1
    metrics_doc, lineage_doc = inputs if inputs is not None else (load_json(METRICS_PATH), load_json(LINEAGE_PATH))
    if mode == "persisted":
        result = derive_persisted_growth(
            metrics_doc, lineage_doc, load_json(MANIFEST_PATH), load_ndjson(ACTUALS_PATH),
        )
    else:
        if payloads is None:
            payloads = collect_companyfacts(metrics_doc)
        if mode == "actuals":
            actuals, issues = build_actuals(metrics_doc, lineage_doc, payloads)
            previous_manifest = load_json(MANIFEST_PATH) if MANIFEST_PATH.exists() else {}
            actuals, merge_issues = merge_actuals(load_ndjson(ACTUALS_PATH), actuals)
            issues.extend(merge_issues)
            ACTUALS_PATH.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in actuals), encoding="utf-8")
            manifest = {"schema_version": "verified-revenue-actuals-manifest.v1", "run_at": iso_now(), "actuals_total": len(actuals), "issues": issues, "backfill_sources": previous_manifest.get("backfill_sources", []), "status": "PASS" if not issues else "FAIL", "contract": "Growth calculations consume this persisted multi-period actual ledger; SEC Company Facts is fetched only by the ledger builder."}
            MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(manifest, ensure_ascii=False))
            return 0 if manifest["status"] == "PASS" else 1
        result = derive_live_growth(metrics_doc, lineage_doc, payloads,
                                    "YoY" if mode == "yoy" else "QoQ", selections=live_selections)
    GROWTH_OUTPUTS[mode].write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def main_derive_revenue_growth(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("batch", "actuals", "audit-yoy-duration", *GROWTH_OUTPUTS))
    mode = parser.parse_args(argv).mode
    if mode != "batch":
        return run_mode(mode)
    inputs = (load_json(METRICS_PATH), load_json(LINEAGE_PATH))
    payloads = collect_companyfacts(inputs[0])
    for step in ("actuals", "persisted"):
        if code := run_mode(step, inputs, payloads):
            return code
    selections = select_sec_periods(inputs[0].get("metrics", []), payloads, ("YoY", "QoQ"))
    for step, growth_type in (("yoy", "YoY"), ("audit-yoy-duration", None), ("qoq", "QoQ")):
        if code := run_mode(step, inputs, payloads,
                            live_selections=selections[growth_type] if growth_type else None):
            return code
    return 0


# === Consolidated section: audit_earnings_contract ===
PUBLISHED_AT_OUTPUT = LEDGER_DIR / "published_at_audit_latest.json"
METRIC_BASIS_OUTPUT = LEDGER_DIR / "metric_accounting_basis_audit_latest.json"
RAW_METRIC_ARTIFACTS = {
    "verified_revenue_latest.json": "revenue",
    "verified_capex_latest.json": "capital_expenditures",
    "verified_inventory_latest.json": "inventory_net",
}
DERIVED_METRIC_ARTIFACTS = {"verified_fcf_latest.json": "free_cash_flow"}


BASIS_OUTPUT = LEDGER_DIR / "accounting_basis_audit_latest.json"
PERIOD_OUTPUT = LEDGER_DIR / "period_normalization_latest.json"
ELIGIBLE_SEC_FORMS = {"10-K", "10-Q"}
DUPLICATES_OUTPUT = LEDGER_DIR / "semantic_duplicate_audit_latest.json"
REJECTION_OUTPUT = LEDGER_DIR / "rejection_reason_audit_latest.json"
REGISTRY_OUTPUT = LEDGER_DIR / "source_registry_audit_latest.json"
CONSENSUS_OUTPUT = LEDGER_DIR / "consensus_separation_audit_latest.json"
CONTRACT_PUBLIC_PATH = ROOT / "site" / "public" / "api" / "v1" / "earnings-ledger" / "index.json"


def audit_accounting_basis(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Audit filing-level context separately from metric-level evidence."""
    with TemporaryDirectory(prefix="earnings-event-basis-") as directory:
        work = Path(directory)
        source, output = work / "events.ndjson", work / "report.json"
        with source.open("w", encoding="utf-8") as stream:
            for ordinal, event in enumerate(events):
                document_type = str(event.get("document_type") or "")
                stream.write(json.dumps({
                    "ordinal": ordinal, "event_id": str(event.get("event_id") or ""),
                    "document_type": document_type, "document_repr": repr(document_type), "record": event,
                }, ensure_ascii=False) + "\n")
        _export_ledger_model("mart_verified_metric_accounting_basis", work,
                             event_basis_input=str(source), event_basis_export=str(output))
        report, = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "earnings-accounting-basis-audit.v1",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "events_total": len(events),
        **report,
        "status": "PASS" if not report["issues"] else "FAIL",
        "contract": "Never infer GAAP/non-GAAP at metric level from filing type alone; explicit primary-source metric provenance is required.",
        "primary_rules": [
            "SEC Regulation G / non-GAAP financial measures",
            "SEC Form 8-K Item 2.02 earnings materials",
        ],
    }


def _run_dbt_audit(work: Path, *command: str) -> None:
    run_dbt(work, *command, stdout=sys.stderr, env={"DBT_SEND_ANONYMOUS_USAGE_STATS": "false"})


def _export_ledger_model(model: str, work: Path, **variables: str) -> None:
    _run_dbt_audit(work, "run", "--select", model, "--vars", json.dumps(variables))


def audit_semantic_duplicates(events: list[dict[str, Any]]) -> dict[str, Any]:
    with TemporaryDirectory(prefix="earnings-semantic-") as directory:
        work = Path(directory)
        source, output = work / "events.ndjson", work / "report.json"
        with source.open("w", encoding="utf-8") as stream:
            for ordinal, event in enumerate(events):
                row = {
                    "ordinal": ordinal,
                    "event_id": str(event.get("event_id") or ""),
                    **{field: str(event[field]) if event.get(field) else None
                       for field in ("source_adapter", "company_id", "report_date", "document_type")},
                }
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        variables = {"earnings_semantic_export": str(output)}
        if events:
            variables["earnings_semantic_input"] = str(source)
        _export_ledger_model("mart_earnings_semantic_duplicates", work, **variables)
        report, = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "earnings-semantic-duplicate-audit.v2",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        **report,
        "key_contract": (
            "Every accepted SEC event must have company_id + primary-source report_date + "
            "document_type; missing identity fields fail closed and no fiscal-period inference is allowed"
        ),
    }


def parse_utc_timestamp(value: Any, *, event_id: Any) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"missing SEC published_at for {event_id}")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid SEC published_at for {event_id}: {value}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"timezone-naive SEC published_at for {event_id}: {value}")
    return parsed.astimezone(timezone.utc)


def _checked_period_candidate(row: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize only verified primary-source SEC reporting-period facts.

    SEC submissions exposes reportDate as filing metadata. We preserve that date as
    period_end and use the primary SEC form only to distinguish an annual report
    period end (10-K) from an interim report period end (10-Q). We deliberately do
    not infer fiscal year or fiscal quarter numbers from calendar dates or form type.
    Only accepted 10-K/10-Q events that still carry the collector's strict freshness
    PASS are eligible. The period end must not be later than the SEC publication
    timestamp already verified elsewhere in the ledger pipeline.
    """

    if row.get("source_adapter") != "sec_edgar":
        return None
    document_type = row.get("document_type")
    if document_type not in ELIGIBLE_SEC_FORMS:
        return None

    event_id = row.get("event_id")
    if row.get("freshness") != "PASS":
        raise ValueError(f"SEC freshness is not PASS for {event_id}")

    report_date = row.get("report_date")
    if not report_date:
        raise ValueError(f"missing SEC report_date for {event_id}")
    try:
        parsed = date.fromisoformat(str(report_date))
    except ValueError as exc:
        raise ValueError(f"invalid SEC report_date for {event_id}: {report_date}") from exc

    published_at = parse_utc_timestamp(row.get("published_at"), event_id=event_id)
    if parsed > published_at.date():
        raise ValueError(
            f"SEC report_date is after published_at for {event_id}: "
            f"{parsed.isoformat()} > {published_at.date().isoformat()}"
        )

    accession_number = str(row.get("accession_number") or "").strip()
    if not accession_number:
        raise ValueError(f"missing SEC accession_number for {event_id}")

    return {
        "event_id": event_id, "company_id": row.get("company_id"), "document_type": document_type,
        "accession_number": accession_number, "period_end": parsed.isoformat(),
    }


def _normalized_period_rows(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not candidates:
        return []
    with TemporaryDirectory(prefix="earnings-periods-") as temp:
        work = Path(temp)
        source, output = work / "events.ndjson", work / "periods.json"
        source.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in candidates), encoding="utf-8")
        _export_ledger_model("int_earnings_ledger_reporting_periods", work,
                             earnings_reporting_periods_input=str(source),
                             earnings_reporting_periods_export=str(output))
        return json.loads(output.read_text(encoding="utf-8"))


def audit_reporting_periods(events: list[dict[str, Any]]) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    guarded_issues: list[tuple[int, dict[str, Any]]] = []
    for ordinal, row in enumerate(events):
        try:
            item = _checked_period_candidate(row)
        except ValueError as exc:
            guarded_issues.append((ordinal, {"code": "INVALID_PRIMARY_PERIOD", "event_id": row.get("event_id"),
                                             "detail": str(exc)}))
            continue
        if item is not None:
            candidates.append({"ordinal": ordinal, "record": item, "event_key": str(item["event_id"] or "")})

    rows = _normalized_period_rows(candidates)
    normalized = [row["record"] for row in rows if row["kind"] == "period"]
    guarded_issues.extend((row["ordinal"], row["record"]) for row in rows if row["kind"] == "issue")
    issues = [item for _, item in sorted(guarded_issues, key=lambda pair: pair[0])]
    return {
        "schema_version": "earnings-period-normalization.v2",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "events_total": len(events),
        "normalized_events_total": len(normalized),
        "items": normalized,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": (
            "period_end equals SEC submissions reportDate for freshness-PASS 10-K/10-Q events; "
            "10-K/10-Q only distinguish annual versus interim report period kind; period_end cannot be "
            "after verified publication time; fiscal year/quarter numbers are never inferred"
        ),
    }


def _artifact_issue(path: str, code: str, detail: str | None = None, event_id: Any = None) -> dict[str, Any]:
    issue: dict[str, Any] = {"code": code, "artifact": path}
    if event_id is not None:
        issue["event_id"] = event_id
    if detail is not None:
        issue["detail"] = detail
    return issue


def audit_metric_basis(payloads: dict[str, dict[str, Any]]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    expected = {**RAW_METRIC_ARTIFACTS, **DERIVED_METRIC_ARTIFACTS}
    for artifact, expected_metric in expected.items():
        payload = payloads.get(artifact)
        if payload is None:
            rows.append({"issue": _artifact_issue(artifact, "MISSING_VERIFIED_METRIC_ARTIFACT")})
            continue
        if payload.get("status") != "PASS" or payload.get("issues") not in ([], None):
            rows.append({"issue": _artifact_issue(artifact, "UPSTREAM_METRIC_ARTIFACT_NOT_PASS")})
            continue
        metrics = payload.get("metrics")
        if not isinstance(metrics, list):
            rows.append({"issue": _artifact_issue(artifact, "INVALID_METRICS_COLLECTION")})
            continue
        if payload.get("verified_metrics_total") != len(metrics):
            rows.append({"issue": _artifact_issue(artifact, "VERIFIED_METRIC_COUNT_MISMATCH")})

        for metric in metrics:
            if not isinstance(metric, dict):
                rows.append({"issue": _artifact_issue(artifact, "INVALID_METRIC_ROW")})
                continue
            event_id, metric_name = str(metric.get("event_id") or ""), str(metric.get("metric") or "")
            if not event_id or metric_name != expected_metric:
                rows.append({"issue": _artifact_issue(artifact, "INVALID_METRIC_IDENTITY",
                    detail=f"expected metric={expected_metric!r}, got {metric_name!r}", event_id=event_id or None)})
                continue
            concept = metric.get("concept")
            inputs = metric.get("inputs")
            rows.append({
                "artifact": artifact, "event_id": event_id, "metric": metric_name,
                "is_raw": artifact in RAW_METRIC_ARTIFACTS, "source": metric,
                "raw_concept": concept.strip() if isinstance(concept, str) else "",
                # Preserve the existing text and error formatting at the JSON boundary.
                "input_concepts": {key: str(value.get("concept") or "").strip()
                                   for key, value in inputs.items() if isinstance(value, dict)}
                                   if isinstance(inputs, dict) else {},
                "derivation": str(metric.get("derivation") or "").strip(),
                "basis_repr": repr(metric.get("accounting_basis")),
            })

    report: dict[str, Any] = {"metrics_audited_total": 0, "items": [], "issues": []}
    if rows:
        with TemporaryDirectory(prefix="earnings-metric-basis-") as directory:
            work = Path(directory)
            source, output = work / "metrics.ndjson", work / "report.json"
            source.write_text("".join(json.dumps({"ordinal": n, **row}) + "\n"
                                      for n, row in enumerate(rows)), encoding="utf-8")
            _export_ledger_model("mart_verified_metric_accounting_basis", work,
                                 metric_basis_input=str(source), metric_basis_export=str(output))
            report, = json.loads(output.read_text(encoding="utf-8"))
    return {
        "schema_version": "verified-metric-accounting-basis-audit.v1",
        "run_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "artifacts_expected_total": len(expected),
        **report,
        "status": "FAIL" if report["issues"] else "PASS",
        "contract": "Persisted raw metrics may be classified as GAAP only when bound to a standard us-gaap XBRL concept; derived FCF must remain explicitly derived-non-gaap with both us-gaap input provenances and an explicit derivation.",
    }


def write_metric_basis() -> int:
    payloads = {}
    for artifact in {**RAW_METRIC_ARTIFACTS, **DERIVED_METRIC_ARTIFACTS}:
        path = LEDGER_DIR / artifact
        if path.exists():
            payloads[artifact] = json.loads(path.read_text(encoding="utf-8"))
    result = audit_metric_basis(payloads)
    METRIC_BASIS_OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


CANONICAL_REJECTION_REASONS = frozenset(
    {
        "OUTSIDE_TIME_WINDOW",
        "UNKNOWN_PUBLISHED_TIME",
        "STALE_FISCAL_PERIOD",
        "DUPLICATE",
        "NOT_PRIMARY_SOURCE",
        "FUTURE_EARNINGS_EVENT",
        "REPOST",
        "MISMATCHED_COMPANY",
        "UNVERIFIED_NUMBER",
    }
)

DISCOVERY_DETAIL_REASONS = frozenset(
    {
        "NOT_EARNINGS_RELATED",
        "UNVERIFIED_6K",
        "SOURCE_FETCH_FAILED",
    }
)


def classify_rejection(row: dict[str, Any]) -> dict[str, Any]:
    """Return the semantic rejection contract without rewriting immutable evidence.

    earnings-event.v1 historically stored discovery/filter diagnostics in the
    ``rejection_reason`` field. Those values are not canonical validator reasons
    and must never be silently relabelled. A row that already carries a
    canonical reason is classified separately.
    """

    raw_reason = row.get("rejection_reason")
    if raw_reason in DISCOVERY_DETAIL_REASONS:
        return {
            "rejection_stage": "DISCOVERY_FILTER",
            "canonical_rejection_reason": None,
            "detail_reason": raw_reason,
        }
    if raw_reason in CANONICAL_REJECTION_REASONS:
        return {
            "rejection_stage": "CANONICAL_VALIDATION",
            "canonical_rejection_reason": raw_reason,
            "detail_reason": row.get("detail_reason"),
        }
    return {
        "rejection_stage": "UNKNOWN",
        "canonical_rejection_reason": None,
        "detail_reason": raw_reason,
    }


ADAPTER_CONTRACTS = {
    "sec_edgar": {
        "domains": {"www.sec.gov"},
        "identity_fields": ("accession_number", "cik"),
        "published_timezones": {"UTC"},
    },
    "tdnet_public": {
        "domains": {"www.release.tdnet.info"},
        "identity_fields": ("security_code",),
        "published_timezones": {"Asia/Tokyo"},
    },
}

REQUIRED_REJECTED_FIELDS = (
    "schema_version",
    "event_id",
    "company_id",
    "company_name",
    "document_type",
    "published_at",
    "published_timezone",
    "retrieved_at",
    "source_adapter",
    "source_url",
)




def parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def audit_rejections(
    accepted: list[dict[str, Any]], rejected: list[dict[str, Any]]
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    accepted_ids = [str(row.get("event_id") or "") for row in accepted]
    rejected_ids = [str(row.get("event_id") or "") for row in rejected]

    accepted_nonempty = {event_id for event_id in accepted_ids if event_id}
    rejected_nonempty = {event_id for event_id in rejected_ids if event_id}

    for event_id, count in Counter(rejected_ids).items():
        if not event_id:
            issues.append({"code": "MISSING_REJECTED_EVENT_ID"})
        elif count > 1:
            issues.append({"code": "DUPLICATE_REJECTED_EVENT_ID", "event_id": event_id, "count": count})

    for event_id in sorted(accepted_nonempty & rejected_nonempty):
        issues.append({"code": "EVENT_ACCEPTED_AND_REJECTED", "event_id": event_id})

    raw_reason_counts: Counter[str] = Counter()
    canonical_reason_counts: Counter[str] = Counter()
    detail_reason_counts: Counter[str] = Counter()
    stage_counts: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()
    document_type_counts: Counter[str] = Counter()

    for row in rejected:
        event_id = str(row.get("event_id") or "")
        reason = row.get("rejection_reason")
        document_type = str(row.get("document_type") or "")
        source_adapter = str(row.get("source_adapter") or "")
        semantic = classify_rejection(row)
        stage = semantic["rejection_stage"]

        missing_fields = [field for field in REQUIRED_REJECTED_FIELDS if not row.get(field)]
        if missing_fields:
            issues.append({
                "code": "MISSING_REJECTION_PROVENANCE_FIELD",
                "event_id": event_id,
                "fields": missing_fields,
            })

        if row.get("schema_version") != "earnings-event.v1":
            issues.append({
                "code": "INVALID_REJECTED_SCHEMA_VERSION",
                "event_id": event_id,
                "schema_version": row.get("schema_version"),
            })

        published_at = parse_timestamp(row.get("published_at"))
        retrieved_at = parse_timestamp(row.get("retrieved_at"))
        if published_at is None:
            issues.append({"code": "INVALID_REJECTED_PUBLISHED_AT", "event_id": event_id})
        if retrieved_at is None:
            issues.append({"code": "INVALID_REJECTED_RETRIEVED_AT", "event_id": event_id})
        if published_at is not None and retrieved_at is not None and retrieved_at < published_at:
            issues.append({
                "code": "REJECTED_RETRIEVED_BEFORE_PUBLISHED",
                "event_id": event_id,
                "published_at": row.get("published_at"),
                "retrieved_at": row.get("retrieved_at"),
            })

        adapter_contract = ADAPTER_CONTRACTS.get(source_adapter)
        if adapter_contract is None:
            issues.append({
                "code": "UNKNOWN_REJECTION_SOURCE_ADAPTER",
                "event_id": event_id,
                "source_adapter": source_adapter,
            })
        else:
            source_url = str(row.get("source_url") or "")
            parsed_url = urllib.parse.urlparse(source_url)
            if parsed_url.scheme != "https" or parsed_url.netloc not in adapter_contract["domains"]:
                issues.append({
                    "code": "REJECTION_SOURCE_DOMAIN_MISMATCH",
                    "event_id": event_id,
                    "source_adapter": source_adapter,
                    "source_url": source_url,
                })
            missing_identity = [
                field for field in adapter_contract["identity_fields"] if row.get(field) in (None, "")
            ]
            if missing_identity:
                issues.append({
                    "code": "MISSING_REJECTION_SOURCE_IDENTITY",
                    "event_id": event_id,
                    "source_adapter": source_adapter,
                    "fields": missing_identity,
                })
            published_timezone = row.get("published_timezone")
            if published_timezone not in adapter_contract["published_timezones"]:
                issues.append({
                    "code": "REJECTION_PUBLISHED_TIMEZONE_MISMATCH",
                    "event_id": event_id,
                    "source_adapter": source_adapter,
                    "published_timezone": published_timezone,
                    "allowed_timezones": sorted(adapter_contract["published_timezones"]),
                })

        if row.get("freshness") != "REJECTED":
            issues.append({
                "code": "REJECTED_ROW_NOT_MARKED_REJECTED",
                "event_id": event_id,
                "freshness": row.get("freshness"),
            })
        if not isinstance(reason, str) or not reason:
            issues.append({"code": "MISSING_REJECTION_REASON", "event_id": event_id})
            continue
        if stage == "UNKNOWN":
            issues.append({
                "code": "UNKNOWN_REJECTION_REASON",
                "event_id": event_id,
                "rejection_reason": reason,
            })
            continue

        raw_reason_counts[reason] += 1
        stage_counts[stage] += 1
        source_counts[source_adapter] += 1
        document_type_counts[document_type] += 1
        if semantic["canonical_rejection_reason"]:
            canonical_reason_counts[str(semantic["canonical_rejection_reason"])] += 1
        if semantic["detail_reason"]:
            detail_reason_counts[str(semantic["detail_reason"])] += 1

        if stage == "DISCOVERY_FILTER" and reason == "UNVERIFIED_6K" and document_type != "6-K":
            issues.append({
                "code": "UNVERIFIED_6K_REASON_FORM_MISMATCH",
                "event_id": event_id,
                "document_type": document_type,
            })
        if stage == "DISCOVERY_FILTER" and reason == "SOURCE_FETCH_FAILED" and document_type != "6-K":
            issues.append({
                "code": "SOURCE_FETCH_FAILED_REASON_FORM_MISMATCH",
                "event_id": event_id,
                "document_type": document_type,
            })
        if stage == "DISCOVERY_FILTER" and reason == "NOT_EARNINGS_RELATED" and document_type == "6-K":
            if source_adapter != "sec_edgar":
                issues.append({
                    "code": "SIX_K_CONTENT_REJECTION_NON_SEC_SOURCE",
                    "event_id": event_id,
                    "source_adapter": source_adapter,
                })

    return {
        "schema_version": "earnings-rejection-reason-audit.v3",
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "canonical_rejection_reasons": sorted(CANONICAL_REJECTION_REASONS),
        "discovery_detail_reasons": sorted(DISCOVERY_DETAIL_REASONS),
        "accepted_events_total": len(accepted),
        "rejected_events_total": len(rejected),
        "raw_reason_counts": dict(sorted(raw_reason_counts.items())),
        "canonical_reason_counts": dict(sorted(canonical_reason_counts.items())),
        "detail_reason_counts": dict(sorted(detail_reason_counts.items())),
        "rejection_stage_counts": dict(sorted(stage_counts.items())),
        "source_adapter_counts": dict(sorted(source_counts.items())),
        "document_type_counts": dict(sorted(document_type_counts.items())),
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "policy": {
            "immutable_legacy_evidence_preserved": True,
            "discovery_detail_not_relabelled_as_canonical": True,
            "canonical_reason_enum_fixed": True,
            "unknown_reason_fails_closed": True,
            "accepted_rejected_collision_fails_closed": True,
            "reason_form_consistency_required": True,
            "rejection_provenance_required": True,
            "source_adapter_domain_binding_required": True,
            "source_adapter_timezone_binding_required": True,
            "retrieved_at_not_before_published_at": True,
        },
    }


def run_rejections() -> None:
    accepted = load_ndjson(EVENTS_PATH)
    rejected = load_ndjson(REJECTED_PATH)
    result = audit_rejections(accepted, rejected)
    REJECTION_OUTPUT.write_text(
        json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"rejection_reason_audit={result['status']} "
        f"rejected={result['rejected_events_total']} issues={len(result['issues'])}"
    )
    if result["status"] != "PASS":
        raise SystemExit(1)


EXPECTED_POLICY = {
    "primary_only": True,
    "freshness_window_hours": 24,
    "fail_closed": True,
    "no_search_snippet_dates": True,
    "dedupe_key": "event_id",
    "require_explicit_sec_cik": True,
}

ADAPTER_URL_RULES = {
    "sec_edgar": ("www.sec.gov", "/edgar/browse/"),
    "tdnet_public": ("www.release.tdnet.info", "/inbs/"),
    "opendart": ("englishdart.fss.or.kr", "/"),
}


def _issue(issues: list[dict[str, str]], code: str, source_id: str, detail: str) -> None:
    issues.append({"code": code, "source_id": source_id, "detail": detail})


def _valid_official_url(adapter: str, value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    rule = ADAPTER_URL_RULES.get(adapter)
    if rule is None:
        return False
    host, path_prefix = rule
    return parsed.scheme == "https" and parsed.hostname == host and parsed.path.startswith(path_prefix)


def _sec_url_cik(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlparse(value)
        values = parse_qs(parsed.query, keep_blank_values=True).get("CIK", [])
    except (ValueError, TypeError):
        return None
    if len(values) != 1 or not re.fullmatch(r"\d{1,10}", values[0]):
        return None
    cik = int(values[0])
    return cik if cik > 0 else None


def audit_registry(registry: dict) -> dict:
    issues: list[dict[str, str]] = []

    if registry.get("schema_version") != "earnings-source-registry.v1":
        _issue(issues, "INVALID_SCHEMA_VERSION", "<registry>", "schema_version must be earnings-source-registry.v1")

    policy = registry.get("policy")
    if not isinstance(policy, dict):
        _issue(issues, "MISSING_POLICY", "<registry>", "policy must be an object")
        policy = {}
    for key, expected in EXPECTED_POLICY.items():
        if policy.get(key) != expected:
            _issue(issues, "UNSAFE_POLICY", "<registry>", f"policy.{key} must equal {expected!r}")

    sources = registry.get("sources")
    if not isinstance(sources, list) or not sources:
        _issue(issues, "MISSING_SOURCES", "<registry>", "sources must be a non-empty array")
        sources = []

    seen_ids: set[str] = set()
    seen_sec_ciks: set[int] = set()
    seen_company_ids: set[str] = set()
    adapter_counts: dict[str, int] = {}
    enabled_count = 0
    disabled_count = 0

    for index, source in enumerate(sources):
        if not isinstance(source, dict):
            _issue(issues, "INVALID_SOURCE", f"<index:{index}>", "source must be an object")
            continue

        source_id = source.get("id")
        sid = source_id if isinstance(source_id, str) and source_id else f"<index:{index}>"
        if not isinstance(source_id, str) or not source_id:
            _issue(issues, "MISSING_SOURCE_ID", sid, "id must be a non-empty string")
        elif source_id in seen_ids:
            _issue(issues, "DUPLICATE_SOURCE_ID", sid, "source id must be unique")
        else:
            seen_ids.add(source_id)

        adapter = source.get("adapter")
        if adapter not in ADAPTER_URL_RULES:
            _issue(issues, "UNSUPPORTED_ADAPTER", sid, f"unsupported adapter: {adapter!r}")
            adapter_name = str(adapter)
        else:
            adapter_name = adapter
        adapter_counts[adapter_name] = adapter_counts.get(adapter_name, 0) + 1

        enabled = source.get("enabled")
        if not isinstance(enabled, bool):
            _issue(issues, "INVALID_ENABLED_FLAG", sid, "enabled must be boolean")
            enabled = False
        if enabled:
            enabled_count += 1
        else:
            disabled_count += 1
            reason = source.get("disabled_reason")
            if not isinstance(reason, str) or not reason.strip():
                _issue(issues, "MISSING_DISABLED_REASON", sid, "disabled sources require disabled_reason")

        if not _valid_official_url(adapter_name, source.get("official_source")):
            _issue(
                issues,
                "NON_PRIMARY_OFFICIAL_SOURCE",
                sid,
                "official_source must use the adapter's allow-listed HTTPS primary domain/path",
            )

        for field in ("name",):
            if not isinstance(source.get(field), str) or not source[field].strip():
                _issue(issues, "MISSING_REQUIRED_FIELD", sid, f"{field} must be a non-empty string")

        if adapter == "sec_edgar":
            cik = source.get("cik")
            if not isinstance(cik, int) or isinstance(cik, bool) or cik <= 0 or cik > 9_999_999_999:
                _issue(issues, "INVALID_SEC_CIK", sid, "SEC source requires a positive integer CIK of at most 10 digits")
            elif cik in seen_sec_ciks:
                _issue(issues, "DUPLICATE_SEC_CIK", sid, f"CIK {cik} is registered more than once")
            else:
                seen_sec_ciks.add(cik)

            url_cik = _sec_url_cik(source.get("official_source"))
            if url_cik is None:
                _issue(issues, "MISSING_SEC_URL_CIK", sid, "SEC official_source must contain exactly one numeric CIK query parameter")
            elif isinstance(cik, int) and not isinstance(cik, bool) and url_cik != cik:
                _issue(issues, "SEC_URL_CIK_MISMATCH", sid, f"official_source CIK {url_cik} does not match registry CIK {cik}")

            ticker = source.get("ticker")
            if not isinstance(ticker, str) or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", ticker):
                _issue(issues, "INVALID_SEC_TICKER", sid, "SEC source requires a normalized uppercase ticker")

            if isinstance(source_id, str) and source_id:
                if source_id in seen_company_ids:
                    _issue(issues, "DUPLICATE_COMPANY_ID", sid, "company id must be globally unique")
                else:
                    seen_company_ids.add(source_id)

        elif adapter == "tdnet_public":
            codes = source.get("codes")
            companies = source.get("companies")
            if not isinstance(codes, list) or not codes:
                _issue(issues, "INVALID_TDNET_CODES", sid, "TDnet source requires a non-empty codes array")
                codes = []
            normalized_codes = [code for code in codes if isinstance(code, str) and re.fullmatch(r"\d{4}", code)]
            if len(normalized_codes) != len(codes) or len(set(normalized_codes)) != len(normalized_codes):
                _issue(issues, "INVALID_TDNET_CODES", sid, "TDnet codes must be unique four-digit strings")
            if not isinstance(companies, dict):
                _issue(issues, "INVALID_TDNET_COMPANIES", sid, "TDnet source requires companies mapping")
                companies = {}
            if set(companies) != set(normalized_codes):
                _issue(issues, "TDNET_CODE_COMPANY_MISMATCH", sid, "companies keys must exactly match codes")

            for code in normalized_codes:
                company = companies.get(code)
                if not isinstance(company, dict):
                    continue
                company_id = company.get("id")
                if not isinstance(company_id, str) or not company_id:
                    _issue(issues, "MISSING_TDNET_COMPANY_ID", sid, f"company {code} requires id")
                elif company_id in seen_company_ids:
                    _issue(issues, "DUPLICATE_COMPANY_ID", sid, f"company id {company_id} is registered more than once")
                else:
                    seen_company_ids.add(company_id)
                if company.get("ticker") != code:
                    _issue(issues, "TDNET_TICKER_CODE_MISMATCH", sid, f"company {code} ticker must equal code")
                if not isinstance(company.get("name"), str) or not company["name"].strip():
                    _issue(issues, "MISSING_REQUIRED_FIELD", sid, f"company {code} name must be non-empty")

        elif adapter == "opendart":
            if enabled:
                _issue(
                    issues,
                    "OPENDART_ENABLED_WITHOUT_AUTH_CONTRACT",
                    sid,
                    "OpenDART sources remain fail-closed until the authenticated exact-timestamp adapter contract exists",
                )

    return {
        "schema_version": "earnings-source-registry-audit.v1",
        "status": "PASS" if not issues else "FAIL",
        "issues": issues,
        "summary": {
            "source_count": len(sources),
            "enabled_source_count": enabled_count,
            "disabled_source_count": disabled_count,
            "company_id_count": len(seen_company_ids),
            "adapter_counts": dict(sorted(adapter_counts.items())),
        },
        "contract": {
            "primary_domains_allow_listed": True,
            "unsafe_policy_mutation_rejected": True,
            "duplicate_source_and_company_identity_rejected": True,
            "sec_registry_cik_bound_to_official_url": True,
            "disabled_sources_require_reason": True,
            "opendart_remains_fail_closed_without_authenticated_timestamp_contract": True,
        },
    }


def run_registry(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", type=Path, default=REGISTRY_PATH)
    parser.add_argument("--output", type=Path, default=REGISTRY_OUTPUT)
    args = parser.parse_args(argv)

    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    result = audit_registry(registry)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "PASS" else 1


# These artifacts are actual-only surfaces. Consensus/estimate data must live in a
# separately sourced and audited contract before it can be introduced anywhere here.
ACTUAL_ONLY_ARTIFACTS = (
    LEDGER_DIR / "events.ndjson",
    LEDGER_DIR / "verified_revenue_latest.json",
    LEDGER_DIR / "verified_revenue_growth_latest.json",
    LEDGER_DIR / "publication_latest.json",
    CONTRACT_PUBLIC_PATH,
)

FORBIDDEN_KEY_TOKENS = (
    "consensus",
    "estimate",
    "estimated",
    "expected",
    "forecast",
    "analyst",
    "street",
    "beat",
    "miss",
    "surprise",
)

# Value-side checks are intentionally restricted to semantic enum-like strings.
# Free-form provenance text may explain that consensus is unsupported and must not
# be rejected merely for containing the word in a sentence.
FORBIDDEN_SEMANTIC_VALUES = frozenset(
    {
        "consensus",
        "estimate",
        "estimated",
        "expected",
        "forecast",
        "analyst",
        "street",
        "beat",
        "miss",
        "surprise",
        "analyst_estimate",
        "analyst_consensus",
        "street_estimate",
        "street_consensus",
        "consensus_estimate",
        "consensus_forecast",
    }
)


def load_payload(path: Path) -> object:
    if path.suffix == ".ndjson":
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return json.loads(path.read_text(encoding="utf-8"))


def iter_key_paths(value: object, prefix: str = "$"):
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}"
            yield path, str(key)
            yield from iter_key_paths(child, path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from iter_key_paths(child, f"{prefix}[{index}]")


def iter_string_value_paths(value: object, prefix: str = "$"):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from iter_string_value_paths(child, f"{prefix}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from iter_string_value_paths(child, f"{prefix}[{index}]")
    elif isinstance(value, str):
        yield prefix, value


def forbidden_token(key: str) -> str | None:
    normalized = key.lower().replace("-", "_")
    for token in FORBIDDEN_KEY_TOKENS:
        if token in normalized:
            return token
    return None


def normalize_semantic_value(value: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", value.strip().lower())).strip("_")


def forbidden_semantic_value(value: str) -> str | None:
    normalized = normalize_semantic_value(value)
    if normalized in FORBIDDEN_SEMANTIC_VALUES:
        return normalized
    return None


def audit_artifacts(paths: tuple[Path, ...] = ACTUAL_ONLY_ARTIFACTS) -> dict:
    issues: list[dict] = []
    checked_artifacts: list[str] = []
    checked_keys_total = 0
    checked_string_values_total = 0

    for path in paths:
        try:
            relative = str(path.relative_to(ROOT))
        except ValueError:
            relative = str(path)

        if not path.exists():
            issues.append(
                {
                    "code": "ACTUAL_ONLY_ARTIFACT_MISSING",
                    "artifact": relative,
                }
            )
            continue

        checked_artifacts.append(relative)
        try:
            payload = load_payload(path)
        except (json.JSONDecodeError, OSError) as exc:
            issues.append(
                {
                    "code": "ACTUAL_ONLY_ARTIFACT_UNREADABLE",
                    "artifact": relative,
                    "detail": str(exc),
                }
            )
            continue

        for key_path, key in iter_key_paths(payload):
            checked_keys_total += 1
            token = forbidden_token(key)
            if token:
                issues.append(
                    {
                        "code": "CONSENSUS_FIELD_IN_ACTUAL_ONLY_ARTIFACT",
                        "artifact": relative,
                        "key_path": key_path,
                        "matched_token": token,
                    }
                )

        for value_path, value in iter_string_value_paths(payload):
            checked_string_values_total += 1
            matched_value = forbidden_semantic_value(value)
            if matched_value:
                issues.append(
                    {
                        "code": "CONSENSUS_SEMANTIC_VALUE_IN_ACTUAL_ONLY_ARTIFACT",
                        "artifact": relative,
                        "value_path": value_path,
                        "matched_value": matched_value,
                    }
                )

    return {
        "schema_version": "earnings-consensus-separation-audit.v2",
        "checked_artifacts": checked_artifacts,
        "checked_artifacts_total": len(checked_artifacts),
        "checked_keys_total": checked_keys_total,
        "checked_string_values_total": checked_string_values_total,
        "forbidden_key_tokens": list(FORBIDDEN_KEY_TOKENS),
        "forbidden_semantic_values": sorted(FORBIDDEN_SEMANTIC_VALUES),
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": (
            "Actual-only earnings ledger, verified metrics, derived growth and public API "
            "must not contain consensus or estimate fields or semantic enum values. Consensus "
            "data requires a separate source contract and audit before publication."
        ),
    }


def run_consensus() -> None:
    payload = audit_artifacts()
    CONSENSUS_OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"consensus separation audit: status={payload['status']} "
        f"artifacts={payload['checked_artifacts_total']} keys={payload['checked_keys_total']} "
        f"string_values={payload['checked_string_values_total']} issues={len(payload['issues'])}"
    )
    if payload["status"] != "PASS":
        raise SystemExit(1)


def run_event_audit(audit: Callable, output: Path) -> int:
    result = audit(load_ndjson(EVENTS_PATH))
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def audit_verified_revenue_lineage(events_path: Path, metrics_path: Path, evidence_path: Path) -> dict:
    events = load_ndjson(events_path)
    metrics_doc = json.loads(metrics_path.read_text(encoding="utf-8"))
    evidence_doc = json.loads(evidence_path.read_text(encoding="utf-8"))
    metrics = metrics_doc.get("metrics", [])
    issues = {
        code for document, code in
        ((metrics_doc, "VERIFIED_METRICS_NOT_PASS"), (evidence_doc, "EVIDENCE_NOT_PASS"))
        if document.get("status") != "PASS" or document.get("issues")
    }
    with TemporaryDirectory(prefix="earnings-revenue-lineage-") as directory:
        work = Path(directory)
        source, output = work / "input.json", work / "report.json"
        source.write_text(json.dumps({
            "events": events, "proofs": evidence_doc.get("evidence", []),
            "metrics": [{"key": row.get("event_id") or None, "label": str(row.get("event_id")), "record": row}
                        for row in metrics],
        }), encoding="utf-8")
        _run_dbt_audit(work, "run-operation", "export_revenue_lineage", "--args", json.dumps({
            "source": str(source), "output": str(output),
        }))
        report, = json.loads(output.read_text(encoding="utf-8"))
    issues.update(report["issues"])
    for index in report["source_url_indices"]:
        metric = metrics[index]
        parsed = urlparse(metric.get("source_url", ""))
        if parsed.scheme != "https" or parsed.netloc != "data.sec.gov" or not parsed.path.startswith("/api/xbrl/companyfacts/CIK"):
            issues.add(f"NON_PRIMARY_METRIC_SOURCE:{metric.get('event_id')}")
    checked = report["checked_metrics_total"]
    if metrics_doc.get("verified_metrics_total") != checked:
        issues.add("VERIFIED_METRIC_COUNT_MISMATCH")

    return {
        "schema_version": "verified-revenue-lineage-audit.v1",
        "checked_metrics_total": checked,
        "issues": sorted(issues),
        "status": "PASS" if not issues else "FAIL",
        "contract": "Every persisted SEC revenue metric must trace to the same fresh accepted 10-K/10-Q event and PASS primary-source evidence; mismatches fail closed.",
    }


def run_verified_revenue_lineage(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", default="data/earnings_ledger/events.ndjson")
    parser.add_argument("--metrics", default="data/earnings_ledger/verified_revenue_latest.json")
    parser.add_argument("--evidence", default="data/earnings_ledger/evidence_latest.json")
    parser.add_argument("--output", default="data/earnings_ledger/verified_revenue_lineage_audit_latest.json")
    args = parser.parse_args(argv)
    result = audit_verified_revenue_lineage(Path(args.events), Path(args.metrics), Path(args.evidence))
    Path(args.output).write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1






def acceptance_for_accession(payload: dict[str, Any], accession: str) -> str | None:
    recent = payload.get("filings", {}).get("recent", {})
    accessions = recent.get("accessionNumber", [])
    accepted = recent.get("acceptanceDateTime", [])
    for index, candidate in enumerate(accessions):
        if candidate == accession:
            if index >= len(accepted):
                return None
            value = accepted[index]
            return str(value) if value else None
    return None


def verify_sec_event(event: dict[str, Any], payload: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    event_id = event.get("event_id")
    accession = str(event.get("accession_number") or "")
    issues: list[dict[str, Any]] = []
    item: dict[str, Any] = {
        "event_id": event_id,
        "company_id": event.get("company_id"),
        "accession_number": accession or None,
        "ledger_published_at": event.get("published_at"),
        "verification_source": "SEC submissions acceptanceDateTime",
    }
    if not accession:
        issues.append({"code": "MISSING_SEC_ACCESSION", "event_id": event_id})
        item["status"] = "FAIL"
        return item, issues

    primary = acceptance_for_accession(payload, accession)
    item["primary_acceptance_at"] = primary
    if not primary:
        issues.append({"code": "ACCESSION_NOT_FOUND_IN_SEC_RECENT", "event_id": event_id, "accession_number": accession})
        item["status"] = "FAIL"
        return item, issues

    try:
        ledger_dt = parse_dt(str(event.get("published_at") or ""))
        primary_dt = parse_dt(primary)
    except (ValueError, TypeError) as exc:
        issues.append({"code": "INVALID_PUBLISHED_TIMESTAMP", "event_id": event_id, "detail": str(exc)})
        item["status"] = "FAIL"
        return item, issues

    item["ledger_published_at_utc"] = iso(ledger_dt)
    item["primary_acceptance_at_utc"] = iso(primary_dt)
    delta_seconds = abs((ledger_dt - primary_dt).total_seconds())
    item["delta_seconds"] = delta_seconds
    if delta_seconds != 0:
        issues.append(
            {
                "code": "SEC_PUBLISHED_AT_MISMATCH",
                "event_id": event_id,
                "ledger_published_at": iso(ledger_dt),
                "primary_acceptance_at": iso(primary_dt),
                "delta_seconds": delta_seconds,
            }
        )
        item["status"] = "FAIL"
    else:
        item["status"] = "PASS"
    return item, issues


def audit_published_at(events: list[dict[str, Any]], payloads_by_cik: dict[int, dict[str, Any]]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    seen: set[str] = set()
    non_sec_events = 0

    for event in events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            issues.append({"code": "MISSING_EVENT_ID"})
            continue
        if event_id in seen:
            issues.append({"code": "DUPLICATE_EVENT_ID", "event_id": event_id})
            continue
        seen.add(event_id)
        if event.get("source_adapter") != "sec_edgar":
            non_sec_events += 1
            continue
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            issues.append({"code": "INVALID_SEC_CIK", "event_id": event_id})
            continue
        payload = payloads_by_cik.get(cik)
        if payload is None:
            issues.append({"code": "MISSING_SEC_SUBMISSIONS_PAYLOAD", "event_id": event_id, "cik": cik})
            continue
        item, event_issues = verify_sec_event(event, payload)
        items.append(item)
        issues.extend(event_issues)

    return {
        "schema_version": "earnings-published-at-audit.v1",
        "run_at": iso(datetime.now(timezone.utc)),
        "events_total": len(events),
        "sec_events_total": len(items),
        "non_sec_events_not_independently_reverified": non_sec_events,
        "items": items,
        "issues": issues,
        "status": "PASS" if not issues else "FAIL",
        "contract": "SEC ledger published_at must exactly equal SEC submissions acceptanceDateTime; no date-only or crawl-time substitution",
    }


def run_published_at() -> int:
    events = load_ndjson(EVENTS_PATH)
    user_agent = os.environ.get("SEC_USER_AGENT", "")
    payloads: dict[int, dict[str, Any]] = {}
    for event in events:
        if event.get("source_adapter") != "sec_edgar":
            continue
        try:
            cik = int(event["cik"])
        except (KeyError, TypeError, ValueError):
            continue
        if cik not in payloads:
            payloads[cik] = request_json(API_URLS["submissions"].format(cik=cik), user_agent)

    result = audit_published_at(events, payloads)
    PUBLISHED_AT_OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


def main_audit_earnings_contract(argv: list[str] | None = None) -> int | None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=(
        "accounting-basis", "metric-accounting-basis", "semantic-duplicates", "reporting-periods", "rejection-reasons",
        "source-registry", "consensus-separation", "verified-revenue-lineage", "published-at",
    ))
    args, rest = parser.parse_known_args(argv)
    if args.check == "source-registry":
        return run_registry(rest)
    if args.check == "verified-revenue-lineage":
        return run_verified_revenue_lineage(rest)
    if rest:
        parser.error("unrecognized arguments: " + " ".join(rest))
    if args.check == "published-at":
        return run_published_at()
    if args.check == "metric-accounting-basis":
        return write_metric_basis()
    if args.check == "accounting-basis":
        return run_event_audit(audit_accounting_basis, BASIS_OUTPUT)
    if args.check == "semantic-duplicates":
        return run_event_audit(audit_semantic_duplicates, DUPLICATES_OUTPUT)
    if args.check == "reporting-periods":
        return run_event_audit(audit_reporting_periods, PERIOD_OUTPUT)
    if args.check == "rejection-reasons":
        return run_rejections()
    return run_consensus()


# === Consolidated section: update_nand_kpis ===
SOURCE = ROOT / "data/financial_db/nand_kpi_sources.json"
LEDGER = ROOT / "data/financial_db/nand_kpi_observations.json"
STATE = ROOT / "data/financial_db/nand_kpi_collection_state.json"
UA = os.getenv("NAND_KPI_USER_AGENT") or "KAFKA2306 NAND KPI collector"
SEC_UA = os.getenv("SEC_USER_AGENT") or "KAFKA2306 semiconductor-earnings-model (contact@kafka2306.dev)"
PARSER_VERSION = "2026-12-13.v2"
MONTHS = {
    name.lower(): index
    for index, full in enumerate(
        "January February March April May June July August September October November December".split(),
        1,
    )
    for name in (full, full[:3])
}
PAGE_LIMIT = 20
DOCUMENT_LIMIT = 40


_DATE_PATTERNS = (
    re.compile(r"(?P<year>20\d{2})[-_/](?P<month>0?[1-9]|1[0-2])[-_/](?P<day>0?[1-9]|[12]\d|3[01])"),
    re.compile(r"(?<!\d)(?P<year>20\d{2})(?P<month>0[1-9]|1[0-2])(?P<day>0[1-9]|[12]\d|3[01])(?!\d)"),
)


def content_sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _parse_seen_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def date_from_url(url: str) -> date | None:
    for pattern in _DATE_PATTERNS:
        match = pattern.search(url)
        if not match:
            continue
        try:
            return date(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
            )
        except ValueError:
            continue
    return None


def candidate_date(candidate: dict[str, Any]) -> date | None:
    return (
        _parse_seen_date(candidate.get("period_end"))
        or _parse_seen_date(candidate.get("as_of"))
        or date_from_url(str(candidate.get("source_url") or ""))
    )


def previous_document_map(previous_source_state: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(previous_source_state, dict):
        return {}
    documents = previous_source_state.get("documents", [])
    if not isinstance(documents, list):
        return {}
    return {
        str(item.get("source_url")): dict(item)
        for item in documents
        if isinstance(item, dict) and item.get("source_url")
    }


def _discovery_rank(candidate: dict[str, Any]) -> int:
    value = candidate.get("discovery_rank")
    return value if isinstance(value, int) and value >= 0 else 10**9


def _prefer_candidate(
    candidate: dict[str, Any],
    existing: dict[str, Any],
) -> bool:
    candidate_observed = candidate_date(candidate)
    existing_observed = candidate_date(existing)
    if candidate_observed is not None and existing_observed is None:
        return True
    if candidate_observed is None and existing_observed is not None:
        return False
    if candidate_observed is not None and existing_observed is not None:
        if candidate_observed != existing_observed:
            return candidate_observed > existing_observed
    return _discovery_rank(candidate) < _discovery_rank(existing)


def prioritize_candidates(
    candidates: Iterable[dict[str, Any]],
    previous_documents: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return unique candidates with unprocessed and recent documents first.

    Ordering never depends on dictionary insertion order or URL lexical order.
    A document absent from the persisted collection state is always considered
    before a previously checked document. Within each group, explicit reporting
    dates and dates embedded in URLs are sorted newest first. If dates are not
    available, the source page's discovery order is used.
    """
    unique: dict[str, dict[str, Any]] = {}
    for raw in candidates:
        url = str(raw.get("source_url") or "")
        if not url:
            continue
        candidate = dict(raw)
        candidate["source_url"] = url
        existing = unique.get(url)
        if existing is None or _prefer_candidate(candidate, existing):
            unique[url] = candidate

    def key(candidate: dict[str, Any]) -> tuple[int, int, int, str]:
        url = candidate["source_url"]
        previous = previous_documents.get(url)
        processed = bool(
            previous
            and previous.get("parse_status") in {"parsed", "no_kpi", "unchanged"}
            and previous.get("parser_version") == PARSER_VERSION
        )
        observed_date = candidate_date(candidate)
        ordinal = observed_date.toordinal() if observed_date else 0
        return (
            1 if processed else 0,
            -ordinal,
            _discovery_rank(candidate),
            url,
        )

    return sorted(unique.values(), key=key)


def select_candidates(
    candidates: Iterable[dict[str, Any]],
    previous_documents: dict[str, dict[str, Any]],
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if limit < 1:
        raise ValueError("candidate limit must be positive")
    ordered = prioritize_candidates(candidates, previous_documents)
    selected = ordered[:limit]
    skipped = [
        {
            "source_url": item["source_url"],
            "reason": "candidate_limit",
            "candidate_date": (
                candidate_date(item).isoformat() if candidate_date(item) else None
            ),
            "previously_processed": item["source_url"] in previous_documents,
        }
        for item in ordered[limit:]
    ]
    return selected, skipped


def should_parse_document(
    previous: dict[str, Any] | None,
    current_content_sha256: str,
) -> bool:
    if not previous:
        return True
    if previous.get("parser_version") != PARSER_VERSION:
        return True
    if previous.get("content_sha256") != current_content_sha256:
        return True
    return previous.get("parse_status") not in {"parsed", "no_kpi", "unchanged"}


def build_document_state(
    *,
    candidate: dict[str, Any],
    previous: dict[str, Any] | None,
    checked_at: str,
    content_hash: str | None,
    parse_status: str,
    observation_count: int = 0,
    error: Exception | None = None,
) -> dict[str, Any]:
    discovered_at = (
        previous.get("first_discovered_at")
        if previous and previous.get("first_discovered_at")
        else checked_at
    )
    result = {
        "source_url": candidate["source_url"],
        "first_discovered_at": discovered_at,
        "last_checked_at": checked_at,
        "content_sha256": content_hash,
        "parse_status": parse_status,
        "parser_version": PARSER_VERSION,
        "period_end": candidate.get("period_end"),
        "as_of": candidate.get("as_of"),
        "observation_count": observation_count,
        "retry_count": int(previous.get("retry_count", 0)) if previous else 0,
    }
    if error is not None:
        result["retry_count"] += 1
        result["error_type"] = type(error).__name__
        result["error_message"] = str(error)[:300]
    return result


BAND_POLICY_ID = "qualitative-percentage-band.v1"


def _clean(text: str) -> str:
    return (
        re.sub(
            r"\s+",
            " ",
            text.replace("–", "-").replace("—", "-").replace("％", "%").replace("\u00a0", " "),
        )
        .strip()
        .lower()
    )


def percentage_interval(phrase: str, *, direction: str = "increase") -> tuple[float, float]:
    """Map a disclosed qualitative percentage phrase to an auditable ratio interval."""
    text = _clean(phrase)
    if text in {"flat", "unchanged"}:
        return (0.0, 0.0)
    sign = -1.0 if direction in {"decline", "decrease", "down"} else 1.0
    exact = re.search(r"(?:(almost|approximately|about|around)\s*)?(\d+(?:\.\d+)?)\s*%", text)
    decade = re.search(r"\b(low|mid|high)(?:-to-(low|mid|high))?[- ]?(?:(\d{2})s\b|(\d{1,2})\s*%(?:\s*range\b)?)", text)
    if decade and decade.group(3) is not None or (decade and decade.group(4) is not None):
        offsets = {"low": (1, 3), "mid": (4, 6), "high": (7, 9)}
        base = int(decade.group(3) or decade.group(4))
        low = (base + offsets[decade.group(1)][0]) / 100.0
        high = (base + offsets[decade.group(2) or decade.group(1)][1]) / 100.0
        return (-high, -low) if sign < 0 else (low, high)
    if exact:
        qualifier = exact.group(1) or ""
        value = float(exact.group(2)) / 100.0
        if qualifier == "almost":
            low, high = round(max(value - 0.01, 0.0), 6), round(value, 6)
        else:
            spread = 0.005 if qualifier in {"approximately", "about", "around"} else 0.0
            low, high = max(value - spread, 0.0), value + spread
        return (round(-high, 6), round(-low, 6)) if sign < 0 else (round(low, 6), round(high, 6))
    teens = re.search(r"\b(low|mid|high)(?:-to-(low|mid|high))?[- ]?teens\b", text)
    if teens:
        offsets = {"low": (11, 13), "mid": (14, 16), "high": (17, 19)}
        low = offsets[teens.group(1)][0] / 100.0
        high = offsets[teens.group(2) or teens.group(1)][1] / 100.0
        return (-high, -low) if sign < 0 else (low, high)
    single = re.search(r"\b(low|mid|high)(?:-to-(low|mid|high))?[- ]?single[- ]digit", text)
    if single:
        offsets = {"low": (1, 3), "mid": (4, 6), "high": (7, 9)}
        low = offsets[single.group(1)][0] / 100.0
        high = offsets[single.group(2) or single.group(1)][1] / 100.0
        return (-high, -low) if sign < 0 else (low, high)
    double = re.search(r"\b(low|mid|high)(?:-to-(low|mid|high))?[- ]?double[- ]digit", text)
    if double:
        offsets = {"low": (10, 13), "mid": (14, 16), "high": (17, 19)}
        low = offsets[double.group(1)][0] / 100.0
        high = offsets[double.group(2) or double.group(1)][1] / 100.0
        return (-high, -low) if sign < 0 else (low, high)
    raise ValueError(f"Unsupported qualitative percentage phrase: {phrase!r}")


def extract_micron_nand_kpis(text: str) -> dict[str, Any]:
    """Parse the Micron NAND results section, not nearby DRAM or outlook text.

    Official prepared remarks vary between qualitative bands and exact percentages.
    A section must contain both shipment and price changes; otherwise fail closed.
    """
    normalized = re.sub(r"\s+", " ", text.replace("–", "-").replace("—", "-"))
    normalized = re.sub(r"(?i)\b(low|mid|high)-\s*to-", r"\1-to-", normalized)
    anchor = re.search(
        r"\bNAND\b\s+Fiscal\s+Q[1-4]\s+NAND\s+revenue\b",
        normalized,
        flags=re.IGNORECASE,
    )
    if not anchor:
        raise ValueError("Micron NAND KPI paragraph not found")

    section = normalized[anchor.end():anchor.end() + 1050]
    shipments = re.search(
        r"\b(?:NAND\s+)?bit shipments\s+"
        r"(?P<direction>increased|were up|declined|decreased|were down)\b",
        section[:650],
        flags=re.IGNORECASE,
    )
    if not shipments:
        raise ValueError("Micron NAND shipment change not found")
    price = re.search(
        r"\bprices\s+(?P<direction>increased|were up|declined|decreased|were down)\b",
        section[shipments.end():shipments.end() + 330],
        flags=re.IGNORECASE,
    )
    if not price:
        raise ValueError("Micron NAND price change not found")

    price_start = shipments.end() + price.start()
    phrase_pattern = (
        r"(?i)\b(?:(?:low|mid|high)(?:-to-(?:low|mid|high))?[- ]?"
        r"(?:single[- ]digit|double[- ]digit|teens|\d{2}s)|"
        r"(?:approximately|about|around)\s*\d+(?:\.\d+)?\s*%|"
        r"\d+(?:\.\d+)?\s*%)"
    )

    def parse(statement: str) -> dict[str, Any]:
        direction = (
            "decline"
            if re.search(r"\b(?:declined|decreased|were down)\b", statement, re.I)
            else "increase"
        )
        match = re.search(phrase_pattern, statement)
        if not match:
            raise ValueError(f"No supported percentage phrase in {statement!r}")
        phrase = match.group(0)
        low, high = percentage_interval(phrase, direction=direction)
        return {
            "value_low": low,
            "value_high": high,
            "reported_text": statement[:match.end()].strip(),
            "reported_phrase": phrase,
        }

    return {
        "bit_shipments": parse(section[shipments.start():price_start]),
        "asp": parse(section[price_start:price_start + 190]),
    }


class Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, str]] = []
        self.href: str | None = None
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self.href = dict(attrs).get("href")
            self.text = []

    def handle_data(self, data: str) -> None:
        if self.href is not None:
            self.text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self.href is not None:
            self.items.append((self.href, " ".join(self.text).strip()))
            self.href = None
            self.text = []


def load(path: Path, default: Any | None = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def fetch(url: str) -> tuple[bytes, str]:
    host = (urlparse(url).hostname or "").lower()
    agent = SEC_UA if host.endswith(".sec.gov") else UA
    if host.endswith(".sec.gov"):
        time.sleep(0.2)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": agent, "Accept": "text/html,application/pdf,application/json,*/*"},
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        return response.read(), response.headers.get_content_type()


def allowed(url: str, domains: list[str]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def links(url: str, body: bytes, domains: list[str]) -> list[dict[str, Any]]:
    parser = Links()
    parser.feed(body.decode("utf-8", errors="replace"))
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for discovery_rank, (href, text) in enumerate(parser.items):
        absolute = urljoin(url, href)
        label = f"{text} {absolute}".lower()
        if absolute in seen or not allowed(absolute, domains):
            continue
        if not any(
            word in label
            for word in (
                "earnings",
                "financial",
                "result",
                "presentation",
                "prepared",
                "remarks",
                "script",
                "quarter",
            )
        ):
            continue
        seen.add(absolute)
        result.append(
            {
                "url": absolute,
                "text": text,
                "discovery_rank": discovery_rank,
            }
        )
    return result


def pdf_text(content: bytes) -> str:
    with tempfile.TemporaryDirectory() as directory:
        pdf = Path(directory) / "document.pdf"
        text = Path(directory) / "document.txt"
        pdf.write_bytes(content)
        try:
            subprocess.run(
                ["pdftotext", "-layout", str(pdf), str(text)],
                check=True,
                capture_output=True,
                text=True,
            )
            return text.read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, subprocess.CalledProcessError) as exc:
            try:
                import pypdf
            except ImportError as import_exc:
                raise RuntimeError("pdftotext (poppler-utils) or pypdf is required") from (exc or import_exc)
            reader = pypdf.PdfReader(io.BytesIO(content))
            if reader.is_encrypted:
                reader.decrypt("")
            return "\n".join((page.extract_text() or "") for page in reader.pages)


def parse_date(value: str) -> str:
    match = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})", value.strip())
    if not match or match.group(1).lower() not in MONTHS:
        raise ValueError(value)
    return date(
        int(match.group(3)),
        MONTHS[match.group(1).lower()],
        int(match.group(2)),
    ).isoformat()


def infer(text: str, fallback: dict[str, Any]) -> dict[str, Any] | None:
    result = dict(fallback)
    flat = re.sub(r"\s+", " ", text)
    if not result.get("period_end"):
        match = re.search(
            r"(?i)(?:quarter|three months|period)\s+ended\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})",
            flat,
        )
        if match:
            result["period_end"] = parse_date(match.group(1))
    match = re.search(r"(?i)(?:fiscal\s+)?Q([1-4])\s*(?:FY)?\s*(20\d{2})", flat)
    if match:
        result.setdefault("fiscal_period", "Q" + match.group(1))
        result.setdefault("fiscal_year", int(match.group(2)))
    if not result.get("as_of"):
        dates = re.findall(r"([A-Z][a-z]+\s+\d{1,2},\s+20\d{2})", flat[:4000])
        if dates:
            result["as_of"] = parse_date(dates[0])
    if not result.get("period_end"):
        return None
    result.setdefault("as_of", result["period_end"])
    result.setdefault("document_type", "earnings_presentation")
    return result


def extract_kioxia_nand_kpis(text: str) -> dict[str, dict[str, Any]] | None:
    """Parse Kioxia financial presentation Bit Growth (QoQ) and ASP (QoQ) slides."""
    flat = re.sub(
        r"\s+",
        " ",
        text.replace("–", "-").replace("—", "-").replace("％", "%").replace("（", "(").replace("）", ")"),
    )
    flat = re.sub(r"(?i)\b(low|mid|high)-\s*to-", r"\1-to-", flat)
    phrase_pattern = (
        r"(?i)\b(?:flat|(?:(?:low|mid|high)(?:-to-(?:low|mid|high))?[- ]?"
        r"(?:single[- ]digit|double[- ]digit|teens|\d{2}s|\d{1,2}\s*%\s*(?:range)?)|"
        r"(?:almost|approximately|about|around)\s*\d+(?:\.\d+)?\s*%|\d+(?:\.\d+)?\s*%)"
        r"(?:\s*%?\s*(?:increase|decrease|decline))?)"
    )

    def parse_kpi(label_pattern: str) -> dict[str, Any] | None:
        m = re.search(label_pattern + r"\s*(.{1,100})", flat, re.I)
        if not m:
            return None
        snippet = m.group(1)
        # Keep only up to the next metric/footnote boundary
        snippet = re.split(r"(?i)(?:\bASP\d*\s*\(QoQ\)|\bMargin\b|\bEarnings\s+Per\s+Share|\bCame\s+in\b|\bLike-for-Like\b)", snippet)[0].strip()
        if re.search(r"(?i)\bmore than doubled\b", snippet):
            return None
        hit = re.search(phrase_pattern, snippet)
        if not hit:
            return None
        phrase = hit.group(0).strip()
        direction = "decline" if re.search(r"(?i)\b(?:decrease|decline|down)\b", snippet) else "increase"
        if _clean(phrase) != "flat" and not re.search(r"(?i)\b(?:increase|decrease|decline)\b", snippet):
            return None
        clean_phrase = re.sub(r"(?i)\s+(?:increase|decrease|decline)\s*$", "", phrase).strip()
        low, high = percentage_interval(clean_phrase, direction=direction)
        return {
            "value_low": low,
            "value_high": high,
            "reported_text": m.group(0).split("Like-for-Like")[0].strip()[:220],
            "reported_phrase": f"{clean_phrase} {direction}".strip() if clean_phrase.lower() != "flat" else "Flat",
        }

    bits = parse_kpi(r"\bBit\s+Growth\d*\s*\(\s*QoQ\s*\)")
    asp = parse_kpi(r"\bASP\d*\s*\(\s*QoQ\s*\)")
    result: dict[str, dict[str, Any]] = {}
    if bits:
        result["bit_shipments"] = bits
    if asp:
        result["asp"] = asp
    return result or None


def extract_sandisk_sec_nand_yoy(text: str) -> dict[str, dict[str, Any]] | None:
    """Parse Sandisk Form 10-Q/10-K MD&A consolidated YoY exabytes and ASP per GB."""
    import html as html_lib

    body = re.sub(r"<ix:header>.*?</ix:header>", " ", text, flags=re.S | re.I)
    flat = re.sub(
        r"\s+",
        " ",
        html_lib.unescape(re.sub(r"<[^>]+>", " ", body)).replace("\u00a0", " "),
    ).replace("–", "-").replace("—", "-")
    anchor = re.search(r"Net revenue\s+(?:increased|decreased)\s+\d+(?:,\d+)*(?:\.\d+)?%.{0,1500}", flat, re.I)
    if not anchor:
        return None
    window = anchor.group(0)
    output: dict[str, dict[str, Any]] = {}

    asp_hit = re.search(
        r"primarily due to a\s+(?P<phrase>\d+(?:\.\d+)?\s*%)\s+(?P<dir>increase|decrease)\s+in\s+"
        r"(?:average selling prices\s*\([\"“]?ASP[\"”]?\)\s*per gigabyte|ASP\s*per\s*gigabyte|revenue\s*per\s*gigabyte)",
        window,
        re.I,
    )
    if asp_hit:
        low, high = percentage_interval(asp_hit.group("phrase"), direction=asp_hit.group("dir").lower())
        output["asp_yoy"] = {
            "value_low": low,
            "value_high": high,
            "reported_text": asp_hit.group(0).strip(),
            "reported_phrase": f"{asp_hit.group('phrase')} {asp_hit.group('dir')}",
        }

    bit_hit = re.search(
        r"(?:Total products sold\s+(?P<dir>increased|decreased)\s+(?:by\s+)?(?P<phrase>(?:almost|approximately|about|around)?\s*\d+(?:\.\d+)?\s*%)\s+on an exabyte basis|"
        r"The exabytes sold remained\s+(?P<flat>flat)\b|"
        r"(?P<and_phrase>\d+(?:\.\d+)?\s*%)\s+(?P<and_dir>increase|decrease)\s+in exabytes sold)",
        window,
        re.I,
    )
    if bit_hit:
        if bit_hit.group("flat"):
            low, high = 0.0, 0.0
            phrase = "flat"
        else:
            phrase = (bit_hit.group("phrase") or bit_hit.group("and_phrase")).strip()
            dir_word = (bit_hit.group("dir") or bit_hit.group("and_dir")).lower()
            direction = "decline" if dir_word in {"decreased", "decrease"} else "increase"
            low, high = percentage_interval(phrase, direction=direction)
            phrase = f"{phrase} {dir_word}"
        output["bit_shipments_yoy"] = {
            "value_low": low,
            "value_high": high,
            "reported_text": bit_hit.group(0).strip(),
            "reported_phrase": phrase,
        }
    return output or None


def generic(text: str) -> dict[str, dict[str, Any]] | None:
    flat = re.sub(r"\s+", " ", text.replace("–", "-").replace("—", "-"))
    flat = re.sub(r"(?i)\b(low|mid|high)-\s*to-", r"\1-to-", flat)
    patterns = {
        "bit_shipments": (
            r"(?i)(?:NAND\s+)?(?:bit shipments?|bit output|bit sales)\s+(?:were\s+)?"
            r"(?P<dir>up|down|increased|declined|decreased)\s+(?:in\s+)?(?:the\s+)?"
            r"(?P<phrase>(?:low|mid|high)(?:-to-(?:low|mid|high))?[- ]?"
            r"(?:single[- ]digit|double[- ]digit|teens|\d{2}s)|"
            r"(?:approximately|about|around)?\s*\d+(?:\.\d+)?\s*%)"
        ),
        "asp": (
            r"(?i)(?:NAND\s+)?(?:ASP|average selling price|prices?)\s+(?:were\s+)?"
            r"(?P<dir>up|down|increased|declined|decreased)\s+(?:in\s+)?(?:the\s+)?"
            r"(?P<phrase>(?:low|mid|high)(?:-to-(?:low|mid|high))?[- ]?"
            r"(?:single[- ]digit|double[- ]digit|teens|\d{2}s)|"
            r"(?:approximately|about|around)?\s*\d+(?:\.\d+)?\s*%)"
        ),
    }
    for match in re.finditer(r"(?i)\bNAND\b.{0,700}", flat):
        window = match.group(0)
        output: dict[str, dict[str, Any]] = {}
        hits = {name: re.search(pattern, window) for name, pattern in patterns.items()}
        positions = [hit.start() for hit in hits.values() if hit]
        if positions and re.search(r"(?i)\bDRAM\b", window[: min(positions)]):
            continue
        for name, hit in hits.items():
            if not hit:
                continue
            direction = (
                "decline"
                if hit.group("dir").lower() in {"down", "declined", "decreased"}
                else "increase"
            )
            low, high = percentage_interval(hit.group("phrase"), direction=direction)
            output[name] = {
                "value_low": low,
                "value_high": high,
                "reported_text": hit.group(0),
                "reported_phrase": hit.group("phrase"),
            }
        if output:
            return output
    return None


def row(
    source: dict[str, Any],
    period: dict[str, Any],
    concept: str,
    parsed: dict[str, Any],
) -> dict[str, Any]:
    names = {
        "micron": "Micron Technology, Inc.",
        "kioxia-holdings": "KIOXIA Holdings Corporation",
        "sandisk": "Sandisk Corporation",
        "samsung-electronics": "Samsung Electronics Co., Ltd.",
        "sk-hynix": "SK hynix Inc.",
    }
    return {
        "id": f"nand-kpi:{source['entity_id']}:{period['period_end']}:{concept}:actual",
        "entity_id": source["entity_id"],
        "concept_id": concept,
        "value_type": "actual",
        "value_low": parsed["value_low"],
        "value_high": parsed["value_high"],
        "unit": "ratio",
        "period_end": period["period_end"],
        "period_type": "quarter",
        "fiscal_year": period.get("fiscal_year"),
        "fiscal_period": period.get("fiscal_period"),
        "scope": "product",
        "segment": "NAND",
        "as_of": period["as_of"],
        "source_tier": "primary_company",
        "source_name": names.get(source["entity_id"], source["entity_id"]),
        "source_url": period["source_url"],
        "document_form": period.get("document_type"),
        "source_tag": "reported_qualitative_change",
        "reported_text": parsed["reported_text"],
        "reported_phrase": parsed.get("reported_phrase"),
        "normalization_method": BAND_POLICY_ID,
        "assumptions": [
            "Numeric bounds are a deterministic normalization of the preserved company phrase; "
            "the company did not report an exact point value."
        ],
        "quality_flags": ["normalized_qualitative_band"],
    }


def parse_document(
    source: dict[str, Any],
    document: dict[str, Any],
    content: bytes,
    content_type: str,
) -> list[dict[str, Any]]:
    is_pdf = content_type == "application/pdf" or content.startswith(b"%PDF")
    if source["adapter"] == "micron_prepared_remarks" and not is_pdf:
        raise ValueError(
            f"Micron prepared remarks must be a PDF, got {content_type}; "
            "check for an IR URL redirect"
        )
    text = pdf_text(content) if is_pdf else content.decode("utf-8", errors="replace")
    period = infer(text, document)
    if not period:
        return []
    period["source_url"] = document["source_url"]
    if source["adapter"] == "micron_prepared_remarks":
        parsed = extract_micron_nand_kpis(text)
    elif source["adapter"] == "kioxia_presentation":
        parsed = extract_kioxia_nand_kpis(text)
    elif source["adapter"] == "sandisk_sec_filing":
        parsed = extract_sandisk_sec_nand_yoy(text)
    else:
        parsed = generic(text)
    if not parsed:
        return []
    output = []
    if parsed.get("asp"):
        output.append(row(source, period, "nand_asp_change_qoq", parsed["asp"]))
    if parsed.get("bit_shipments"):
        output.append(
            row(
                source,
                period,
                "nand_bit_shipments_change_qoq",
                parsed["bit_shipments"],
            )
        )
    if parsed.get("asp_yoy"):
        output.append(row(source, period, "nand_asp_change_yoy", parsed["asp_yoy"]))
    if parsed.get("bit_shipments_yoy"):
        output.append(
            row(
                source,
                period,
                "nand_bit_shipments_change_yoy",
                parsed["bit_shipments_yoy"],
            )
        )
    return output


def previous_source_map(previous_state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    sources = previous_state.get("sources", []) if isinstance(previous_state, dict) else []
    return {
        str(item.get("entity_id")): dict(item)
        for item in sources
        if isinstance(item, dict) and item.get("entity_id")
    }


def add_issue(
    state: dict[str, Any],
    *,
    entity_id: str,
    url: str | None,
    error: Exception | None = None,
    code: str | None = None,
    fatal: bool = False,
) -> None:
    issue = {
        "entity_id": entity_id,
        "url": url,
        "fatal": fatal,
    }
    if error is not None:
        issue.update(
            {
                "code": code or "fetch_or_parse_error",
                "error": type(error).__name__,
                "message": str(error)[:300],
            }
        )
    else:
        issue["code"] = code or "unknown"
    state["issues"].append(issue)


def collect_source(
    source: dict[str, Any],
    previous_source: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    state: dict[str, Any],
) -> dict[str, Any]:
    entity_id = source["entity_id"]
    checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    previous_documents = previous_document_map(previous_source)
    previous_pages = previous_document_map({"documents": previous_source.get("pages", [])})
    documents = {
        item["source_url"]: {**item, "registered": True}
        for item in source.get("documents", [])
    }
    page_candidates: list[dict[str, Any]] = []
    information: dict[str, Any] = {
        "entity_id": entity_id,
        "checked_urls": [],
        "discovered_urls": [],
        "parsed_documents": [],
        "new_observations": 0,
        "documents": [],
        "pages": [],
        "skipped_documents": [],
        "skipped_pages": [],
    }

    for discovery_url in source.get("discovery_urls", []):
        try:
            body, content_type = fetch(discovery_url)
            information["checked_urls"].append(discovery_url)
            if content_type != "text/html":
                continue
            for item in links(discovery_url, body, source["official_domains"]):
                information["discovered_urls"].append(item["url"])
                candidate = {
                    "source_url": item["url"],
                    "discovery_rank": item["discovery_rank"],
                    "link_text": item["text"],
                }
                if item["url"].lower().endswith(".pdf") or "static-files" in item["url"]:
                    documents.setdefault(item["url"], candidate)
                else:
                    page_candidates.append(candidate)
        except Exception as exc:
            add_issue(
                state,
                entity_id=entity_id,
                url=discovery_url,
                error=exc,
                code="discovery_fetch_failed",
            )

    for eir_url in source.get("discovery_eir_urls", []):
        try:
            body, _ = fetch(eir_url)
            information["checked_urls"].append(eir_url)
            raw_js = body.decode("utf-8", errors="replace")
            payload = json.loads(raw_js[raw_js.find("{"):raw_js.rfind("}") + 1])
            for rank, item in enumerate(payload.get("item", [])):
                link = str(item.get("link") or "")
                title = str(item.get("title") or "")
                if (
                    link.lower().endswith(".pdf")
                    and "ir_material" in link
                    and "financial results" in title.lower()
                    and "with script" not in title.lower()
                    and allowed(link, source["official_domains"])
                ):
                    information["discovered_urls"].append(link)
                    documents.setdefault(
                        link,
                        {
                            "source_url": link,
                            "discovery_rank": rank,
                            "link_text": title,
                        },
                    )
        except Exception as exc:
            add_issue(
                state,
                entity_id=entity_id,
                url=eir_url,
                error=exc,
                code="discovery_eir_fetch_failed",
            )

    selected_pages, skipped_pages = select_candidates(
        page_candidates,
        previous_pages,
        limit=PAGE_LIMIT,
    )
    information["skipped_pages"] = skipped_pages
    for page in selected_pages:
        url = page["source_url"]
        previous = previous_pages.get(url)
        try:
            body, content_type = fetch(url)
            information["checked_urls"].append(url)
            digest = content_sha256(body)
            if content_type == "text/html":
                for item in links(url, body, source["official_domains"]):
                    information["discovered_urls"].append(item["url"])
                    if item["url"].lower().endswith(".pdf") or "static-files" in item["url"]:
                        documents.setdefault(
                            item["url"],
                            {
                                "source_url": item["url"],
                                "discovery_rank": item["discovery_rank"],
                                "link_text": item["text"],
                            },
                        )
            information["pages"].append(
                build_document_state(
                    candidate=page,
                    previous=previous,
                    checked_at=checked_at,
                    content_hash=digest,
                    parse_status="parsed",
                )
            )
        except Exception as exc:
            information["pages"].append(
                build_document_state(
                    candidate=page,
                    previous=previous,
                    checked_at=checked_at,
                    content_hash=None,
                    parse_status="error",
                    error=exc,
                )
            )
            add_issue(
                state,
                entity_id=entity_id,
                url=url,
                error=exc,
                code="intermediate_page_failed",
                fatal=previous is None,
            )

    selected_documents, skipped_documents = select_candidates(
        documents.values(),
        previous_documents,
        limit=DOCUMENT_LIMIT,
    )
    information["candidate_document_count"] = len(documents)
    information["selected_document_count"] = len(selected_documents)
    information["skipped_documents"] = skipped_documents

    for document in selected_documents:
        url = document["source_url"]
        previous = previous_documents.get(url)
        try:
            content, content_type = fetch(url)
            information["checked_urls"].append(url)
            digest = content_sha256(content)
            if should_parse_document(previous, digest):
                additions = parse_document(source, document, content, content_type)
                for addition in additions:
                    rows[addition["id"]] = addition
                parse_status = "parsed" if additions else "no_kpi"
            else:
                additions = []
                parse_status = "unchanged"
            if additions:
                information["parsed_documents"].append(url)
                information["new_observations"] += len(additions)
            information["documents"].append(
                build_document_state(
                    candidate=document,
                    previous=previous,
                    checked_at=checked_at,
                    content_hash=digest,
                    parse_status=parse_status,
                    observation_count=len(additions),
                )
            )
        except Exception as exc:
            information["documents"].append(
                build_document_state(
                    candidate=document,
                    previous=previous,
                    checked_at=checked_at,
                    content_hash=None,
                    parse_status="error",
                    error=exc,
                )
            )
            add_issue(
                state,
                entity_id=entity_id,
                url=url,
                error=exc,
                code="document_fetch_or_parse_failed",
                fatal=previous is None,
            )

    current_document_urls = {
        item["source_url"] for item in information["documents"]
    }
    for url, previous in previous_documents.items():
        if url not in current_document_urls:
            information["documents"].append(previous)

    current_page_urls = {item["source_url"] for item in information["pages"]}
    for url, previous in previous_pages.items():
        if url not in current_page_urls:
            information["pages"].append(previous)

    information["documents"].sort(key=lambda item: item["source_url"])
    information["pages"].sort(key=lambda item: item["source_url"])
    information["discovered_urls"] = list(dict.fromkeys(information["discovered_urls"]))
    information["checked_urls"] = list(dict.fromkeys(information["checked_urls"]))
    return information


def validate_rows(rows: list[dict[str, Any]]) -> None:
    for item in rows:
        if not str(item.get("source_url", "")).startswith("https://"):
            raise ValueError(f"Non-HTTPS source: {item.get('id')}")
        if (
            item.get("value_type") == "actual"
            and item.get("concept_id")
            in {
                "nand_asp_change_qoq",
                "nand_bit_shipments_change_qoq",
                "nand_asp_change_yoy",
                "nand_bit_shipments_change_yoy",
            }
            and (
                not item.get("reported_text")
                or item.get("normalization_method") != BAND_POLICY_ID
            )
        ):
            raise ValueError(f"Untraceable NAND actual: {item.get('id')}")


def collection_snapshot(
    observations: Iterable[dict[str, Any]], sources: list[dict[str, Any]], *, today: date,
) -> tuple[list[dict], list[dict]]:
    inputs = [
        {"entity_id": str(source["entity_id"]),
         "required": bool(source.get("require_current_observation", False)),
         "max_observation_age_days": source.get("max_observation_age_days"),
         "max_age_days": int(limit) if isinstance(limit := source.get("max_observation_age_days"), int) else None}
        for source in sources
    ]
    rows = [{"record": row, "observed_day": day.isoformat() if (day := _parse_seen_date(row.get("period_end"))) else None}
            for row in observations]
    with tempfile.TemporaryDirectory(prefix="nand-freshness-") as temp:
        work = Path(temp)
        source, output = work / "input.json", work / "result.json"
        source.write_text(json.dumps({"today": today.isoformat(), "observations": rows,
                                      "sources": inputs}, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_nand_collection_freshness", "--vars", json.dumps({
                 "nand_collection_input": str(source), "nand_collection_export": str(output)})],
            cwd=ROOT / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "nand.duckdb")},
        )
        exported = json.loads(output.read_text(encoding="utf-8"))
    return ([item["record"] for item in exported if item["kind"] == "observation"],
            [item["record"] for item in exported if item["kind"] == "freshness"])


def main_update_nand_kpis(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args(argv)

    registry = load(SOURCE)
    ledger = load(LEDGER, {"observations": []})
    previous_state = load(STATE, {})
    rows = {item["id"]: item for item in ledger.get("observations", [])}
    generated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    state: dict[str, Any] = {
        "schema_version": "nand-kpi-collection-state.v2",
        "generated_at": generated_at,
        "offline": args.offline,
        "limits": {"pages_per_source": PAGE_LIMIT, "documents_per_source": DOCUMENT_LIMIT},
        "sources": [],
        "freshness": [],
        "issues": [],
    }

    if not args.offline:
        previous_sources = previous_source_map(previous_state)
        for source in registry["sources"]:
            state["sources"].append(
                collect_source(
                    source,
                    previous_sources.get(source["entity_id"], {}),
                    rows,
                    state,
                )
            )

    ordered, state["freshness"] = collection_snapshot(rows.values(), registry["sources"], today=date.today())
    validate_rows(ordered)

    for audit in state["freshness"]:
        if audit["status"] in {"missing", "stale"}:
            add_issue(
                state,
                entity_id=audit["entity_id"],
                url=None,
                code=f"freshness_{audit['status']}",
                fatal=True,
            )

    ledger["observations"] = ordered
    LEDGER.write_text(
        json.dumps(ledger, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    STATE.write_text(
        json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )

    fatal_issues = [item for item in state["issues"] if item.get("fatal")]
    print(
        "nand_kpi_update="
        f"observations={len(ordered)} issues={len(state['issues'])} "
        f"fatal_issues={len(fatal_issues)} offline={args.offline}"
    )
    if fatal_issues:
        print(
            "nand_kpi_fatal_issues="
            + json.dumps(fatal_issues, ensure_ascii=False, sort_keys=True)
        )
        raise RuntimeError(
            f"NAND collection failed closed with {len(fatal_issues)} fatal issue(s); see {STATE}"
        )
    return 0


# === Consolidated section: update_market_positioning ===
MARKET_POS_DATA_DIR = ROOT / "data" / "market_positioning"
MARKET_POS_OBSERVATIONS_PATH = MARKET_POS_DATA_DIR / "observations.json"
MARKET_POS_STATE_PATH = MARKET_POS_DATA_DIR / "collection_state.json"
MARKET_POS_REGISTRY_PATH = MARKET_POS_DATA_DIR / "source_registry.json"

JQUANTS_BASE = "https://api.jquants.com/v2"
KOFIA_BASE = "https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService"
SIA_ARCHIVE_URLS = (
    "https://www.semiconductors.org/policies/market-data/",
    "https://www.semiconductors.org/policies/tax/market-data/?type=post",
)
DEFAULT_USER_AGENT = "KAFKA2306 semiconductor-earnings-model market positioning collector"


MARKET_POS_SCHEMA_VERSION = "1.0.0"


class DataContractError(ValueError):
    pass


class _HtmlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self.links.extend(v for k, v in attrs if k.lower() == "href" and v)

    def handle_data(self, data: str) -> None:
        value = " ".join(data.split())
        if value:
            self.text.append(value)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def canonical_json_hash(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def as_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip().replace(",", ""))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def normalize_market_positioning_date(value: Any) -> str:
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    raise DataContractError(f"unsupported date: {text!r}")


def _first(record: Mapping[str, Any], names: Sequence[str]) -> float | None:
    for name in names:
        value = as_number(record.get(name))
        if value is not None:
            return value
    return None


def _obs(
    source: str,
    entity: str,
    metric: str,
    day: str,
    value: float | int,
    unit: str,
    url: str,
    fetched_at: str,
    raw: Any,
    frequency: str,
    quality: str = "reported",
) -> dict[str, Any]:
    return {
        "schema_version": MARKET_POS_SCHEMA_VERSION,
        "source_id": source,
        "entity": entity,
        "metric": metric,
        "observed_date": normalize_market_positioning_date(day),
        "value": value,
        "unit": unit,
        "frequency": frequency,
        "quality": quality,
        "source_url": url,
        "fetched_at": fetched_at,
        "raw_sha256": canonical_json_hash(raw),
    }


def _jpx_entity(code: Any) -> str:
    value = str(code or "285A")
    return f"JPX:{value[:-1] if len(value) == 5 and value.endswith('0') else value}"


def parse_jquants_margin_interest(
    records: Sequence[Mapping[str, Any]], *, source_url: str, fetched_at: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for record in records:
        long_value = _first(record, ("LongVol", "LongMarginTradeVolume"))
        short_value = _first(record, ("ShrtVol", "ShortMarginTradeVolume"))
        if long_value is None or short_value is None:
            raise DataContractError("J-Quants margin record lacks LongVol or ShrtVol")
        entity, day = _jpx_entity(record.get("Code")), normalize_market_positioning_date(record.get("Date"))
        out.extend(
            [
                _obs("jquants_v2_margin_interest", entity, "margin_long_balance_shares", day, int(long_value), "shares", source_url, fetched_at, record, "weekly"),
                _obs("jquants_v2_margin_interest", entity, "margin_short_balance_shares", day, int(short_value), "shares", source_url, fetched_at, record, "weekly"),
            ]
        )
    return out


def parse_jquants_daily_bars(
    records: Sequence[Mapping[str, Any]], *, source_url: str, fetched_at: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for record in records:
        entity, day = _jpx_entity(record.get("Code")), normalize_market_positioning_date(record.get("Date"))
        for metric, aliases, unit in (
            ("close_price", ("AdjC", "C", "Close", "AdjustmentClose"), "JPY_per_share"),
            ("trading_volume_shares", ("AdjVo", "Vo", "Volume", "AdjustmentVolume"), "shares"),
        ):
            value = _first(record, aliases)
            if value is not None:
                out.append(_obs("jquants_v2_daily_bars", entity, metric, day, int(value) if unit == "shares" else value, unit, source_url, fetched_at, record, "daily"))
    return out


def _kofia_rows(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    response = payload.get("response")
    if not isinstance(response, Mapping):
        raise DataContractError("KOFIA response envelope is missing")
    header = response.get("header")
    if isinstance(header, Mapping) and str(header.get("resultCode") or "") not in {"", "0", "00"}:
        raise DataContractError(f"KOFIA error: {header.get('resultMsg')}")
    body = response.get("body") if isinstance(response, Mapping) else None
    items = body.get("items") if isinstance(body, Mapping) else None
    rows = items.get("item") if isinstance(items, Mapping) else None
    if isinstance(rows, Mapping):
        return [rows]
    return [row for row in rows or [] if isinstance(row, Mapping)]


def _parse_kofia(
    payload: Mapping[str, Any], fields: Mapping[str, tuple[str, str]], source: str, url: str, fetched_at: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in _kofia_rows(payload):
        day = normalize_market_positioning_date(row.get("basDt"))
        for field, (metric, unit) in fields.items():
            value = as_number(row.get(field))
            if value is not None:
                out.append(_obs(source, "KR:equity_market", metric, day, int(value) if unit == "KRW" else value, unit, url, fetched_at, row, "daily"))
    return out


def parse_kofia_credit_balance(payload: Mapping[str, Any], *, source_url: str, fetched_at: str) -> list[dict[str, Any]]:
    return _parse_kofia(payload, {
        "crdTrFingWhl": ("credit_financing_total_won", "KRW"),
        "crdTrFingScrs": ("credit_financing_kospi_won", "KRW"),
        "crdTrFingKosdaq": ("credit_financing_kosdaq_won", "KRW"),
        "crdTrLndrWhl": ("credit_lending_total_won", "KRW"),
    }, "data_go_kr_kofia_credit", source_url, fetched_at)


def parse_kofia_market_funds(payload: Mapping[str, Any], *, source_url: str, fetched_at: str) -> list[dict[str, Any]]:
    return _parse_kofia(payload, {
        "invrDpsgAmt": ("investor_deposits_won", "KRW"),
        "brkTrdUcolMny": ("unsettled_margin_amount_won", "KRW"),
        "brkTrdUcolMnyVsOppsTrdAmt": ("forced_liquidation_amount_won", "KRW"),
        "ucolMnyVsOppsTrdRlImpt": ("forced_liquidation_ratio_pct", "percent"),
    }, "data_go_kr_kofia_market_funds", source_url, fetched_at)


_MONTHS = {month.lower(): index for index, month in enumerate(
    "January February March April May June July August September October November December".split(), 1
)}
_SIA = re.compile(
    r"(?:global|worldwide)\s+(?:semiconductor(?:\s+industry)?\s+)?sales[^.]{0,100}?"
    r"(?:were|was|totaled|reached)\s+\$?(?P<value>[\d,.]+)\s+billion[^.]{0,100}?"
    r"(?:during|in|for)\s+(?:the\s+month\s+of\s+)?(?P<month>January|February|March|April|May|June|July|August|September|October|November|December)\s+(?P<year>20\d{2})",
    re.IGNORECASE,
)


def html_text_and_links(html: str) -> tuple[str, list[str]]:
    parser = _HtmlParser()
    parser.feed(html)
    return " ".join(parser.text), parser.links


def parse_sia_monthly_sales(text: str, *, source_url: str, fetched_at: str) -> list[dict[str, Any]]:
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join(text.replace("\xa0", " ").split())):
        match = _SIA.search(sentence)
        if not match:
            continue
        value = as_number(match.group("value"))
        if value is None or not 1 <= value <= 1000:
            continue
        day = date(int(match.group("year")), _MONTHS[match.group("month").lower()], 1).isoformat()
        return [_obs("sia_wsts_monthly_sales", "WORLD:semiconductors", "monthly_sales_usd_bn_3mma", day, value, "USD_billion", source_url, fetched_at, {"sentence": sentence}, "monthly")]
    raise DataContractError("SIA release lacks an unambiguous monthly sales fact")


def calculate_market_positioning(
    observations: Sequence[Mapping[str, Any]], *, fetched_at: str, first_new_ordinal: int,
) -> tuple[list[Mapping[str, Any]], list[dict[str, Any]], int]:
    candidates = [
        {"entity": item.get("entity"), "metric": item.get("metric"),
         "day": str(item.get("observed_date") or "").strip(),
         "observed_date": item.get("observed_date"), "source_id": item.get("source_id"),
         "value": as_number(item.get("value")), "ordinal": ordinal}
        for ordinal, item in enumerate(observations)
    ]
    # Licensed source rows cross stdin only; do not write or spill them to disk.
    script = """
import json
import pathlib
import sys
import duckdb
from dbt.cli.main import dbtRunner

work = pathlib.Path(sys.argv[1])
compiled = dbtRunner().invoke(["--quiet", "compile", "--profiles-dir", ".",
    "--target-path", str(work), "--log-path", str(work),
    "--vars", json.dumps({"market_positioning_in_memory": True,
        "market_first_new_ordinal": int(sys.argv[2])}),
    "--select", "int_market_positioning_indicators", "int_market_positioning_publication"])
if not compiled.success:
    raise RuntimeError("dbt could not compile market positioning indicators")
query, = work.glob("compiled/*/models/intermediate/int_market_positioning_indicators.sql")
with duckdb.connect(":memory:", config={"temp_directory": ""}) as db:
    db.execute("create temporary table market_positioning_input as select ?::json as doc", [sys.stdin.read()])
    publication, = work.glob("compiled/*/models/intermediate/int_market_positioning_publication.sql")
    selection = publication.read_text(encoding="utf-8").strip().removesuffix(";")
    db.execute("create temporary table market_source_selection as " + selection)
    selected = db.execute(
        "select ordinal, new_sia_count from market_source_selection order by source_order"
    ).fetchall()
    results = db.execute(query.read_text(encoding="utf-8")).fetchone()[0]
    print("\\n__MARKET_INDICATORS_JSON__")
    print(json.dumps({"indices": [row[0] for row in selected], "rows": json.loads(results),
    "new_sia_count": selected[0][1] if selected else 0}))
"""
    with TemporaryDirectory(prefix="market-positioning-") as temp:
        root = Path(temp)
        result = subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "python", "-c", script, str(root), str(first_new_ordinal)],
            cwd=ROOT / "dbt", text=True, capture_output=True,
            input=json.dumps(candidates, ensure_ascii=False),
            env={**os.environ, "SEMICON_DBT_DATABASE": str(root / "compile.duckdb")},
        )
        if result.returncode:
            raise RuntimeError(f"Market positioning calculation failed:\n{result.stdout}{result.stderr}")
        computed = json.loads(result.stdout.rsplit("\n__MARKET_INDICATORS_JSON__\n", 1)[-1])

    output_rows = []
    for row in computed["rows"]:
        evidence = row["evidence"]
        for field in ("volume_hash", "close_hash", "base_hash"):
            if field in evidence:
                evidence[field] = canonical_json_hash(evidence[field])
        output_rows.append(_obs(
            "derived_market_positioning", row["entity"], row["metric"], row["day"],
            round(row["value"], 8), row["unit"], row["source_url"], fetched_at, evidence,
            row["frequency"], "derived",
        ))
    return [observations[i] for i in computed["indices"]], output_rows, computed["new_sia_count"]


def merge_public_observations(observations: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if any(str(item["source_id"]).startswith("jquants_v2_") for item in observations):
        raise DataContractError("J-Quants source rows cannot enter market positioning publication")
    projection: dict[str, Any] = {"observations": []}
    if observations:
        with TemporaryDirectory(prefix="market-publication-") as temp:
            work = Path(temp)
            source, output = work / "observations.json", work / "publication.json"
            source.write_text(json.dumps(list(observations), ensure_ascii=False), encoding="utf-8")
            result = subprocess.run(
                ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
                 "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
                 "--select", "int_market_positioning_publication", "--vars", json.dumps({
                     "market_publication_input": str(source), "market_publication_export": str(output),
                 })],
                cwd=ROOT / "dbt", text=True, capture_output=True,
                env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "publication.duckdb")},
            )
            if result.returncode:
                raise RuntimeError(f"Market positioning publication failed:\n{result.stdout}{result.stderr}")
            projection, = json.loads(output.read_text(encoding="utf-8"))
    return projection["observations"]






def market_positioning_request_bytes(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    retries: int = 3,
    timeout: int = 30,
) -> tuple[bytes, str]:
    query = urllib.parse.urlencode(params or {})
    target = f"{url}?{query}" if query else url
    request_headers = {"User-Agent": DEFAULT_USER_AGENT, **(headers or {})}
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(target, headers=request_headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read(), response.geturl()
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(2**attempt)
    raise RuntimeError(f"request failed after {retries} attempts: {target}: {last_error}")


def market_positioning_request_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], str]:
    raw, final_url = market_positioning_request_bytes(url, params=params, headers=headers)
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise DataContractError(f"expected JSON object from {final_url}")
    return payload, final_url


def jquants_paginated(
    path: str, *, api_key: str, params: dict[str, Any]
) -> tuple[list[dict[str, Any]], str]:
    records: list[dict[str, Any]] = []
    query = dict(params)
    final_url = f"{JQUANTS_BASE}{path}"
    while True:
        payload, final_url = market_positioning_request_json(
            f"{JQUANTS_BASE}{path}",
            params=query,
            headers={"x-api-key": api_key},
        )
        batch = payload.get("data")
        if isinstance(batch, list):
            records.extend(item for item in batch if isinstance(item, dict))
        pagination_key = payload.get("pagination_key")
        if not pagination_key:
            break
        query["pagination_key"] = pagination_key
    return records, final_url


def collect_jquants(*, fetched_at: str, lookback_days: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    api_key = os.environ.get("JQUANTS_API_KEY", "").strip()
    if not api_key:
        return [], {"status": "disabled_missing_secret", "secret": "JQUANTS_API_KEY"}
    end = date.today()
    start = end - timedelta(days=lookback_days)
    params = {"code": "285A", "from": start.isoformat(), "to": end.isoformat()}
    margin_records, margin_url = jquants_paginated(
        "/markets/margin-interest", api_key=api_key, params=params
    )
    bars_records, bars_url = jquants_paginated(
        "/equities/bars/daily", api_key=api_key, params=params
    )
    observations = parse_jquants_margin_interest(
        margin_records,
        source_url="https://api.jquants.com/v2/markets/margin-interest",
        fetched_at=fetched_at,
    )
    observations.extend(
        parse_jquants_daily_bars(
            bars_records,
            source_url="https://api.jquants.com/v2/equities/bars/daily",
            fetched_at=fetched_at,
        )
    )
    return observations, {
        "status": "ok",
        "records": len(margin_records) + len(bars_records),
        "observations": len(observations),
        "response_urls": [margin_url, bars_url],
    }


def collect_kofia(*, fetched_at: str, rows: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw_key = os.environ.get("DATA_GO_KR_SERVICE_KEY", "").strip()
    if not raw_key:
        return [], {
            "status": "disabled_missing_secret",
            "secret": "DATA_GO_KR_SERVICE_KEY",
        }
    service_key = urllib.parse.unquote(raw_key)
    common = {
        "serviceKey": service_key,
        "resultType": "json",
        "pageNo": 1,
        "numOfRows": rows,
    }
    credit_payload, credit_url = market_positioning_request_json(
        f"{KOFIA_BASE}/getGrantingOfCreditBalanceInfo", params=common
    )
    funds_payload, funds_url = market_positioning_request_json(
        f"{KOFIA_BASE}/getSecuritiesMarketTotalCapitalInfo", params=common
    )
    observations = parse_kofia_credit_balance(
        credit_payload,
        source_url=f"{KOFIA_BASE}/getGrantingOfCreditBalanceInfo",
        fetched_at=fetched_at,
    )
    observations.extend(
        parse_kofia_market_funds(
            funds_payload,
            source_url=f"{KOFIA_BASE}/getSecuritiesMarketTotalCapitalInfo",
            fetched_at=fetched_at,
        )
    )
    return observations, {
        "status": "ok",
        "observations": len(observations),
        "response_urls": [credit_url, funds_url],
    }


def _absolute_link(link: str, base: str) -> str:
    return urllib.parse.urljoin(base, link)


def collect_sia(*, fetched_at: str, max_releases: int = 24) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    archive_errors: list[str] = []
    links: list[str] = []
    for archive_url in SIA_ARCHIVE_URLS:
        try:
            raw, final_url = market_positioning_request_bytes(archive_url)
            _, discovered = html_text_and_links(raw.decode("utf-8", errors="replace"))
            links.extend(
                _absolute_link(link, final_url)
                for link in discovered
                if "global-semiconductor-sales" in link.lower()
            )
        except Exception as exc:
            archive_errors.append(f"{archive_url}: {exc}")
    unique_links = list(dict.fromkeys(links))[:max_releases]
    observations: list[dict[str, Any]] = []
    release_errors: list[str] = []
    for link in unique_links:
        try:
            raw, final_url = market_positioning_request_bytes(link)
            text, _ = html_text_and_links(raw.decode("utf-8", errors="replace"))
            observations.extend(
                parse_sia_monthly_sales(text, source_url=final_url, fetched_at=fetched_at)
            )
        except Exception as exc:
            release_errors.append(f"{link}: {exc}")
    status = "ok" if observations else "error"
    return observations, {
        "status": status,
        "release_links": len(unique_links),
        "observations": len(observations),
        "archive_errors": archive_errors,
        "release_errors": release_errors[:10],
    }


def collect_treasury(*, fetched_at: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    canonical_url = "https://raw.githubusercontent.com/KAFKA2306/investor2/main/data/treasury_rates/latest.json"
    raw, final_url = market_positioning_request_bytes(canonical_url)
    payload = json.loads(raw.decode("utf-8"))
    if payload.get("schema_version") != "investor2.us-treasury-yield-curves.v1":
        raise DataContractError("unexpected investor2 Treasury schema")
    metrics = {
        "nominal": "treasury_10y_nominal_yield_pct",
        "real": "treasury_10y_real_yield_pct",
    }
    official_urls = {curve: payload["source_urls"][curve] for curve in metrics}
    archive = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rate-archives/"
    for curve, filename in (("nominal", "par-yield-curve-rates-"), ("real", "par-real-yield-curve-rates-")):
        if not re.fullmatch(re.escape(archive + filename) + r"[0-9]{4}\.csv", official_urls[curve]):
            raise DataContractError(f"Treasury {curve} source URL does not match its official archive")
    snapshot_hash = hashlib.sha256(raw).hexdigest()
    observations = []
    seen: dict[str, set[str]] = {curve: set() for curve in metrics}
    for record in payload["records"]:
        curve = record["curve"]
        if curve not in metrics or record["10_yr"] is None:
            continue
        day = normalize_market_positioning_date(record["date"])
        value = as_number(record["10_yr"])
        if value is None or day in seen[curve]:
            raise DataContractError(f"invalid or duplicate Treasury 10-year yield ({curve}): {day}")
        seen[curve].add(day)
        evidence = {"date": day, "ten_year_percent": f"{value:.2f}"}
        if curve == "real":
            evidence["curve"] = curve
        row = _obs(
            "investor2_us_treasury_10y", "US:treasury", metrics[curve], day,
            value, "percent", official_urls[curve], fetched_at, evidence, "daily",
        )
        row.update(
            reference_time="15:30", reference_timezone="America/New_York",
            reference_time_precision="approximate", canonical_source_url=final_url,
            canonical_snapshot_sha256=snapshot_hash,
        )
        observations.append(row)
    for curve, days in seen.items():
        if not days or max(days) != payload[f"latest_{curve}_date"]:
            raise DataContractError(f"Treasury snapshot lacks its latest {curve} observation")
    return observations, {"status": "ok", "observations": len(observations),
                          "canonical_source_url": final_url}


H10_USDJPY_SOURCE = "frb_h10_usdjpy"
H10_USDJPY_SERIES = "US:FRB:H10"
H10_USDJPY_METRIC = "usd_jpy_ny_noon"
H10_USDJPY_PUBLICATION = "https://www.federalreserve.gov/releases/h10/Hist/dat00_ja.htm"
_H10_TABLE = re.compile(r'<table\b[^>]*title="Historical Rates for the Japanese Yen\s*"[^>]*>(.*?)</table>', re.S)
_H10_ROW = re.compile(r'<tr>\s*<th[^>]*>\s*(\d{1,2}-[A-Z]{3}-\d{2})\s*</th>\s*<td[^>]*>\s*([^<]+?)\s*</td>\s*</tr>')
_H10_RELEASE = re.compile(r'Release Date: [A-Za-z]+, ([A-Za-z]+ \d{1,2}, \d{4})')


def collect_h10_usdjpy(*, fetched_at: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw, url = market_positioning_request_bytes(H10_USDJPY_PUBLICATION)
    html = raw.decode("utf-8")
    table, release = _H10_TABLE.search(html), _H10_RELEASE.search(html)
    if table is None or release is None:
        raise DataContractError("H.10 Japanese-yen table or release date missing")
    release_day = datetime.strptime(release[1], "%B %d, %Y").date().isoformat()
    digest = hashlib.sha256(raw).hexdigest()
    observations, seen = [], set()
    for raw_day, raw_rate in _H10_ROW.findall(table[1]):
        day = datetime.strptime(raw_day, "%d-%b-%y").date().isoformat()
        if day < "2026-01-02":
            continue
        if day in seen or day > release_day:
            raise DataContractError(f"invalid or duplicate H.10 observation: {day}")
        seen.add(day)
        if raw_rate == "ND":
            continue
        value = as_number(raw_rate)
        if value is None or value <= 0:
            raise DataContractError(f"invalid H.10 yen-per-dollar rate: {day}")
        row = _obs(
            H10_USDJPY_SOURCE, H10_USDJPY_SERIES, H10_USDJPY_METRIC, day,
            value, "JPY_per_USD", url, fetched_at, {"date": day, "rate": raw_rate}, "daily",
        )
        row.update(reference_time="12:00", reference_timezone="America/New_York",
                   reference_time_precision="release_definition",
                   source_snapshot_sha256=digest, snapshot_release_date=release_day)
        observations.append(row)
    if not observations:
        raise DataContractError("H.10 snapshot has no daily USD/JPY observations")
    return observations, {"status": "ok", "observations": len(observations),
                          "missing_dates": len(seen) - len(observations),
                          "latest_observation_date": max(row["observed_date"] for row in observations),
                          "snapshot_release_date": release_day, "source_snapshot_sha256": digest}


def source_run(name: str, callback: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        observations, state = callback()
        return observations, {"source": name, **state}
    except Exception as exc:
        return [], {"source": name, "status": "error", "error": str(exc)}



OBSERVATION_KEY = ("entity", "metric", "observed_date", "source_id")


def keep_observation_receipts(
    existing: Sequence[Mapping[str, Any]], merged: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], int]:
    # The dbt projection owns row selection. A re-fetch alone is not a new receipt.
    def key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return tuple(row[field] for field in OBSERVATION_KEY)

    previous = {key(row): row for row in existing}
    retained = []
    new_or_revised = 0
    for row in merged:
        old = previous.get(key(row))
        if old is not None and row == {**old, "fetched_at": row["fetched_at"]}:
            retained.append(old)
        else:
            retained.append(row)
            new_or_revised += 1
    return retained, new_or_revised


def same_collection_state(previous: Any, current: Mapping[str, Any]) -> bool:
    if not isinstance(previous, dict) or not isinstance(previous.get("sources"), list):
        return False

    def persisted_state(payload: Mapping[str, Any]) -> dict[str, Any]:
        state = {key: value for key, value in payload.items()
                 if key not in {"generated_at", "new_observations"}}
        # For H.10 the full response hash is provenance, not an event. The
        # latest receipt is always printed; the tracked copy updates on changes.
        state["sources"] = [
            {key: value for key, value in source.items()
             if not (source.get("source") == H10_USDJPY_SOURCE
                     and key == "source_snapshot_sha256")}
            if isinstance(source, dict) else source
            for source in payload["sources"]
        ]
        return state

    return persisted_state(previous) == persisted_state(current)

def main_update_market_positioning(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lookback-days", type=int, default=400)
    parser.add_argument("--kofia-rows", type=int, default=250)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail when a configured authenticated source or the public SIA source errors",
    )
    args = parser.parse_args(argv)

    fetched_at = utc_now_iso()
    existing_payload = load_json(
        MARKET_POS_OBSERVATIONS_PATH, {"schema_version": MARKET_POS_SCHEMA_VERSION, "observations": []}
    )
    existing = existing_payload.get("observations", [])
    if not isinstance(existing, list):
        raise DataContractError("observations.json observations must be a list")

    all_new: list[dict[str, Any]] = []
    states: list[dict[str, Any]] = []
    collectors = (
        (
            "jquants_v2",
            lambda: collect_jquants(
                fetched_at=fetched_at, lookback_days=args.lookback_days
            ),
        ),
        (
            "data_go_kr_kofia",
            lambda: collect_kofia(fetched_at=fetched_at, rows=args.kofia_rows),
        ),
        ("sia_wsts", lambda: collect_sia(fetched_at=fetched_at)),
        ("investor2_us_treasury_10y", lambda: collect_treasury(fetched_at=fetched_at)),
        (H10_USDJPY_SOURCE, lambda: collect_h10_usdjpy(fetched_at=fetched_at)),
    )
    saved_h10 = {
        item["observed_date"]: item["raw_sha256"]
        for item in existing if item.get("source_id") == H10_USDJPY_SOURCE
    }
    for name, callback in collectors:
        observations, state = source_run(name, callback)
        if name == H10_USDJPY_SOURCE:
            observations = [row for row in observations
                            if saved_h10.get(row["observed_date"]) != row["raw_sha256"]]
        all_new.extend(observations)
        states.append(state)

    existing_source = [
        item for item in existing if item.get("source_id") != "derived_market_positioning"
    ]
    existing_derived = [
        item for item in existing if item.get("source_id") == "derived_market_positioning"
    ]
    source_for_calculation, new_derived, new_sia_count = calculate_market_positioning(
        [*existing_source, *all_new], fetched_at=fetched_at,
        first_new_ordinal=len(existing_source),
    )
    sia_state = next(state for state in states if state["source"] == "sia_wsts")
    if "observations" in sia_state:
        sia_state["observations"] = new_sia_count

    persistable_source = [
        item
        for item in source_for_calculation
        if not str(item.get("source_id", "")).startswith("jquants_v2_")
    ]
    merged, new_count = keep_observation_receipts(
        existing, merge_public_observations([*persistable_source, *existing_derived, *new_derived])
    )

    payload = {
        "schema_version": MARKET_POS_SCHEMA_VERSION,
        "generated_at": fetched_at,
        "source_registry_sha256": canonical_json_hash(load_json(MARKET_POS_REGISTRY_PATH, {})),
        "observations": merged,
    }
    state_payload = {
        "schema_version": MARKET_POS_SCHEMA_VERSION,
        "generated_at": fetched_at,
        "sources": states,
        "new_observations": new_count,
        "total_observations": len(merged),
    }
    observations_changed = (
        merged != existing
        or payload["source_registry_sha256"] != existing_payload.get("source_registry_sha256")
        or payload["schema_version"] != existing_payload.get("schema_version")
    )
    if observations_changed:
        write_json(MARKET_POS_OBSERVATIONS_PATH, payload)
    previous_state = load_json(MARKET_POS_STATE_PATH, {})
    if observations_changed or not same_collection_state(previous_state, state_payload):
        write_json(MARKET_POS_STATE_PATH, state_payload)

    errors = [state for state in states if state.get("status") == "error"]
    configured_source_errors = [
        state
        for state in errors
        if state.get("source") in {"sia_wsts", "investor2_us_treasury_10y"}
        or (
            state.get("source") == "jquants_v2"
            and os.environ.get("JQUANTS_API_KEY", "").strip()
        )
        or (
            state.get("source") == "data_go_kr_kofia"
            and os.environ.get("DATA_GO_KR_SERVICE_KEY", "").strip()
        )
    ]
    print(json.dumps(state_payload, ensure_ascii=False, indent=2))
    if args.strict and configured_source_errors:
        return 1
    return 0


# === Consolidated section: edinetdb_quota_owner ===
DEFAULT_PLAN = ROOT / "config" / "project.json"
DEFAULT_LEDGER = ROOT / "data" / "edinetdb_quota" / "ledger.json"
DEFAULT_PROJECTIONS = ROOT / "data" / "edinetdb_projections"
BASE_URL = "https://edinetdb.jp"
MAX_MASTER_CODES_PER_REQUEST = 50


@dataclass
class ProjectionSpec:
    consumer: str
    projection_id: str
    fields: tuple[str, ...]
    edinet_codes: tuple[str, ...] = ()


@dataclass
class PlannedRequest:
    method: str
    path: str
    params: tuple[tuple[str, str], ...]
    projections: list[ProjectionSpec] = dataclass_field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        canonical = json.dumps(
            {
                "method": self.method,
                "path": self.path,
                "params": self.params,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    @property
    def url(self) -> str:
        query = urlencode(list(self.params), doseq=True)
        return f"{BASE_URL}{self.path}" + (f"?{query}" if query else "")




def load_ledger(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": "edinetdb.quota-ledger.v1", "days": {}}
    data = load_json(path)
    if data.get("schema_version") != "edinetdb.quota-ledger.v1":
        raise ValueError("unsupported quota ledger schema")
    return data


def consumer_slug(repo: str) -> str:
    return repo.replace("/", "__")


def projection_path(root: Path, spec: ProjectionSpec) -> Path:
    return root / consumer_slug(spec.consumer) / f"{spec.projection_id}.json"


def _chunked(values: list[str], size: int) -> list[list[str]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


def owner_build_plan(config: dict[str, Any]) -> list[PlannedRequest]:
    requests_by_key: dict[tuple[str, str, tuple[tuple[str, str], ...]], PlannedRequest] = {}

    master = config.get("company_master", {})
    codes = sorted(set(master.get("codes", [])))
    fields = tuple(master.get("projection_fields", []))
    code_consumers = master.get("code_consumers", {})

    for chunk_index, chunk in enumerate(_chunked(codes, MAX_MASTER_CODES_PER_REQUEST), 1):
        params = tuple(("edinet_code", code) for code in chunk)
        request = PlannedRequest(method="GET", path="/v1/companies", params=params)
        consumers = sorted(
            {
                consumer
                for code in chunk
                for consumer in code_consumers.get(code, [])
            }
        )
        for consumer in consumers:
            consumer_codes = tuple(
                code for code in chunk if consumer in code_consumers.get(code, [])
            )
            if consumer_codes:
                request.projections.append(
                    ProjectionSpec(
                        consumer=consumer,
                        projection_id=f"company-master-{chunk_index:02d}",
                        fields=fields,
                        edinet_codes=consumer_codes,
                    )
                )
        requests_by_key[(request.method, request.path, request.params)] = request

    for item in config.get("requests", []):
        method = item.get("method", "GET").upper()
        if method != "GET":
            raise ValueError(f"quota owner supports read-only GET only: {item.get('id')}")
        params = tuple(sorted((str(key), str(value)) for key, value in item.get("params", {}).items()))
        key = (method, item["path"], params)
        request = requests_by_key.setdefault(
            key,
            PlannedRequest(method=method, path=item["path"], params=params),
        )
        request.projections.append(
            ProjectionSpec(
                consumer=item["consumer"],
                projection_id=item["id"],
                fields=tuple(item.get("projection_fields", [])),
            )
        )

    return list(requests_by_key.values())


def validate_plan(config: dict[str, Any], plan: list[PlannedRequest]) -> None:
    daily_limit = int(config["daily_limit"])
    reserve = int(config["reserve_requests"])
    usable = daily_limit - reserve
    if daily_limit <= 0 or reserve < 0 or usable <= 0:
        raise ValueError("invalid daily_limit/reserve_requests")
    if len(plan) > usable:
        raise ValueError(
            f"planned authenticated requests={len(plan)} exceeds usable budget={usable} "
            f"(daily_limit={daily_limit}, reserve={reserve})"
        )
    for request in plan:
        if request.path == "/v1/companies":
            codes = [value for key, value in request.params if key == "edinet_code"]
            if len(codes) > MAX_MASTER_CODES_PER_REQUEST:
                raise ValueError("company master batch exceeds 50 EDINET codes")
        if not request.projections:
            raise ValueError(f"request has no consumer projection: {request.path}")


def _unwrap_records(payload: Any) -> list[dict[str, Any]]:
    value = payload.get("data", payload) if isinstance(payload, dict) else payload
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    if isinstance(value, dict):
        for key in ("companies", "financials", "items", "results"):
            rows = value.get(key)
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
        return [value]
    return []


def _project_record(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: record[field] for field in fields if field in record}


def project_edinetdb_records(payload: Any, spec: ProjectionSpec) -> list[dict[str, Any]]:
    records = _unwrap_records(payload)
    if spec.edinet_codes:
        wanted = set(spec.edinet_codes)
        records = [row for row in records if row.get("edinet_code") in wanted]
    return [_project_record(row, spec.fields) for row in records]


def edinetdb_request_json(request: PlannedRequest, api_key: str) -> tuple[Any, str]:
    http_request = Request(
        request.url,
        method="GET",
        headers={
            "Accept": "application/json",
            "X-API-Key": api_key,
            "User-Agent": "KAFKA2306-edinetdb-quota-owner/1.0",
        },
    )
    try:
        with urlopen(http_request, timeout=60) as response:
            body = response.read()
    except HTTPError as exc:
        raise RuntimeError(f"EDINETDB HTTP {exc.code} for {request.url}; not retrying") from exc
    except URLError as exc:
        raise RuntimeError(f"EDINETDB network error for {request.url}; not retrying") from exc
    sha256 = hashlib.sha256(body).hexdigest()
    return json.loads(body.decode("utf-8")), sha256


def today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()




def already_materialized(
    ledger: dict[str, Any],
    day: str,
    request: PlannedRequest,
    projections_root: Path,
) -> bool:
    day_state = ledger.get("days", {}).get(day, {})
    record = day_state.get("requests", {}).get(request.fingerprint)
    if not record or record.get("status") != "success":
        return False
    return all(projection_path(projections_root, spec).exists() for spec in request.projections)


def write_projection(
    root: Path,
    request: PlannedRequest,
    spec: ProjectionSpec,
    projected: list[dict[str, Any]],
    response_sha256: str,
    fetched_at: str,
    attribution: str,
) -> None:
    path = projection_path(root, spec)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "edinetdb.consumer-projection.v1",
        "consumer": spec.consumer,
        "projection_id": spec.projection_id,
        "provider": "EDINET DB",
        "attribution": attribution,
        "provider_terms": "https://edinetdb.jp/legal/terms",
        "source_endpoint": request.path,
        "request_fingerprint": request.fingerprint,
        "fetched_at": fetched_at,
        "response_sha256": response_sha256,
        "record_count": len(projected),
        "records": projected,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def record_success(
    ledger: dict[str, Any],
    day: str,
    request: PlannedRequest,
    response_sha256: str,
    fetched_at: str,
) -> None:
    day_state = ledger.setdefault("days", {}).setdefault(day, {"requests": {}})
    day_state.setdefault("requests", {})[request.fingerprint] = {
        "status": "success",
        "method": request.method,
        "path": request.path,
        "params": list(request.params),
        "consumers": sorted({spec.consumer for spec in request.projections}),
        "response_sha256": response_sha256,
        "completed_at": fetched_at,
    }


def print_plan(config: dict[str, Any], plan: list[PlannedRequest], *, day: str) -> None:
    usable = int(config["daily_limit"]) - int(config["reserve_requests"])
    print(f"day={day}")
    print(f"unique_authenticated_requests={len(plan)}")
    print(f"usable_budget={usable}")
    print(f"reserved={config['reserve_requests']}")
    for index, request in enumerate(plan, 1):
        consumers = ",".join(sorted({spec.consumer for spec in request.projections}))
        print(f"{index:02d} {request.method} {request.url} -> {consumers}")


def owner_run(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan)
    ledger_path = Path(args.ledger)
    projections_root = Path(args.projections)
    config = project_section(plan_path, "edinetdb_quota_plan")
    plan = owner_build_plan(config)
    validate_plan(config, plan)
    day = args.day or today_utc()
    print_plan(config, plan, day=day)

    if args.plan_only:
        return 0

    api_key = os.environ.get("EDINETDB_API_KEY")
    if not api_key:
        raise RuntimeError("EDINETDB_API_KEY is required for fetch mode")

    ledger = load_ledger(ledger_path)
    fetched_count = 0
    skipped_count = 0
    for request in plan:
        if already_materialized(ledger, day, request, projections_root) and not args.force:
            skipped_count += 1
            continue
        payload, response_sha256 = edinetdb_request_json(request, api_key)
        fetched_at = now_utc()
        for spec in request.projections:
            projected = project_edinetdb_records(payload, spec)
            write_projection(
                projections_root,
                request,
                spec,
                projected,
                response_sha256,
                fetched_at,
                config["attribution"],
            )
        record_success(ledger, day, request, response_sha256, fetched_at)
        fetched_count += 1

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"fetched_requests={fetched_count}")
    print(f"reused_requests={skipped_count}")
    return 0


def owner_parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m src.io.get edinetdb-quota-owner",
        description="Deduplicate EDINETDB requests and materialize consumer-only projections."
    )
    parser.add_argument("--plan", default=str(DEFAULT_PLAN))
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    parser.add_argument("--projections", default=str(DEFAULT_PROJECTIONS))
    parser.add_argument("--day")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--force", action="store_true")
    return parser.parse_args(argv)


# === Consolidated section: edinetdb_quota_guard ===
DEFAULT_USAGE = ROOT / "data" / "edinetdb_quota" / "usage.json"
DEFAULT_REGISTRY = ROOT / "config" / "project.json"





def load_usage(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "schema_version": "edinetdb.quota-usage.v1",
            "days": {},
            "months": {},
            "reservations": [],
        }
    payload = load_json(path)
    if payload.get("schema_version") != "edinetdb.quota-usage.v1":
        raise ValueError("unsupported EDINETDB quota usage schema")
    payload.setdefault("days", {})
    payload.setdefault("months", {})
    payload.setdefault("reservations", [])
    return payload


def write_usage(path: Path, usage: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(usage, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def validate_consumer_registry(
    config: dict[str, Any],
    registry: dict[str, Any],
    plan: list[Any],
) -> None:
    if registry.get("schema_version") != "edinetdb.consumer-registry.v1":
        raise ValueError("unsupported EDINETDB consumer registry schema")
    quota_owner = config.get("policy", {}).get("quota_owner")
    if registry.get("quota_owner") != quota_owner:
        raise ValueError("quota owner differs between plan and consumer registry")

    repositories = registry.get("repositories", {})
    if repositories.get(quota_owner, {}).get("edinetdb_mode") != "quota_owner":
        raise ValueError("quota owner must be registered with edinetdb_mode=quota_owner")

    allowed_modes = {"quota_owner", "projection_only"}
    for request in plan:
        for projection in request.projections:
            entry = repositories.get(projection.consumer)
            if entry is None:
                raise ValueError(f"unregistered EDINETDB consumer: {projection.consumer}")
            mode = entry.get("edinetdb_mode")
            if mode not in allowed_modes:
                raise ValueError(
                    f"EDINETDB consumer {projection.consumer} is {mode}; "
                    "only quota_owner/projection_only repositories may enter the fetch plan"
                )
            if mode == "quota_owner" and projection.consumer != quota_owner:
                raise ValueError("only the configured quota owner may use quota_owner mode")


def anticipated_network_attempts(
    plan: list[Any],
    ledger: dict[str, Any],
    day: str,
    projections_root: Path,
    *,
    force: bool,
) -> int:
    if force:
        return len(plan)
    return sum(
        1
        for request in plan
        if not already_materialized(ledger, day, request, projections_root)
    )


def validate_budget(
    config: dict[str, Any],
    usage: dict[str, Any],
    day: str,
    anticipated_attempts: int,
) -> None:
    if anticipated_attempts < 0:
        raise ValueError("anticipated_attempts cannot be negative")

    daily_limit = int(config["daily_limit"])
    daily_reserve = int(config["reserve_requests"])
    monthly_limit = int(config["monthly_limit"])
    monthly_reserve = int(config.get("monthly_reserve_requests", 0))
    daily_usable = daily_limit - daily_reserve
    monthly_usable = monthly_limit - monthly_reserve
    if daily_usable <= 0 or monthly_usable <= 0:
        raise ValueError("invalid EDINETDB quota limits/reserves")

    month = day[:7]
    day_used = int(usage.get("days", {}).get(day, 0))
    month_used = int(usage.get("months", {}).get(month, 0))
    if day_used + anticipated_attempts > daily_usable:
        raise ValueError(
            f"daily self-managed EDINETDB budget exceeded: used={day_used}, "
            f"anticipated={anticipated_attempts}, usable={daily_usable}"
        )
    if month_used + anticipated_attempts > monthly_usable:
        raise ValueError(
            f"monthly self-managed EDINETDB budget exceeded: used={month_used}, "
            f"anticipated={anticipated_attempts}, usable={monthly_usable}"
        )


def reserve_usage(
    usage: dict[str, Any],
    day: str,
    attempts: int,
    reservation_id: str,
) -> None:
    month = day[:7]
    usage.setdefault("days", {})[day] = int(usage.get("days", {}).get(day, 0)) + attempts
    usage.setdefault("months", {})[month] = int(usage.get("months", {}).get(month, 0)) + attempts
    usage.setdefault("reservations", []).append(
        {
            "id": reservation_id,
            "day": day,
            "month": month,
            "attempts_reserved": attempts,
            "status": "reserved",
            "created_at": now_utc(),
        }
    )


def set_reservation_status(
    usage: dict[str, Any], reservation_id: str, status: str
) -> None:
    for reservation in reversed(usage.get("reservations", [])):
        if reservation.get("id") == reservation_id:
            reservation["status"] = status
            reservation["updated_at"] = now_utc()
            return
    raise ValueError(f"quota reservation not found: {reservation_id}")




def guard_run(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan)
    ledger_path = Path(args.ledger)
    projections_root = Path(args.projections)
    usage_path = Path(args.usage)
    registry_path = Path(args.registry)

    config = project_section(plan_path, "edinetdb_quota_plan")
    plan = owner_build_plan(config)
    validate_plan(config, plan)
    registry = project_section(registry_path, "edinetdb_consumer_registry")
    validate_consumer_registry(config, registry, plan)

    day = args.day or today_utc()
    ledger = load_ledger(ledger_path)
    attempts = anticipated_network_attempts(
        plan,
        ledger,
        day,
        projections_root,
        force=args.force,
    )
    usage = load_usage(usage_path)
    validate_budget(config, usage, day, attempts)

    print_plan(config, plan, day=day)
    month = day[:7]
    print(f"anticipated_network_attempts={attempts}")
    print(f"self_managed_day_used={usage['days'].get(day, 0)}")
    print(f"self_managed_month_used={usage['months'].get(month, 0)}")

    if args.plan_only:
        return 0
    if attempts == 0:
        print("No EDINETDB network attempt required; projections are already materialized.")
        return 0

    reservation_id = f"{day}:{now_utc()}:{attempts}"
    reserve_usage(usage, day, attempts, reservation_id)
    write_usage(usage_path, usage)

    try:
        result = owner_run(args)
    except Exception:
        usage = load_usage(usage_path)
        set_reservation_status(usage, reservation_id, "failed_or_partial")
        write_usage(usage_path, usage)
        raise

    usage = load_usage(usage_path)
    set_reservation_status(usage, reservation_id, "completed")
    write_usage(usage_path, usage)
    return result


def guard_parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m src.io.get edinetdb-quota-guard",
        description="Fail-close quota guard for the shared EDINETDB quota "
    )
    parser.add_argument("--plan", default=str(DEFAULT_PLAN))
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    parser.add_argument("--projections", default=str(DEFAULT_PROJECTIONS))
    parser.add_argument("--usage", default=str(DEFAULT_USAGE))
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    parser.add_argument("--day")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--force", action="store_true")
    return parser.parse_args(argv)


# === Consolidated section: investor2_kioxia_universe_snapshot ===
UNIVERSE_PATH = ROOT / "data" / "registry" / "investor2_kioxia_semiconductor_universe_50_2026-08-12.json"
BASE_PLAN_PATH = ROOT / "config" / "project.json"
PROJECTIONS_ROOT = ROOT / "data" / "edinetdb_projections" / "KAFKA2306__investor2"
KIOXIA_SNAPSHOT_OUTPUT_PATH = ROOT / "data" / "financial_analysis" / "investor2" / "investor2-kioxia-semiconductor-universe-50-5y-quarterly.json"

FLOW_FIELDS = (
    "revenue",
    "operating_income",
    "ordinary_income",
    "net_income",
    "profit_ifrs",
    "cf_operating",
    "cf_investing",
    "cf_financing",
    "gross_profit",
    "sga",
    "capex",
)
STOCK_FIELDS = (
    "total_assets",
    "net_assets",
    "total_liabilities",
    "total_equity",
    "shareholders_equity",
    "cash",
    "bps",
)
QUARTER_FIELDS = [
    "fiscal_year",
    "quarter",
    "accounting_standard",
    "basis",
    "basis_source",
    *FLOW_FIELDS,
    "eps",
    *STOCK_FIELDS,
    "derivation_method",
    "has_prev_ytd",
    "source_type",
    "prev_source_type",
    "submit_date_time",
    "doc_id",
    "edinet_filing_url",
    "edinet_view_url",
]
MASTER_FIELDS = [
    "edinet_code",
    "sec_code",
    "name",
    "industry",
    "accounting_standard",
    "latest_fiscal_year",
    "listing_status",
]




def dump_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def projection_id(code: str) -> str:
    return f"investor2-kioxia-universe-{code.lower()}-quarterly-5y"


def build_kioxia_snapshot_plan() -> dict[str, Any]:
    base = project_section(BASE_PLAN_PATH, "edinetdb_quota_plan")
    universe = load_json(UNIVERSE_PATH)
    companies = universe["companies"]
    codes = [row["edinet_code"] for row in companies]
    code_consumers = {code: ["KAFKA2306/investor2"] for code in codes}
    requests = []
    for code in codes:
        requests.append(
            {
                "id": projection_id(code),
                "consumer": "KAFKA2306/investor2",
                "method": "GET",
                "path": f"/v1/companies/{code}/financials",
                "params": {"period": "quarterly_standalone", "years": "5"},
                "projection_fields": QUARTER_FIELDS,
            }
        )
    return {
        "schema_version": base["schema_version"],
        "daily_limit": base["daily_limit"],
        "reserve_requests": base["reserve_requests"],
        "monthly_limit": base["monthly_limit"],
        "monthly_reserve_requests": base.get("monthly_reserve_requests", 0),
        "refresh_after_jst": base["refresh_after_jst"],
        "attribution": base["attribution"],
        "consumer_registry": base["consumer_registry"],
        "policy": base["policy"],
        "company_master": {
            "codes": codes,
            "code_consumers": code_consumers,
            "projection_fields": MASTER_FIELDS,
        },
        "requests": requests,
    }


def build_financial_tables(companies: list[dict[str, Any]]) -> dict[str, Any]:
    with TemporaryDirectory(prefix="kioxia-universe-") as temp:
        work = Path(temp)
        source, export = work / "quarters.ndjson", work / "annual.json"
        with source.open("w", encoding="utf-8") as stream:
            for ordinal, company in enumerate(companies):
                stream.write(json.dumps({"company_ordinal": ordinal, "company": company},
                                        ensure_ascii=False) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "+mart_investor2_kioxia_universe_annual",
             "--vars", json.dumps({"investor2_kioxia_quarters_input": str(source),
                                   "investor2_kioxia_annual_export": str(export)})],
            cwd=ROOT / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "annual.duckdb"),
                 "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
        )
        publication, = json.loads(export.read_text(encoding="utf-8"))
        return publication


def aggregate() -> dict[str, Any]:
    universe = load_json(UNIVERSE_PATH)
    companies_out = []
    missing = []

    for company in universe["companies"]:
        code = company["edinet_code"]
        path = PROJECTIONS_ROOT / f"{projection_id(code)}.json"
        if not path.exists():
            missing.append(code)
            continue
        projection = load_json(path)

        companies_out.append(
            {
                **company,
                "projection": {
                    "projection_id": projection.get("projection_id"),
                    "request_fingerprint": projection.get("request_fingerprint"),
                    "provider_response_sha256": projection.get("response_sha256"),
                    "fetched_at": projection.get("fetched_at"),
                    "source_endpoint": projection.get("source_endpoint"),
                },
                "quarterly": projection.get("records", []),
                "annual_derived_from_quarters": [],
            }
        )

    if missing:
        raise RuntimeError(f"missing company projections: {', '.join(missing)}")
    report = build_financial_tables(companies_out)

    payload = {
        "schema_version": "investor2.kioxia-semiconductor-universe-financials.v1",
        "consumer": "KAFKA2306/investor2",
        "dataset_id": "kioxia-semiconductor-universe-50-5y-quarterly",
        "as_of": universe["as_of"],
        "retrieved_at_max": report["retrieved_at_max"],
        "company_count": len(companies_out),
        "requested_years": 5,
        "period": "quarterly_standalone",
        "annual_policy": "derive annual flow totals only when Q1-Q4 standalone values are all present; use Q4 period-end stock values; do not derive annual EPS",
        "canonical_policy": {
            "allowlisted_source_types": report["allowlisted_source_types"],
            "non_allowlisted_rows_are_retained": True,
            "non_allowlisted_rows_location": "company.quarterly with canonical_eligible=false and quarantine_reason",
            "null_is_never_zero": True,
        },
        "counts": report["counts"],
        "universe": universe,
        "companies": report["companies"],
        "provider": "EDINET DB",
        "attribution": "Powered by EDINET DB",
        "provider_terms": "https://edinetdb.jp/legal/terms",
    }
    dump_json(KIOXIA_SNAPSHOT_OUTPUT_PATH, payload)
    return payload


def main_investor2_kioxia_snapshot(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    plan_parser = sub.add_parser("plan")
    plan_parser.add_argument("--output", required=True)
    sub.add_parser("aggregate")
    args = parser.parse_args(argv)

    if args.command == "plan":
        dump_json(Path(args.output), build_kioxia_snapshot_plan())
    else:
        payload = aggregate()
        print(
            json.dumps(
                {
                    "output": str(KIOXIA_SNAPSHOT_OUTPUT_PATH.relative_to(ROOT)),
                    "company_count": payload["company_count"],
                    **payload["counts"],
                },
                ensure_ascii=False,
            )
        )
    return 0


# === Consolidated section: cleanup_merged_branches ===
EPHEMERAL_PREFIXES = (
    "agent/",
    "audit/",
    "chore/",
    "ci/",
    "design/",
    "docs/",
    "feat/",
    "factory/",
    "fix/",
    "refactor/",
    "test/",
)


@dataclass(frozen=True)
class Branch:
    name: str
    sha: str
    protected: bool = False


@dataclass(frozen=True)
class PullRequestHead:
    ref: str
    sha: str
    merged: bool
    repo_full_name: str | None


@dataclass(frozen=True)
class Decision:
    branch: str
    sha: str
    action: str
    reason: str


def select_branch_decisions(
    *,
    branches: Iterable[Branch],
    default_branch: str,
    default_sha: str,
    open_pr_heads: Iterable[PullRequestHead],
    closed_pr_heads: Iterable[PullRequestHead],
    repo_full_name: str,
    prefixes: tuple[str, ...] = EPHEMERAL_PREFIXES,
) -> list[Decision]:
    open_refs = {
        head.ref
        for head in open_pr_heads
        if head.repo_full_name == repo_full_name
    }
    merged_heads: dict[str, set[str]] = {}
    for head in closed_pr_heads:
        if not head.merged or head.repo_full_name != repo_full_name:
            continue
        merged_heads.setdefault(head.ref, set()).add(head.sha)

    decisions: list[Decision] = []
    for branch in sorted(branches, key=lambda item: item.name):
        if branch.name == default_branch:
            decisions.append(
                Decision(branch.name, branch.sha, "keep", "default_branch")
            )
            continue
        if branch.protected:
            decisions.append(
                Decision(branch.name, branch.sha, "keep", "protected")
            )
            continue
        if not branch.name.startswith(prefixes):
            decisions.append(
                Decision(branch.name, branch.sha, "keep", "non_ephemeral_prefix")
            )
            continue
        if branch.name in open_refs:
            decisions.append(
                Decision(branch.name, branch.sha, "keep", "open_pull_request")
            )
            continue
        if branch.sha == default_sha:
            decisions.append(
                Decision(branch.name, branch.sha, "delete", "same_as_default")
            )
            continue
        if branch.sha in merged_heads.get(branch.name, set()):
            decisions.append(
                Decision(branch.name, branch.sha, "delete", "exact_merged_pr_head")
            )
            continue
        decisions.append(
            Decision(branch.name, branch.sha, "keep", "no_merge_proof")
        )
    return decisions


def apply_ancestry_proof(
    decisions: Iterable[Decision], *, ancestor_shas: set[str]
) -> list[Decision]:
    """Upgrade only unresolved ephemeral branches with exact ancestry proof.

    The caller must establish that every SHA in ``ancestor_shas`` is the merge
    base of ``sha...default`` with zero commits behind. Open/protected/default
    decisions are never reconsidered here.
    """

    upgraded: list[Decision] = []
    for decision in decisions:
        if decision.reason == "no_merge_proof" and decision.sha in ancestor_shas:
            upgraded.append(
                replace(decision, action="delete", reason="ancestor_of_default")
            )
        else:
            upgraded.append(decision)
    return upgraded


class GitHubApi:
    def __init__(self, *, repo: str, token: str) -> None:
        self.repo = repo
        self.token = token
        self.base = f"https://api.github.com/repos/{repo}"

    def _request(self, path: str, *, method: str = "GET") -> Any:
        request = urllib.request.Request(
            f"{self.base}{path}",
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "kafka2306-residue-free-branch-gc",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"GitHub API {method} {path} failed: HTTP {exc.code}: {detail}"
            ) from exc
        if not body:
            return None
        return json.loads(body)

    def get_repo(self) -> dict[str, Any]:
        return self._request("")

    def paged(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        separator = "&" if "?" in path else "?"
        page = 1
        while True:
            chunk = self._request(f"{path}{separator}per_page=100&page={page}")
            if not isinstance(chunk, list):
                raise RuntimeError(f"expected list from GitHub API path {path}")
            items.extend(chunk)
            if len(chunk) < 100:
                return items
            page += 1

    def branches(self) -> list[Branch]:
        return [
            Branch(
                name=item["name"],
                sha=item["commit"]["sha"],
                protected=bool(item.get("protected", False)),
            )
            for item in self.paged("/branches")
        ]

    def pull_heads(self, *, state: str) -> list[PullRequestHead]:
        pulls = self.paged(f"/pulls?state={state}")
        result: list[PullRequestHead] = []
        for pull in pulls:
            head = pull.get("head") or {}
            head_repo = head.get("repo") or {}
            result.append(
                PullRequestHead(
                    ref=str(head.get("ref", "")),
                    sha=str(head.get("sha", "")),
                    merged=bool(pull.get("merged_at")),
                    repo_full_name=head_repo.get("full_name"),
                )
            )
        return result

    def is_ancestor(self, candidate_sha: str, default_sha: str) -> bool:
        """Return true only when GitHub proves candidate is contained in default."""

        candidate = urllib.parse.quote(candidate_sha, safe="")
        default = urllib.parse.quote(default_sha, safe="")
        payload = self._request(f"/compare/{candidate}...{default}")
        if not isinstance(payload, dict):
            return False
        merge_base = payload.get("merge_base_commit") or {}
        return (
            merge_base.get("sha") == candidate_sha
            and payload.get("behind_by") == 0
            and payload.get("status") in {"ahead", "identical"}
        )

    def delete_branch(self, branch: str) -> None:
        ref = urllib.parse.quote(f"heads/{branch}", safe="/")
        self._request(f"/git/refs/{ref}", method="DELETE")


def run_branch_cleanup(*, apply: bool, repo: str, token: str) -> int:
    api = GitHubApi(repo=repo, token=token)
    metadata = api.get_repo()
    default_branch = str(metadata["default_branch"])
    branches = api.branches()
    by_name = {branch.name: branch for branch in branches}
    if default_branch not in by_name:
        raise RuntimeError(f"default branch {default_branch!r} missing from branch list")
    default_sha = by_name[default_branch].sha

    decisions = select_branch_decisions(
        branches=branches,
        default_branch=default_branch,
        default_sha=default_sha,
        open_pr_heads=api.pull_heads(state="open"),
        closed_pr_heads=api.pull_heads(state="closed"),
        repo_full_name=repo,
    )

    unresolved_shas = {
        decision.sha
        for decision in decisions
        if decision.reason == "no_merge_proof"
    }
    ancestor_shas: set[str] = set()
    for sha in sorted(unresolved_shas):
        try:
            if api.is_ancestor(sha, default_sha):
                ancestor_shas.add(sha)
        except RuntimeError as exc:
            # A failed proof must preserve the branch, not turn into authority
            # to delete it. Surface the failure in logs for later audit.
            print(f"ANCESTRY_PROOF_UNAVAILABLE {sha}: {exc}", file=sys.stderr)

    decisions = apply_ancestry_proof(decisions, ancestor_shas=ancestor_shas)
    deletions = [item for item in decisions if item.action == "delete"]

    for decision in decisions:
        print(
            json.dumps(
                {
                    "branch": decision.branch,
                    "sha": decision.sha,
                    "action": decision.action,
                    "reason": decision.reason,
                },
                sort_keys=True,
            )
        )

    if apply:
        for decision in deletions:
            api.delete_branch(decision.branch)
            print(f"DELETED {decision.branch} {decision.reason}")

    print(
        json.dumps(
            {
                "mode": "apply" if apply else "dry-run",
                "branch_count": len(decisions),
                "delete_count": len(deletions),
            },
            sort_keys=True,
        )
    )
    return 0


def branch_cleanup_parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Delete only proven-merged or default-contained ephemeral GitHub branches."
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    return parser.parse_args(argv)


def main_cleanup_merged_branches(argv: list[str] | None = None) -> int:
    args = branch_cleanup_parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    if not args.repo:
        print("repository is required via --repo or GITHUB_REPOSITORY", file=sys.stderr)
        return 2
    if not token:
        print("GITHUB_TOKEN is required", file=sys.stderr)
        return 2
    return run_branch_cleanup(apply=args.apply, repo=args.repo, token=token)



def _cmd_infrastructure_ledger(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.io.get infrastructure-ledger")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--source", type=Path, default=Path("data/raw/company_ir/capex_project_seed_v1.json"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    report = ingest_primary_seeds(args.root, args.source, dry_run=args.dry_run)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


def _cmd_edinetdb_quota_owner(argv: list[str]) -> int:
    return owner_run(owner_parse_args(argv))


def _cmd_edinetdb_quota_guard(argv: list[str]) -> int:
    args = guard_parse_args(argv)
    return guard_run(args)


def main() -> int | None:
    commands = {
        "sec-archive": acquire_archive,
        "sec-ai-infrastructure": acquire_ai_infrastructure,
        "sec-research-backfill": backfill_research_sec_actuals,
        "sec-verify": verify_companyfacts,
        "earnings-ledger": acquire_earnings_ledger,
        "earnings-evidence": acquire_earnings_evidence,
        "nand-kpis": main_update_nand_kpis,
        "market-positioning": main_update_market_positioning,
        "revenue-growth": main_derive_revenue_growth,
        "audit-contract": main_audit_earnings_contract,
        "infrastructure-ledger": _cmd_infrastructure_ledger,
        "google-sheets": main_ingest_google_sheets,
        "validate-canonical": main_validate_canonical,
        "edinetdb-quota-owner": _cmd_edinetdb_quota_owner,
        "edinetdb-quota-guard": _cmd_edinetdb_quota_guard,
        "investor2-kioxia-snapshot": main_investor2_kioxia_snapshot,
        "cleanup-branches": main_cleanup_merged_branches,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=commands)
    argv = sys.argv[1:]
    command = parser.parse_args(argv[:1]).command
    return commands[command](argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
