from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from src.infrastructure_ledger import load_json, load_jsonl, write_json

ROOT = Path(__file__).resolve().parents[1]

GENERATED_TABS = (
    "Company_Master", "Annual_Financials", "CapEx_Projects", "Facilities",
    "Orders_Backlog", "Customer_Commitments", "Project_Lifecycle",
    "Project_Economics", "Decision_Evidence", "Sources", "Coverage",
)


def build_projection(root: Path = ROOT) -> dict[str, list[list[Any]]]:
    sources = {
        "entities": (load_json(root / "data/registry/entities.json", {}) or {}).get("entities", []),
        **{name: load_jsonl(root / f"data/canonical/{name}.jsonl") for name in (
            "facts", "capex_projects", "facilities", "orders_backlog",
            "customer_commitments", "events",
        )},
        "economics": (load_json(root / "data/derived/project_economics.json", {}) or {}).get("projects", []),
        "decision": (load_json(root / "data/derived/decision_evidence.json", {}) or {}).get("rows", []),
    }
    with TemporaryDirectory(prefix="google-sheets-") as temp:
        work = Path(temp)
        source, output = work / "sources.ndjson", work / "sheets.json"
        with source.open("w", encoding="utf-8") as port:
            for dataset, rows in sources.items():
                for ordinal, record in enumerate(rows):
                    port.write(json.dumps({
                        "dataset": dataset, "ordinal": ordinal, "record": record,
                    }, ensure_ascii=False) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_google_sheets_projection",
             "--vars", json.dumps({"google_sheets_input": str(source), "google_sheets_export": str(output)})],
            cwd=ROOT / "dbt", check=True, stdout=sys.stderr,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "sheets.duckdb"),
                 "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
        )
        sheets = json.loads(output.read_text(encoding="utf-8"))

    for sheet in sheets:
        for cells in sheet["rows"][1:] if sheet["json_text_positions"] else ():
            for position in sheet["json_text_positions"]:
                cells[position] = json.dumps(cells[position], ensure_ascii=False, sort_keys=True)
    return {sheet["tab"]: sheet["rows"] for sheet in sheets}


def _google_json(url: str, token: str, *, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Google Sheets API failed: HTTP {exc.code}: {detail[:1000]}") from exc
    return json.loads(body.decode("utf-8")) if body else {}


def apply_projection(spreadsheet_id: str, projection: dict[str, list[list[Any]]], token: str) -> dict[str, Any]:
    """Replace generated view tabs from canonical data using Google Sheets API v4."""
    sid = urllib.parse.quote(spreadsheet_id, safe="")
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{sid}"
    metadata = _google_json(base + "?fields=sheets.properties.title", token)
    existing = {
        str(sheet.get("properties", {}).get("title"))
        for sheet in metadata.get("sheets", [])
        if sheet.get("properties", {}).get("title")
    }
    missing = [name for name in GENERATED_TABS if name not in existing]
    if missing:
        _google_json(
            base + ":batchUpdate",
            token,
            method="POST",
            payload={"requests": [{"addSheet": {"properties": {"title": name}}} for name in missing]},
        )

    ranges = [f"{name}!A:ZZ" for name in GENERATED_TABS]
    _google_json(base + "/values:batchClear", token, method="POST", payload={"ranges": ranges})

    data = [
        {
            "range": f"{name}!A1",
            "majorDimension": "ROWS",
            "values": projection.get(name, [[]]),
        }
        for name in GENERATED_TABS
    ]
    result = _google_json(
        base + "/values:batchUpdate",
        token,
        method="POST",
        payload={"valueInputOption": "RAW", "includeValuesInResponse": False, "data": data},
    )
    return {
        "spreadsheet_id": spreadsheet_id,
        "tabs_created": missing,
        "tabs_written": list(GENERATED_TABS),
        "updated_cells": result.get("totalUpdatedCells", 0),
        "updated_rows": result.get("totalUpdatedRows", 0),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Google Sheets views from the canonical infrastructure ledger.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output-json", type=Path, default=Path("data/derived/google_sheets_projection.json"))
    parser.add_argument("--spreadsheet-id", help="Target spreadsheet for --apply. The canonical ledger remains the source of truth.")
    parser.add_argument("--apply", action="store_true", help="Replace generated tabs in the target Google Sheet.")
    parser.add_argument("--access-token-env", default="GOOGLE_OAUTH_ACCESS_TOKEN")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    if args.apply and not args.spreadsheet_id:
        parser.error("--spreadsheet-id is required with --apply")

    projection = build_projection(args.root)
    summary: dict[str, Any] = {name: max(len(rows) - 1, 0) for name, rows in projection.items()}
    if not args.dry_run:
        write_json(args.output_json, {"schema_version": "google-sheets-projection.v1", "tabs": projection})

    if args.apply:
        token = os.getenv(args.access_token_env) or os.getenv("GOOGLE_SHEETS_BEARER_TOKEN")
        if not token:
            raise SystemExit(
                f"Missing OAuth token. Set {args.access_token_env} or GOOGLE_SHEETS_BEARER_TOKEN with Sheets write scope."
            )
        summary["apply"] = apply_projection(args.spreadsheet_id, projection, token)

    print(json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
