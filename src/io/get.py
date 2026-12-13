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

ROOT = Path(__file__).resolve().parents[2]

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

    from src.derive_revenue_growth import load_ndjson as load_revenue_ndjson, merge_actuals, project_actuals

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


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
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


def main() -> int | None:
    commands = {
        "sec-archive": acquire_archive,
        "sec-ai-infrastructure": acquire_ai_infrastructure,
        "sec-research-backfill": backfill_research_sec_actuals,
        "sec-verify": verify_companyfacts,
        "earnings-ledger": acquire_earnings_ledger,
        "earnings-evidence": acquire_earnings_evidence,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=commands)
    argv = sys.argv[1:]
    command = parser.parse_args(argv[:1]).command
    return commands[command](argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
