from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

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


def main() -> None:
    parser = argparse.ArgumentParser(description="Build point-in-time factor panel from Financial Database v3.")
    parser.add_argument("--financial-db", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-age-days", type=int, default=550)
    args = parser.parse_args()
    financial = json.loads(args.financial_db.read_text(encoding="utf-8"))
    rows = build_factor_panel(financial, max_age_days=args.max_age_days)
    payload = {
        "schema_version": "factor-input.v1",
        "rows": rows,
        "entity_yahoo_symbols": entity_yahoo_symbols(financial),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()