from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
from datetime import date, timedelta
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from typing import Any, Iterable, Sequence

HORIZON_DAYS = {"1m": 30, "3m": 91, "6m": 182, "12m": 365}


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _rank(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=values.__getitem__)
    out = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i + 1
        while j < len(order) and values[order[j]] == values[order[i]]:
            j += 1
        average_rank = (i + 1 + j) / 2.0
        for k in range(i, j):
            out[order[k]] = average_rank
        i = j
    return out


def pearson(x: Sequence[float], y: Sequence[float]) -> float | None:
    if len(x) != len(y) or len(x) < 2:
        return None
    mx, my = mean(x), mean(y)
    dx = [value - mx for value in x]
    dy = [value - my for value in y]
    denominator = math.sqrt(sum(value * value for value in dx) * sum(value * value for value in dy))
    if denominator == 0:
        return None
    return sum(a * b for a, b in zip(dx, dy, strict=True)) / denominator


def spearman(x: Sequence[float], y: Sequence[float]) -> float | None:
    if len(x) != len(y) or len(x) < 2:
        return None
    return pearson(_rank(x), _rank(y))


def quantile_labels(values: Sequence[float], bins: int) -> list[int]:
    if bins < 2:
        raise ValueError("bins must be >= 2")
    order = sorted(range(len(values)), key=values.__getitem__)
    labels = [0] * len(values)
    size = len(values)
    for position, index in enumerate(order):
        labels[index] = min(bins, position * bins // size + 1)
    return labels


def attach_forward_returns(
    factor_rows: Iterable[dict[str, Any]],
    price_rows: Iterable[dict[str, Any]],
    horizons: dict[str, int] | None = None,
    max_price_lag_days: int = 7,
) -> list[dict[str, Any]]:
    factors = list(factor_rows)
    if not factors:
        return []
    # Prices enter through stdin; compilation and its logs never see the raw market data.
    script = """
import pathlib
import sys
import duckdb
from dbt.cli.main import dbtRunner

target = pathlib.Path(sys.argv[1])
data = sys.stdin.read()
result = dbtRunner().invoke(["--quiet", "compile", "--profiles-dir", ".",
        "--target-path", str(target), "--log-path", str(target),
        "--select", "int_factor_forward_returns", "--vars", sys.argv[2]])
if not result.success:
    raise RuntimeError("dbt could not compile factor forward returns")
query, = target.glob("compiled/*/models/intermediate/int_factor_forward_returns.sql")
with duckdb.connect(":memory:", config={"temp_directory": ""}) as db:
    db.execute("create temporary table factor_return_input as select ?::json as doc", [data])
    sql = query.read_text(encoding="utf-8").strip().removesuffix(";")
    result = db.execute("select coalesce(to_json(list(x order by ordinal)), '[]') from (" + sql + ") x").fetchone()[0]
    (target / "forward-returns.json").write_text(result, encoding="utf-8")
"""
    with TemporaryDirectory(prefix="factor-returns-") as temp:
        work = Path(temp)
        result = subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "python", "-c", script,
             str(work), json.dumps({"factor_returns_in_memory": True, "factor_returns_max_lag": max_price_lag_days})],
            cwd=Path(__file__).resolve().parents[1] / "dbt", text=True, capture_output=True,
            input=json.dumps({"factors": factors, "prices": list(price_rows), "horizons": horizons or HORIZON_DAYS},
                             ensure_ascii=False),
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "compile.duckdb")},
        )
        if result.returncode:
            raise RuntimeError(f"Factor return calculation failed:\n{result.stdout}{result.stderr}")
        attached = []
        for row in json.loads((work / "forward-returns.json").read_text(encoding="utf-8")):
            result = {**factors[row["ordinal"]], "value": row["value"], "forward_returns": row["forward_returns"]}
            if row["start_price_date"] is None:
                result["missing_reason"] = "no_start_price_within_lag"
            else:
                result["start_price_date"] = row["start_price_date"]
            attached.append(result)
        return attached


