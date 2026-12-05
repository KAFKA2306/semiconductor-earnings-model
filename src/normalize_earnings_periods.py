from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LEDGER_DIR = ROOT / "data" / "earnings_ledger"
EVENTS_PATH = LEDGER_DIR / "events.ndjson"
OUTPUT_PATH = LEDGER_DIR / "period_normalization_latest.json"
ELIGIBLE_SEC_FORMS = {"10-K", "10-Q"}


def load_ndjson(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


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


def checked_candidate(row: dict[str, Any]) -> dict[str, Any] | None:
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


def normalized_rows(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not candidates:
        return []
    with TemporaryDirectory(prefix="earnings-periods-") as temp:
        work = Path(temp)
        source, output = work / "events.ndjson", work / "periods.json"
        source.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in candidates), encoding="utf-8")
        run = subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "int_earnings_ledger_reporting_periods",
             "--vars", json.dumps({"earnings_reporting_periods_input": str(source),
                                   "earnings_reporting_periods_export": str(output)})],
            cwd=ROOT / "dbt", text=True, capture_output=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "periods.duckdb")},
        )
        if run.returncode:
            raise RuntimeError(f"dbt reporting period transformation failed:\n{run.stdout}{run.stderr}")
        return json.loads(output.read_text(encoding="utf-8"))


def normalize_period(row: dict[str, Any]) -> dict[str, Any] | None:
    candidate = checked_candidate(row)
    if candidate is None:
        return None
    result = normalized_rows([{"ordinal": 0, "event_key": str(candidate["event_id"] or "single"), "record": candidate}])
    return result[0]["record"]


def audit(events: list[dict[str, Any]]) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    guarded_issues: list[tuple[int, dict[str, Any]]] = []
    for ordinal, row in enumerate(events):
        try:
            item = checked_candidate(row)
        except ValueError as exc:
            guarded_issues.append((ordinal, {"code": "INVALID_PRIMARY_PERIOD", "event_id": row.get("event_id"),
                                             "detail": str(exc)}))
            continue
        if item is not None:
            candidates.append({"ordinal": ordinal, "record": item, "event_key": str(item["event_id"] or "")})

    rows = normalized_rows(candidates)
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


def main() -> int:
    result = audit(load_ndjson(EVENTS_PATH))
    OUTPUT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
