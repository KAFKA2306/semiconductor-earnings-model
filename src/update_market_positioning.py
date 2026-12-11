#!/usr/bin/env python3
"""Collect official positioning and semiconductor-sales observations.

The collector is fail-closed: it retains existing observations when a source is
unavailable and never substitutes estimates for missing official values.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data" / "market_positioning"
OBSERVATIONS_PATH = DATA_DIR / "observations.json"
STATE_PATH = DATA_DIR / "collection_state.json"
REGISTRY_PATH = DATA_DIR / "source_registry.json"

JQUANTS_BASE = "https://api.jquants.com/v2"
KOFIA_BASE = "https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService"
SIA_ARCHIVE_URLS = (
    "https://www.semiconductors.org/policies/market-data/",
    "https://www.semiconductors.org/policies/tax/market-data/?type=post",
)
DEFAULT_USER_AGENT = "KAFKA2306 semiconductor-earnings-model market positioning collector"


SCHEMA_VERSION = "1.0.0"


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


def normalize_date(value: Any) -> str:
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
        "schema_version": SCHEMA_VERSION,
        "source_id": source,
        "entity": entity,
        "metric": metric,
        "observed_date": normalize_date(day),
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
        entity, day = _jpx_entity(record.get("Code")), normalize_date(record.get("Date"))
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
        entity, day = _jpx_entity(record.get("Code")), normalize_date(record.get("Date"))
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
        day = normalize_date(row.get("basDt"))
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
    observations: Sequence[Mapping[str, Any]], *, fetched_at: str, merge_source: bool,
    first_new_ordinal: int | None = None,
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
merge_source = sys.argv[2] == "1"
models = ["int_market_positioning_indicators"]
if merge_source:
    models.append("int_market_positioning_publication")
compiled = dbtRunner().invoke(["--quiet", "compile", "--profiles-dir", ".",
    "--target-path", str(work), "--log-path", str(work),
    "--vars", json.dumps({"market_positioning_in_memory": True, "market_merge_source": merge_source,
        "market_first_new_ordinal": json.loads(sys.argv[3])}),
    "--select", *models])
if not compiled.success:
    raise RuntimeError("dbt could not compile market positioning indicators")
query, = work.glob("compiled/*/models/intermediate/int_market_positioning_indicators.sql")
with duckdb.connect(":memory:", config={"temp_directory": ""}) as db:
    db.execute("create temporary table market_positioning_input as select ?::json as doc", [sys.stdin.read()])
    indices = []
    new_sia_count = 0
    if merge_source:
        publication, = work.glob("compiled/*/models/intermediate/int_market_positioning_publication.sql")
        selection = publication.read_text(encoding="utf-8").strip().removesuffix(";")
        db.execute("create temporary table market_source_selection as " + selection)
        selected = db.execute(
            "select ordinal, new_sia_count from market_source_selection order by source_order"
        ).fetchall()
        indices = [row[0] for row in selected]
        if selected:
            new_sia_count = selected[0][1]
    results = db.execute(query.read_text(encoding="utf-8")).fetchone()[0]
    print("\\n__MARKET_INDICATORS_JSON__")
    print(json.dumps({"indices": indices, "rows": json.loads(results), "new_sia_count": new_sia_count}))
"""
    with TemporaryDirectory(prefix="market-positioning-") as temp:
        root = Path(temp)
        result = subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "python", "-c", script, str(root), "1" if merge_source else "0", json.dumps(first_new_ordinal)],
            cwd=Path(__file__).resolve().parents[1] / "dbt", text=True, capture_output=True,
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


def build_derived_observations(observations: Sequence[Mapping[str, Any]], *, fetched_at: str) -> list[dict[str, Any]]:
    return calculate_market_positioning(observations, fetched_at=fetched_at, merge_source=False)[1]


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
                cwd=Path(__file__).resolve().parents[1] / "dbt", text=True, capture_output=True,
                env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "publication.duckdb")},
            )
            if result.returncode:
                raise RuntimeError(f"Market positioning publication failed:\n{result.stdout}{result.stderr}")
            projection, = json.loads(output.read_text(encoding="utf-8"))
    return projection["observations"]


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == rendered:
        return
    path.write_text(rendered, encoding="utf-8")


def request_bytes(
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


def request_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], str]:
    raw, final_url = request_bytes(url, params=params, headers=headers)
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
        payload, final_url = request_json(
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
    credit_payload, credit_url = request_json(
        f"{KOFIA_BASE}/getGrantingOfCreditBalanceInfo", params=common
    )
    funds_payload, funds_url = request_json(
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
            raw, final_url = request_bytes(archive_url)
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
            raw, final_url = request_bytes(link)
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
    raw, final_url = request_bytes(canonical_url)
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
        day = normalize_date(record["date"])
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
    raw, url = request_bytes(H10_USDJPY_PUBLICATION)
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

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lookback-days", type=int, default=400)
    parser.add_argument("--kofia-rows", type=int, default=250)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail when a configured authenticated source or the public SIA source errors",
    )
    args = parser.parse_args()

    fetched_at = utc_now_iso()
    existing_payload = load_json(
        OBSERVATIONS_PATH, {"schema_version": SCHEMA_VERSION, "observations": []}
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
        [*existing_source, *all_new], fetched_at=fetched_at, merge_source=True,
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
        "schema_version": SCHEMA_VERSION,
        "generated_at": fetched_at,
        "source_registry_sha256": canonical_json_hash(load_json(REGISTRY_PATH, {})),
        "observations": merged,
    }
    state_payload = {
        "schema_version": SCHEMA_VERSION,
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
        write_json(OBSERVATIONS_PATH, payload)
    previous_state = load_json(STATE_PATH, {})
    if observations_changed or not same_collection_state(previous_state, state_payload):
        write_json(STATE_PATH, state_payload)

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


if __name__ == "__main__":
    sys.exit(main())