def factor_statistics(attached: list[dict[str, Any]], horizons: dict[str, int], bins: int,
                      min_cross_section: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not attached:
        return [], []
    with TemporaryDirectory(prefix="factor-statistics-") as temp:
        work = Path(temp)
        source, output = work / "derived-input.json", work / "statistics.json"
        source.write_text(json.dumps({"horizons": list(horizons), "rows": [
            {"factor_name": row.get("factor_name"), "as_of": row["as_of"], "value": _finite(row.get("value")),
             "forward_returns": {key: _finite(value) for key, value in row.get("forward_returns", {}).items()},
             "observation": {
                 key: row[key] for key in ("entity_id", "factor_name", "known_at", "age_days", "unit",
                                          "source_type", "value", "forward_returns", "evidence_ids")
                 if key in row
             }}
            for row in attached
        ]}, ensure_ascii=False), encoding="utf-8")
        result = subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_factor_lab_statistics", "--vars", json.dumps({
                 "factor_statistics_input": str(source), "factor_statistics_export": str(output),
                 "factor_statistics_bins": bins, "factor_statistics_min_cross_section": min_cross_section,
             })],
            cwd=Path(__file__).resolve().parents[1] / "dbt", text=True, capture_output=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "statistics.duckdb")},
        )
        if result.returncode:
            raise RuntimeError(f"Factor statistics calculation failed:\n{result.stdout}{result.stderr}")
        rows = json.loads(output.read_text(encoding="utf-8"))
    return ([row["record"] for row in rows if row["kind"] == "test"],
            [row["record"] for row in rows if row["kind"] == "normalized"])


def build_factor_lab(
    factor_rows: Sequence[dict[str, Any]],
    price_rows: Sequence[dict[str, Any]],
    horizons: dict[str, int] | None = None,
    bins: int = 5,
    min_cross_section: int = 3,
) -> dict[str, Any]:
    horizons = horizons or HORIZON_DAYS
    attached = attach_forward_returns(factor_rows, price_rows, horizons=horizons)
    tests, normalized = factor_statistics(attached, horizons, bins, min_cross_section)
    payload = {
        "schema_version": "factor-lab.v1",
        "methodology": {
            "return_formula": "end_close / start_close - 1",
            "start_price_rule": "first close on or after factor as_of, bounded by max price lag",
            "rank_ic": "Spearman cross-sectional correlation with average ranks for ties",
            "ic": "Pearson cross-sectional correlation",
            "quantiles": bins,
            "min_cross_section": min_cross_section,
            "horizons_calendar_days": horizons,
            "anti_leakage": "factor value must be observable on or before as_of; future returns start no earlier than as_of",
        },
        "factor_observations": normalized,
        "factor_tests": tests,
        "audit": {
            "factor_row_count": len(factor_rows),
            "attached_row_count": len(attached),
            "factor_count": len({row["factor_name"] for row in tests}),
            "test_count": len(tests),
            "rows_without_start_price": sum(row.get("missing_reason") == "no_start_price_within_lag" for row in attached),
            "rows_with_any_forward_return": sum(any(value is not None for value in row.get("forward_returns", {}).values()) for row in attached),
        },
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload["content_hash"] = hashlib.sha256(canonical.encode()).hexdigest()
    return payload


def _load_rows(path: Path) -> list[dict[str, Any]]:
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
        return payload["rows"]
    raise ValueError(f"unsupported row container: {path}")


def build_factor_panel(financial: dict[str, Any], max_age_days: int = 550) -> list[dict[str, Any]]:
    if max_age_days < 1:
        raise ValueError("max_age_days must be positive")
    if not financial.get("observations"):
        return []
    with TemporaryDirectory(prefix="factor-inputs-") as temp:
        work = Path(temp)
        source, output = work / "financial.json", work / "factor-panel.json"
        source.write_text(json.dumps({"observations": financial["observations"]}, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_factor_inputs_point_in_time",
             "--vars", json.dumps({"factor_inputs_source": str(source), "factor_inputs_export": str(output),
                                   "factor_inputs_max_age": max_age_days})],
            cwd=Path(__file__).resolve().parents[1] / "dbt",
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "factor-inputs.duckdb")}, check=True,
        )
        return json.loads(output.read_text(encoding="utf-8"))


