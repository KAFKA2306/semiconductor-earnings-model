#!/usr/bin/env python3
"""Acquire and verify source-bound SEC EDGAR data."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, TextIO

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


def run_sec_model(
    work: Path, model: str, variables: dict[str, Any], database: str, *, stdout: TextIO | None = None,
) -> None:
    subprocess.run(
        ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
         "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
         "--select", model, "--vars", json.dumps(variables)],
        cwd=ROOT / "dbt", stdout=stdout, check=True,
        env={**os.environ, "SEMICON_DBT_DATABASE": str(work / f"{database}.duckdb")},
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
        run_sec_model(work, "stg_sec_edgar__bulk_records", variables, "bulk", stdout=sys.stderr)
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


def request_json(url: str, user_agent: str, retries: int = 3, timeout: int = 30) -> dict[str, Any]:
    if not user_agent.strip():
        raise RuntimeError("SEC_USER_AGENT must not be empty")
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": user_agent, "Accept-Encoding": "identity", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
            if attempt + 1 < retries:
                time.sleep(2**attempt)
    assert last is not None
    raise last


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
        run_sec_model(work, "mart_ai_infrastructure_sec_cash_ppe", variables, "infrastructure")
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
REVENUE_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)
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
        run_sec_model(root, "mart_verified_sec_facts", {
            "verified_sec_facts_input": str(source),
            "verified_sec_facts_export": str(output),
            "verified_sec_facts_metric": metric,
        }, "sec_facts", stdout=sys.stderr)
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



def main() -> int | None:
    commands = {
        "sec-archive": acquire_archive,
        "sec-ai-infrastructure": acquire_ai_infrastructure,
        "sec-verify": verify_companyfacts,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=commands)
    argv = sys.argv[1:]
    command = parser.parse_args(argv[:1]).command
    return commands[command](argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
