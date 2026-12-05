#!/usr/bin/env python3
"""Build and audit the primary-facts snapshot for one reported quarter."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph


logger = logging.getLogger("primary_facts_graph")
GRAPH_VERSION = "primary-facts-graph.v1"


class AuditState(TypedDict, total=False):
    snapshot: dict[str, Any]
    snapshot_hash: str
    normalized: dict[str, Any]
    audit: dict[str, Any]
    events: list[dict[str, Any]]
    status: str


def stable_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _event(state: AuditState, node: str, status: str, **fields: Any) -> list[dict[str, Any]]:
    event = {"node": node, "status": status, "event_index": len(state.get("events", [])), **fields}
    logger.info("graph_node_%s", status, extra={"node": node, **fields})
    return [*state.get("events", []), event]


def validate_snapshot(state: AuditState) -> AuditState:
    snapshot = state["snapshot"]
    required = {"schema_version", "as_of", "primary_api_generated_at", "primary_api_content_hash", "primary_period", "sources", "selection_rule"}
    errors = sorted(required - snapshot.keys())
    sources = snapshot.get("sources", [])
    if not sources:
        errors.append("sources must not be empty")
    source_required = {
        "id",
        "period_start",
        "period_end",
        "operating_cash_flow_usd",
        "capital_expenditures_usd",
        "operating_cash_flow_fact_tag",
        "capital_expenditures_fact_tag",
        "operating_cash_flow_accession",
        "capital_expenditures_accession",
        "operating_cash_flow_source_url",
        "capital_expenditures_source_url",
        "source_api_url",
        "source_kind",
    }
    ids: set[str] = set()
    periods: set[tuple[str, str]] = set()
    for index, source in enumerate(sources):
        missing = sorted(source_required - source.keys())
        if missing:
            errors.append(f"source[{index}] missing primary fields: {','.join(missing)}")
            continue
        if source["id"] in ids:
            errors.append(f"duplicate source id: {source['id']}")
        ids.add(source["id"])
        periods.add((source["period_start"], source["period_end"]))
        for key in ("operating_cash_flow_usd", "capital_expenditures_usd"):
            if isinstance(source[key], bool) or not isinstance(source[key], int):
                errors.append(f"source[{index}] {key} must be an integer USD fact")
    if len(periods) > 1:
        errors.append("sources must cover one common reported period")
    if any(source.get("operating_cash_flow_usd", 0) == 0 for source in sources):
        errors.append("operating cash flow must not be zero")
    valid = not errors
    return {
        **state,
        "snapshot_hash": stable_hash(snapshot),
        "audit": {"valid_input": valid, "errors": errors, "graph_version": GRAPH_VERSION},
        "status": "validated" if valid else "blocked",
        "events": _event(state, "validate_snapshot", "success" if valid else "blocked", errors=errors),
    }


def aggregate_cash(sources: list[dict[str, Any]]) -> dict[str, Any]:
    with TemporaryDirectory(prefix="quarterly-cash-audit-") as temp:
        work = Path(temp)
        source = work / "cash.ndjson"
        output = work / "summary.json"
        with source.open("w", encoding="utf-8") as port:
            for row in sources:
                port.write(json.dumps({
                    key: row[key] for key in (
                        "operating_cash_flow_usd", "capital_expenditures_usd",
                        "capital_expenditures_fact_tag",
                    )
                }) + "\n")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_quarterly_cash_audit",
             "--vars", json.dumps({"quarterly_cash_input": str(source), "quarterly_cash_export": str(output)})],
            cwd=Path(__file__).resolve().parents[1] / "dbt", check=True, stdout=sys.stderr,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "summary.duckdb")},
        )
        result, = json.loads(output.read_text(encoding="utf-8"))
    if result["capital_expenditures_fact_tag_count"] == 1:
        result["capital_expenditures_to_operating_cash_flow"] = str(
            Decimal(result["capital_expenditures_total_usd"])
            / Decimal(result["operating_cash_flow_total_usd"])
        )
    else:
        result.pop("capital_expenditures_total_usd")
        result.pop("residual_cash_flow_usd")
    return result


def normalize_metrics(state: AuditState) -> AuditState:
    normalized = aggregate_cash(state["snapshot"]["sources"])
    return {
        **state,
        "normalized": normalized,
        "events": _event(state, "normalize_metrics", "success", metric_count=len(normalized)),
    }

def audit_facts(state: AuditState) -> AuditState:
    normalized = state["normalized"]
    findings: list[dict[str, Any]] = []
    if normalized["capital_expenditures_fact_tag_count"] > 1:
        findings.append({
            "id": "capital_expenditure_concepts_not_comparable",
            "severity": "major",
            "status": "open",
            "detail": "capital expenditures use multiple reported XBRL concepts; no combined capex or residual is published",
        })
    verdict = "observed" if not findings else "observed_with_limits"
    return {
        **state,
        "audit": {**state["audit"], "verdict": verdict, "findings": findings},
        "status": "audited",
        "events": _event(state, "audit_facts", "success", finding_count=len(findings)),
    }


def finish(state: AuditState) -> AuditState:
    return {
        **state,
        "status": state.get("status", "blocked"),
        "events": _event(state, "finish", "success", final_status=state.get("status", "blocked")),
    }


def _route_after_validation(state: AuditState) -> str:
    return "normalize" if state["audit"]["valid_input"] else "finish"


def build_graph(checkpointer: Any = None):
    graph = StateGraph(AuditState)
    graph.add_node("validate", validate_snapshot)
    graph.add_node("normalize", normalize_metrics)
    graph.add_node("audit_node", audit_facts)
    graph.add_node("finish", finish)
    graph.set_entry_point("validate")
    graph.add_conditional_edges("validate", _route_after_validation, {"normalize": "normalize", "finish": "finish"})
    graph.add_edge("normalize", "audit_node")
    graph.add_edge("audit_node", "finish")
    graph.add_edge("finish", END)
    return graph.compile(checkpointer=checkpointer)


def run_audit(snapshot: dict[str, Any], thread_id: str = "primary-facts") -> AuditState:
    return build_graph().invoke({"snapshot": snapshot, "events": []}, {"configurable": {"thread_id": thread_id}})


def select_facts(api: dict[str, Any]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    with TemporaryDirectory(prefix="primary-facts-snapshot-") as temp:
        work = Path(temp)
        source, output = work / "primary.json", work / "selection.json"
        source.write_text(json.dumps(api, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_primary_facts_snapshot",
             "--vars", json.dumps({"primary_snapshot_input": str(source),
                                   "primary_snapshot_export": str(output)})],
            cwd=Path(__file__).resolve().parents[1] / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "snapshot.duckdb")},
        )
        rows = json.loads(output.read_text(encoding="utf-8"))
    periods = [row["record"] for row in rows if row["kind"] == "period"]
    if not periods:
        raise SystemExit("no common reported quarter")
    if len(periods) != 1:
        raise SystemExit(f"ambiguous common quarters: {[(r['start'], r['end']) for r in periods]}")
    sources = [row["record"] for row in rows if row["kind"] == "source"]
    if not sources:
        raise SystemExit("no primary facts selected")
    return periods[0], sources


def write_audit(snapshot: dict[str, Any], destination: Path) -> None:
    result = run_audit(snapshot)
    if result["status"] == "blocked" or not result["audit"].get("valid_input"):
        raise SystemExit("quant audit blocked: " + "; ".join(result["audit"].get("errors", [])))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", type=Path, default=Path("site/public/api/v1/index.json"))
    parser.add_argument("--output", type=Path, default=Path("data/quant_audit/semiconductor_latest.json"))
    parser.add_argument("--snapshot", type=Path, help="Audit a saved snapshot without rebuilding it")
    parser.add_argument("--audit-output", type=Path)
    args = parser.parse_args()
    if args.audit_output:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.snapshot:
        if args.audit_output is None:
            parser.error("--snapshot requires --audit-output")
        write_audit(json.loads(args.snapshot.read_text(encoding="utf-8")), args.audit_output)
        return

    api = json.loads(args.api.read_text(encoding="utf-8"))
    period, sources = select_facts(api)

    snapshot = {
        "schema_version": "primary-facts-snapshot.v1",
        "as_of": datetime.now(timezone.utc).isoformat(),
        "primary_api_generated_at": api["generated_at"],
        "primary_api_content_hash": api["content_hash"],
        "primary_period": period,
        "sources": sources,
        "selection_rule": "one unique largest cohort of public companies with exact quarterly primary facts; ambiguous cohorts stop the build",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    if args.audit_output:
        write_audit(snapshot, args.audit_output)
    print(f"facts_snapshot_sources={len(sources)} period={period['start']}..{period['end']}")


if __name__ == "__main__":
    main()