def entity_yahoo_symbols(financial: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for entity in financial.get("entities", []):
        entity_id = str(entity.get("id") or "")
        ticker = str(entity.get("ticker") or "").strip()
        if not entity_id:
            continue
        prefix, _, code = entity_id.partition(":")
        exchange = str(entity.get("exchange") or "").strip().lower()
        symbol = ""
        if "kosdaq" in exchange:
            symbol = f"{ticker.zfill(6)}.KQ" if ticker else ""
        elif "korea" in exchange or exchange in {"krx", "kospi"}:
            symbol = f"{ticker.zfill(6)}.KS" if ticker else ""
        elif exchange.startswith("tse") or "tokyo stock exchange" in exchange:
            symbol = f"{ticker}.T" if ticker else ""
        elif prefix == "JP" and code:
            symbol = f"{code}.T"
        elif prefix == "KR" and code:
            symbol = f"{code.zfill(6)}.KS"
        elif prefix == "TW" and code:
            symbol = f"{code}.TW"
        elif prefix == "US" and ticker:
            symbol = ticker
        elif ticker:
            symbol = ticker
        if symbol:
            result[entity_id] = symbol
    return result


def _close_series(raw: Any, symbol: str, symbol_count: int) -> Any:
    if symbol_count > 1:
        try:
            frame = raw[symbol]
        except KeyError:
            return None
    else:
        frame = raw
        if getattr(frame.columns, "nlevels", 1) > 1:
            first_level = set(map(str, frame.columns.get_level_values(0)))
            if symbol in first_level:
                frame = frame[symbol]
    if "Close" not in frame:
        return None
    series = frame["Close"]
    if getattr(series, "ndim", 1) > 1:
        series = series.iloc[:, 0]
    return series.dropna()


def download_prices(
    symbols: dict[str, str],
    start: str,
    end: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    import pandas as pd
    import yfinance as yf

    reverse = {symbol: entity for entity, symbol in symbols.items()}
    requested = sorted(reverse)
    if not requested:
        return [], {
            "source": "Yahoo Finance via yfinance",
            "symbols": {},
            "raw_sha256": None,
            "raw_persisted": False,
        }

    raw = yf.download(
        requested,
        start=start,
        end=end,
        interval="1d",
        auto_adjust=False,
        actions=False,
        repair=True,
        group_by="ticker",
        threads=True,
        progress=False,
    )
    if raw is None or raw.empty:
        raise RuntimeError("Yahoo price download returned no rows")

    rows: list[dict[str, Any]] = []
    digest = hashlib.sha256()
    for symbol in requested:
        series = _close_series(raw, symbol, len(requested))
        if series is None:
            continue
        for index, value in series.items():
            day = pd.Timestamp(index).date().isoformat()
            close = float(value)
            entity = reverse[symbol]
            rows.append({"entity_id": entity, "date": day, "close": close})
            digest.update(f"{entity}|{day}|{close:.12g}\n".encode())

    rows.sort(key=lambda row: (row["entity_id"], row["date"]))
    if not rows:
        raise RuntimeError("Yahoo price download contained no usable closes")
    return rows, {
        "source": "Yahoo Finance via yfinance",
        "symbols": symbols,
        "raw_sha256": digest.hexdigest(),
        "raw_persisted": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build point-in-time factor research from saved or live inputs.")
    parser.add_argument("--financial-db", type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--factors", type=Path)
    parser.add_argument("--prices", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-age-days", type=int, default=550)
    parser.add_argument("--bins", type=int, default=5)
    parser.add_argument("--min-cross-section", type=int, default=3)
    args = parser.parse_args()
    if args.financial_db:
        if args.factors or args.prices:
            parser.error("--financial-db cannot be combined with --factors or --prices")
        financial = json.loads(args.financial_db.read_text(encoding="utf-8"))
        rows = build_factor_panel(financial, max_age_days=args.max_age_days)
        symbols = entity_yahoo_symbols(financial)
        if args.live:
            if not rows:
                raise RuntimeError("factor panel is empty")
            start = min(row["as_of"] for row in rows)
            end = (date.today() + timedelta(days=1)).isoformat()
            prices, evidence = download_prices(symbols, start, end)
            payload = build_factor_lab(rows, prices, bins=args.bins, min_cross_section=args.min_cross_section)
            payload["market_data"] = evidence
            payload["input_contract"] = {
                "financial_schema_version": financial.get("schema_version"),
                "factor_panel_rows": len(rows),
                "raw_market_prices_persisted": False,
            }
        else:
            payload = {"schema_version": "factor-input.v1", "rows": rows, "entity_yahoo_symbols": symbols}
    else:
        if args.live or not args.factors or not args.prices:
            parser.error("provide --financial-db for a panel or live run, or supply both --factors and --prices")
        payload = build_factor_lab(
            _load_rows(args.factors), _load_rows(args.prices),
            bins=args.bins, min_cross_section=args.min_cross_section,
        )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
