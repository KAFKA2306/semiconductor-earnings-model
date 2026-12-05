"""Normalization and point-in-time calculations for market positioning data."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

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


def observation_key(item: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return tuple(str(item[key]) for key in ("source_id", "entity", "metric", "observed_date"))  # type: ignore[return-value]


def merge_observations(existing: Iterable[Mapping[str, Any]], new: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged = {observation_key(item): dict(item) for item in [*existing, *new]}
    return sorted(merged.values(), key=lambda item: (item["entity"], item["metric"], item["observed_date"], item["source_id"]))


def build_derived_observations(observations: Sequence[Mapping[str, Any]], *, fetched_at: str) -> list[dict[str, Any]]:
    jpx_metrics = {"margin_long_balance_shares", "margin_short_balance_shares", "trading_volume_shares", "close_price"}
    kr_metrics = {"credit_financing_total_won", "investor_deposits_won", "forced_liquidation_amount_won"}
    with TemporaryDirectory(prefix="market-positioning-") as temp:
        root = Path(temp)
        source, output = root / "input.ndjson", root / "market.json"
        with source.open("w", encoding="utf-8") as port:
            for ordinal, item in enumerate(observations):
                entity, metric = item.get("entity"), item.get("metric")
                usable = (
                    str(entity).startswith("JPX:") and metric in jpx_metrics
                    or entity == "KR:equity_market" and metric in kr_metrics
                    or entity == "WORLD:semiconductors" and metric == "monthly_sales_usd_bn_3mma"
                )
                value = as_number(item.get("value")) if usable else None
                if value is not None:
                    port.write(json.dumps({
                        "entity": entity, "metric": metric, "day": normalize_date(item["observed_date"]),
                        "value": value, "ordinal": ordinal,
                    }) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(root), "--log-path", str(root),
             "--select", "int_market_positioning_indicators", "--vars", json.dumps({
                 "market_positioning_input": str(source), "market_positioning_export": str(output),
             })],
            cwd=Path(__file__).resolve().parents[1] / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(root / "market.duckdb")},
            stdout=sys.stderr,
        )
        rows = json.loads(output.read_text(encoding="utf-8"))

    output_rows = []
    for row in rows:
        evidence = row["evidence"]
        for field in ("volume_hash", "close_hash", "base_hash"):
            if field in evidence:
                evidence[field] = canonical_json_hash(evidence[field])
        output_rows.append(_obs(
            "derived_market_positioning", row["entity"], row["metric"], row["day"],
            round(row["value"], 8), row["unit"], row["source_url"], fetched_at, evidence,
            row["frequency"], "derived",
        ))
    return output_rows


def latest_by_metric(observations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    latest: dict[str, Mapping[str, Any]] = {}
    for item in observations:
        key = f"{item['entity']}::{item['metric']}"
        if key not in latest or item["observed_date"] > latest[key]["observed_date"]:
            latest[key] = item
    return {key: dict(value) for key, value in sorted(latest.items())}


def build_public_api(observations: Sequence[Mapping[str, Any]], generated_at: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "observation_count": len(observations),
        "latest": latest_by_metric(observations),
        "observations": list(observations),
        "methodology_url": "https://github.com/KAFKA2306/semiconductor-earnings-model/blob/main/docs/market-positioning-pipeline.md",
    }
