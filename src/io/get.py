"""Acquire IVV holdings and SEC originals; leave financial transformations to dbt."""
from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

from src.sec_bulk import ARCHIVES, RequestPolicy, canonical_json, download, extract_selected, sha256_bytes, sha256_path, utc_now

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "data/sec_bulk"
IVV = "https://www.ishares.com/us/products/239726/ishares-core-s-p-500-etf/latest-holdings.csv"
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"


def fetch(url: str, directory: Path, policy: RequestPolicy) -> tuple[bytes, str]:
    policy.wait()
    request = urllib.request.Request(url, headers={"User-Agent": policy.user_agent, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read()
    digest = sha256_bytes(raw)
    target = directory / digest
    if not target.exists():
        temporary = target.with_suffix(".part")
        temporary.write_bytes(raw)
        temporary.replace(target)
    return raw, digest


def ticker_key(ticker: str) -> str:
    return ticker.upper().replace(" ", "").replace(".", "").replace("-", "")


def holdings(raw: bytes, ticker_raw: bytes) -> tuple[str, list[dict]]:
    records = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    as_of = datetime.strptime(next(row[1] for row in records if row and row[0] == "Fund Holdings as of"), "%b %d, %Y").date().isoformat()
    header = next(i for i, row in enumerate(records) if row and row[0] == "Ticker")
    tickers: dict[str, set[int]] = {}
    for item in json.loads(ticker_raw).values():
        tickers.setdefault(ticker_key(item["ticker"]), set()).add(int(item["cik_str"]))
    result = []
    for record in records[header + 1:]:
        row = dict(zip(records[header], record))
        if row.get("Asset Class") != "Equity" or row.get("Type") != "EQUITY":
            continue
        ticker = row["Ticker"]
        candidates = tickers.get(ticker_key(ticker), set())
        result.append({
            "ticker": ticker, "name": row["Name"], "sector": row["Sector"],
            "market_weight": row.get("Market Weight") or row["Weight (%)"],
            "cik": next(iter(candidates)) if len(candidates) == 1 else None,
            "mapping_status": "matched" if len(candidates) == 1 else "ambiguous" if candidates else "unmatched",
        })
    if len(result) < 490 or len({row["ticker"] for row in result}) != len(result):
        raise ValueError("IVV equity holdings incomplete or duplicate ticker")
    return as_of, result


def select_archive(kind: str, wanted: dict[str, str], directory: Path, policy: RequestPolicy) -> tuple[dict[int, tuple[str, str]], dict]:
    archive = CACHE / kind / (kind + ".zip")
    metadata = download(ARCHIVES[kind], archive, policy.user_agent, policy=policy)
    target = directory / kind / str(metadata["sha256"])
    with zipfile.ZipFile(archive) as source:
        members = {Path(name).name for name in source.namelist()}
    available = {name: key for name, key in wanted.items() if name in members}
    extract_selected(archive, target, {name: key for name, key in available.items() if not (target / name).is_file()})
    return {
        int(name[3:-5]): (str(target / name), sha256_path(target / name))
        for name in available
    }, metadata


def main() -> None:
    policy = RequestPolicy(os.environ["SEC_USER_AGENT"])
    directory = CACHE / "sp500"
    directory.mkdir(parents=True, exist_ok=True)
    raw, holdings_hash = fetch(IVV, directory, policy)
    ticker_raw, ticker_hash = fetch(SEC_TICKERS, directory, policy)
    as_of, rows = holdings(raw, ticker_raw)
    wanted = {f"CIK{row['cik']:010d}.json": str(row["cik"]) for row in rows if row["cik"] is not None}
    if not wanted:
        raise ValueError("No IVV holdings resolved to SEC CIKs")
    facts, facts_meta = select_archive("companyfacts", wanted, directory, policy)
    filings, filings_meta = select_archive("submissions", wanted, directory, policy)
    observed = utc_now()
    for row in rows:
        facts_path, facts_hash = facts.get(row["cik"], (None, None))
        filings_path, filings_hash = filings.get(row["cik"], (None, None))
        row.update(
            holdings_as_of=as_of, observed_at=observed, holdings_source_url=IVV,
            holdings_sha256=holdings_hash, ticker_map_sha256=ticker_hash,
            facts_path=facts_path, facts_sha256=facts_hash,
            filings_path=filings_path, filings_sha256=filings_hash,
        )
    manifest = directory / "holdings.ndjson"
    temporary = manifest.with_suffix(".part")
    temporary.write_bytes(b"".join(canonical_json(row) + b"\n" for row in rows))
    temporary.replace(manifest)
    metadata = directory / "sources.json"
    temporary = metadata.with_suffix(".part")
    temporary.write_bytes(canonical_json({"holdings_url": IVV, "holdings_sha256": holdings_hash,
        "ticker_map_url": SEC_TICKERS, "ticker_map_sha256": ticker_hash,
        "companyfacts": facts_meta, "submissions": filings_meta, "observed_at": observed}))
    temporary.replace(metadata)
    variables = {
        "sp500_holdings": str(manifest),
        "sp500_facts_paths": [path for path, _ in facts.values()],
        "sp500_filings_paths": [path for path, _ in filings.values()],
        "sp500_company_export": str(directory / "companies.parquet"),
        "sp500_summary_export": str(directory / "summary.json"),
    }
    subprocess.run(
        ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "build",
         "--profiles-dir", ".", "--select", "+mart_sp500_bottom_up", "--vars", json.dumps(variables)],
        cwd=ROOT / "dbt", check=True,
    )
    print(directory / "summary.json")


if __name__ == "__main__":
    main()
