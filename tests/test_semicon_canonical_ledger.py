from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

from src.io.api import build_project_analysis
from src.io.api import GENERATED_TABS, aggregate_cash, apply_projection, build_projection
from src.ingest_google_sheets import build_import, main as import_sheets, persist_import
from src.infrastructure_ledger import DERIVED_METRICS, dedupe_or_conflict, load_json, write_json
from src.validate_canonical import validate, validate_round_trip, validate_source_round_trip


def empty_root(tmp_path: Path) -> Path:
    write_json(tmp_path / "data/primary/entities.json", {"entities": []})
    return tmp_path


def snapshot() -> dict:
    return {
        "schema_version": "google-sheets-raw.v1",
        "spreadsheet_id": "test-sheet",
        "source_name": "google_sheets",
        "imported_at": "2026-09-22T00:00:00Z",
        "source_sha256": "abc123",
        "sheets": [
            {"name": "Company_Master", "rows": [
                ["entity_id", "company_name", "ticker", "country", "currency"],
                ["US:AAA", "AAA Corp", "AAA", "US", "USD"],
            ]},
            {"name": "Annual_Financials", "rows": [
                ["entity_id", "period_start", "period_end", "fiscal_year", "period_type", "currency", "revenue_mm", "capex_mm", "free_cash_flow_mm", "source_url", "source_doc_id", "native_concept"],
                ["US:AAA", "2025-01-01", "2025-12-31", "FY2025", "FY", "USD", 1000, 0, 120, "https://www.sec.gov/example", "0001", "Revenue"],
                ["US:AAA", "2024-01-01", "2024-12-31", "FY2024", "FY", "USD", 900, None, 100, "https://www.sec.gov/example2", "0002", "Revenue"],
            ]},
            {"name": "CapEx_Projects", "rows": [
                ["project_id", "event_id", "event_type", "entity_id", "project_name", "announcement_date", "capex_plan_low", "capex_plan_high", "currency", "capacity_before", "capacity_after", "capacity_unit", "status", "source_url", "source_doc_id"],
                ["P1", "E1", "capacity_expansion", "US:AAA", "Fab A", "2026-01-01", 100, 120, "USD", 1, 2, "x", "announced", "https://example.com/ir", "ir-1"],
            ]},
            {"name": "Facilities", "rows": [
                ["facility_id", "entity_id", "facility_name", "country", "fiscal_year", "source_url", "source_doc_id"],
                ["F1", "US:AAA", "Fab A", "US", "FY2025", "https://example.com/10k", "10k-1"],
            ]},
            {"name": "Orders_Backlog", "rows": [
                ["record_id", "entity_id", "fiscal_year", "segment", "orders_received", "order_backlog", "currency", "source_url", "source_doc_id"],
                ["B1", "US:AAA", "FY2025", "semiconductor", 50, 70, "USD", "https://example.com/10k", "10k-1"],
            ]},
            {"name": "Customer_Commitments", "rows": [
                ["commitment_id", "entity_id", "customer_name", "commitment_type", "amount", "period_start", "period_end", "source_url", "source_doc_id"],
                ["C1", "US:AAA", "Customer X", "long_term_agreement", 20, "2026-01-01", "2028-12-31", "https://example.com/lta", "lta-1"],
            ]},
            {"name": "Economics_Model", "rows": [["entity_id", "required_revenue"], ["US:AAA", 137]]},
        ],
    }


def test_null_is_not_zero_and_derived_does_not_enter_canonical(tmp_path: Path):
    root = empty_root(tmp_path)
    report, payload = build_import(snapshot(), root=root)
    facts = payload["facts"]
    assert report["invalid_rows"] == 0
    assert any(f["metric"] == "capex" and f["value"] == 0 for f in facts)
    assert not any(f["metric"] == "capex" and f["period_end"] == "2024-12-31" for f in facts)
    assert not any(f["metric"] in DERIVED_METRICS for f in facts)
    assert report["sheet_classification"][-1] == {
        "sheet_name": "Economics_Model", "classification": "derived", "rows_read": 1,
    }


def test_import_preserves_registry_research_universe(tmp_path: Path):
    root = empty_root(tmp_path)
    universe = {
        "id": "semiconductor-research-50",
        "selection_status": "research_scope_not_index_membership",
        "value_chain_stages": [{"id": "gpu_asic", "definition": "Compute silicon"}],
        "members": [{
            "entity_id": "US:AAA",
            "value_chain_stage": "gpu_asic",
            "classification_basis": "dominant_business_function_for_analysis_not_sec_financial_fact",
        }],
    }
    write_json(root / "data/registry/entities.json", {
        "schema_version": "semiconductor-entity-registry.v2",
        "source_policy": "existing policy",
        "entities": [{
            "entity_id": "US:AAA",
            "id": "US:AAA",
            "ticker": "AAA",
            "provenance": [{"import_source": "sec_edgar", "source_url": "https://www.sec.gov/example"}],
        }],
        "research_universes": [universe],
    })

    source = snapshot()
    _, payload = build_import(source, root=root)
    persist_import(source, payload, root=root)

    persisted = load_json(root / "data/registry/entities.json", {})
    assert persisted["research_universes"] == [universe]
    entity = next(item for item in persisted["entities"] if item["entity_id"] == "US:AAA")
    assert {item["import_source"] for item in entity["provenance"]} == {"sec_edgar", "google_sheets"}


def test_explicit_financial_metric_does_not_read_wide_columns(tmp_path: Path):
    source = snapshot()
    source["sheets"] = [{"name": "Financials", "rows": [
        ["entity_id", "metric", "value", "capex_mm", "currency", "period_start", "period_end",
         "fiscal_year", "source_url", "source_doc_id", "native_concept"],
        ["US:AAA", "Net Sales", 12, 45, "USD", "2025-01-01", "2025-12-31",
         2025, "https://example.com/ir", "ir-1", "Revenue"],
    ]}]
    report, payload = build_import(source, root=empty_root(tmp_path))
    fact, = payload["facts"]
    assert report["invalid_rows"] == 0
    assert (fact["metric"], fact["value"], fact["unit"]) == ("revenue", 12, "USD")


def test_missing_event_id_preserves_project_and_replays_without_duplication(tmp_path: Path):
    root = empty_root(tmp_path)
    source = snapshot()
    project_sheet = next(sheet for sheet in source["sheets"] if sheet["name"] == "CapEx_Projects")
    project_sheet["rows"][1][1] = None
    report, payload = build_import(source, root=root)
    event, = payload["events"]
    project, = payload["projects"]
    assert report["invalid_rows"] == 0
    assert event["event_id"].startswith("event:")
    assert project["event_id"] == event["event_id"]
    assert project["project_id"] == "P1"
    persist_import(source, payload, root=root)
    report, replay = build_import(source, root=root)
    assert report["conflicts"] == 0 and report["invalid_rows"] == 0
    assert replay["events"] == payload["events"]


def test_capex_projection_preserves_aliases_nulls_exact_amounts_and_event_id(tmp_path: Path):
    source = snapshot()
    source["sheets"] = [{"name": "CapEx_Events", "rows": [
        ["entity_id", "event_type", "announced_date", "target_date", "business_or_process",
         "amount_low_local_mm", "capex_plan_low", "amount_high_local_mm", "currency",
         "capex_actual", "capacity_current", "capacity_target", "planned_start",
         "management_rationale", "status", "source_url"],
        ["US:AAA", "production_start", " 2026/4/5 ", "2027/2/3", "Memory",
         None, "1,234.00", "2.5e3", "USD", "0", "9007199254740993", ".5", "FY2028",
         "Original evidence", None, "https://example.com/ir"],
        ["US:AAA", "annual capex guidance", None, None, "Other",
         "not disclosed", "99", None, "USD", None, None, None, None, None, None, None],
    ]}]
    report, payload = build_import(source, root=empty_root(tmp_path))
    assert report["invalid_rows"] == 0
    events_by_name = {r["project_name"]: r for r in payload["events"]}
    memory = events_by_name["Memory"]
    assert memory["event_id"] == "event:" + sha256(b'["US:AAA","production_start",null,null,2,"CapEx_Events"]').hexdigest()[:24]
    assert (memory["announcement_date"], memory["period_end"], memory["status"]) == (
        "2026-04-05", "2027-02-03", "imported_unverified",
    )
    assert memory["evidence_text"] == "Original evidence"
    projects_by_event = {p["event_id"]: p for p in payload["projects"]}
    project = projects_by_event[memory["event_id"]]
    assert project["project_id"] == memory["event_id"].replace("event:", "project:")
    assert project["source_doc_id"] == memory["source_doc_id"]
    assert project["provenance"] == memory["provenance"]
    assert project["capex_plan"] == {"low": 1234, "high": 2500, "currency": "USD", "scale": "million"}
    assert (project["capex_actual"], project["capacity_before"], project["capacity_after"]) == (0, 9007199254740993, 0.5)
    assert (project["planned_start"], project["production_start"]) == ("FY2028", "2027-02-03")
    assert projects_by_event[events_by_name["Other"]["event_id"]]["capex_plan"] is None


def test_facility_and_commitment_projection_distinguishes_missing_from_no_disclosure(tmp_path: Path):
    source = snapshot()
    source["sheets"] = [
        {"name": "Facilities", "rows": [
            ["entity_id", "facility", "location", "fiscal_year", "book_value_total", "workers", "source_url"],
            ["US:AAA", "Fab C", "Texas", "FY2027 forecast", "9,007,199,254,740,993", None, "https://example.com/ir"],
            ["US:AAA", None, "Texas", 2027, 1, 0, None],
        ]},
        {"name": "Main_Customers", "rows": [
            ["entity_id", "main_customer", "status", "term_start", "term_end", "revenue_mm", "minimum_volume"],
            ["US:AAA", "Buyer", "contracted", "2026/1/2", "2027/2/3", 0, "1e3"],
            ["US:AAA", None, "No >=10% customers", None, None, None, None],
        ]},
        {"name": "Demand_Commitments", "rows": [
            ["entity_id", "customer", "status", "source_note", "amount_local_mm"],
            ["US:AAA", "Named customer", None, "no data yet", "not disclosed"],
            ["US:AAA", None, "unknown", "missing label", None],
        ]},
    ]
    report, payload = build_import(source, root=empty_root(tmp_path))
    assert report["invalid_rows"] == 2
    facility, = payload["facilities"]
    assert facility["facility_name"] == "Fab C"
    assert facility["facility_id"] == "facility:" + sha256(b'["US:AAA","Fab C","Texas"]').hexdigest()[:24]
    assert (facility["book_value_total"], facility["fiscal_year"], facility["employees"]) == (9007199254740993, 2027, None)
    customers = {c["customer_name"]: c for c in payload["commitments"]}
    buyer = customers["Buyer"]
    assert buyer["commitment_id"] == "commitment:" + sha256(b'["US:AAA","Buyer","major_customer",null,null]').hexdigest()[:24]
    assert buyer["commitment_type"] == "major_customer"
    assert (buyer["period_start"], buyer["period_end"]) == ("2026-01-02", "2027-02-03")
    assert (buyer["amount"], buyer["volume"], buyer["contract_status"]) == (0, 1000, "contracted")
    unknown = customers["Named customer"]
    assert unknown["commitment_type"] == "customer_relationship" and unknown["amount"] is None


def test_backlog_projection_keeps_no_disclosure_zero_and_legacy_identity_separate(tmp_path: Path):
    source = snapshot()
    source["sheets"] = [{"name": "Orders_Backlog", "rows": [
        ["entity_id", "period", "segment", "orders", "backlog", "metric", "value", "null_reason",
         "order_activity", "new_orders_gross", "source_url", "status"],
        ["JP:8035", "2026-Q3", "nand", None, None, "new_orders", None, "not_disclosed",
         "production_order_received", None, "https://example.com/ir", "reported"],
        ["JP:8035", "2026-Q3", None, 0, None, None, None, None, None, None, None, None],
        ["JP:8035", "2026-Q3", "legacy", None, None, None, None, None, None, None, None, None],
        ["JP:8035", None, "unknown_year", None, None, None, None, None, None, None, None, None],
    ]}]
    report, payload = build_import(source, root=empty_root(tmp_path))
    assert report["invalid_rows"] == 1
    got = {row["segment"]: row for row in payload["backlog"]}
    assert set(got) == {"nand", "total"}
    assert got["nand"]["null_reason"] == "not_disclosed"
    assert got["nand"]["order_activity"] == "production_order_received"
    assert got["nand"]["value"] is None and got["nand"]["new_orders_gross"] is None
    assert got["nand"]["quality_flag"] == "reported"
    assert got["total"]["orders_received"] == 0 and "metric" not in got["total"]
    assert got["total"]["record_id"] == "backlog:" + sha256(b'["JP:8035",2026,null]').hexdigest()[:24]


def test_capacity_projection_yields_point_facts_and_only_physical_increases(tmp_path: Path):
    source = snapshot()
    source["sheets"] = [{"name": "Capacity_Metrics", "rows": [
        ["entity_id", "as_of_date", "target_date", "metric", "business_or_process", "site",
         "unit", "current_value", "target_value", "utilization_pct", "yield_pct", "source_url"],
        ["JP:8035", "2026/4/9", "FY2029", "wafer_output", "NAND", "fab", "wafers",
         "9007199254740993", "9007199254740994", 0, None, "https://example.com/ir"],
        ["JP:8035", "2026-04-09", "FY2029", "Yield", "NAND", "fab", "%", 20, 40, None, 20,
         "https://example.com/ir"],
        ["JP:8035", "2026-04-09", "FY2029", "inspection", None, None, "equipment",
         21, 20, None, None, "https://example.com/ir"],
        ["JP:8035", "2026-04-09", "FY2030", "new plant", None, None, "wafers",
         None, 40, None, None, "https://example.com/ir"],
    ]}]
    report, payload = build_import(source, root=empty_root(tmp_path))
    assert report["invalid_rows"] == 0
    projects = {row["capacity_metric"]: row for row in payload["projects"]}
    assert set(projects) == {"wafer_output", "new plant"}
    assert projects["new plant"]["capacity_before"] is None and projects["new plant"]["capacity_change"] is None
    project = projects["wafer_output"]
    assert (project["capacity_before"], project["capacity_after"], project["capacity_change"]) == (9007199254740993, 9007199254740994, 1)
    assert project["period_start"] == "2026-04-09" and project["period_end"] == "FY2029"
    assert project["project_id"] == "capacity:" + sha256(b'["JP:8035","NAND","fab","wafer_output","2026-04-09","FY2029"]').hexdigest()[:24]
    assert any(row["metric"] == "utilization" and row["value"] == 0 for row in payload["facts"])
    assert any(row["metric"] == "yield" and row["value"] == 20 for row in payload["facts"])


def test_quarterly_cash_ratio_retains_the_public_decimal_string():
    compatible = [
        {"operating_cash_flow_usd": 2, "capital_expenditures_usd": 1, "capital_expenditures_fact_tag": "capex"},
        {"operating_cash_flow_usd": 1, "capital_expenditures_usd": 0, "capital_expenditures_fact_tag": "capex"},
    ]
    result, audit = aggregate_cash(compatible)
    assert result["capital_expenditures_to_operating_cash_flow"] == "0.3333333333333333333333333333"
    assert result["operating_cash_flow_total_usd"] == 3
    assert result["residual_cash_flow_usd"] == 2
    assert audit["verdict"] == "observed"
    incompatible = [compatible[0], {**compatible[1], "capital_expenditures_fact_tag": "different"}]
    result, audit = aggregate_cash(incompatible)
    assert audit["verdict"] == "observed_with_limits"
    assert "capital_expenditures_to_operating_cash_flow" not in result
    assert "capital_expenditures_total_usd" not in result
    assert "residual_cash_flow_usd" not in result


def test_duplicate_adds_provenance_but_conflict_stops():
    base = {
        "fact_id": "f1", "entity_id": "US:AAA", "metric": "revenue", "value": 100, "unit": "USD_million",
        "period_start": "2025-01-01", "period_end": "2025-12-31", "native_concept": "Revenue",
        "source_system": "sec_edgar", "provenance": [{"import_source": "sec_edgar"}],
    }
    same = {**base, "source_system": "google_sheets", "provenance": [{"import_source": "google_sheets"}]}
    merged, dupes, conflicts = dedupe_or_conflict("fact", [base], [same])
    assert dupes == 1 and not conflicts and len(merged[0]["provenance"]) == 2
    _, _, conflicts = dedupe_or_conflict("fact", [base], [{**same, "value": 101}])
    assert len(conflicts) == 1 and "existing_priority=1" in conflicts[0].reason

    first = {"doc_id": "brief", "source_url": "https://example.com/brief.pdf#page=11", "source_locator": "table"}
    second = {"doc_id": "script", "source_url": "https://example.com/script.pdf#page=11", "source_locator": "transcript"}
    existing = {"record_id": "b1", "provenance": [first, second]}
    replay = {**existing, "provenance": [first]}
    merged, dupes, conflicts = dedupe_or_conflict("backlog", [existing], [replay])
    assert dupes == 1 and not conflicts and merged == [existing]


def test_sheets_replay_preserves_first_native_archive(tmp_path: Path):
    orig = tmp_path / "original.xlsx"
    replay = tmp_path / "repacked.xlsx"
    changed = tmp_path / "changed.xlsx"
    workbook = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="README" r:id="rId1"/></sheets></workbook>'
    )
    relationships = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
    )
    for path, comment, cell_value in [(orig, b"original", 1), (replay, b"repacked", 1), (changed, b"repacked", 2)]:
        with ZipFile(path, "w") as archive:
            archive.comment = comment
            archive.writestr("xl/workbook.xml", workbook)
            archive.writestr("xl/_rels/workbook.xml.rels", relationships)
            archive.writestr("xl/worksheets/sheet1.xml", (
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData><row><c r="A1"><v>{cell_value}</v></c></row></sheetData></worksheet>'
            ))
    args = ["--root", str(tmp_path), "--spreadsheet-id", "test-sheet", "--xlsx"]
    archive_root = tmp_path / "data/raw/google_sheets_import/test-sheet"
    registry = tmp_path / "data/registry/entities.json"
    scope = [{"id": "semiconductor-research-50", "members": [{"entity_id": "US:AAA"}]}]
    write_json(registry, {"entities": [{"entity_id": "US:AAA"}], "research_universes": scope})
    assert import_sheets([*args, str(orig)]) == 0
    assert load_json(registry)["research_universes"] == scope
    manifest, = archive_root.glob("*/source_manifest.json")
    archive = manifest.with_name("source.xlsx")
    original_manifest = manifest.read_bytes()
    assert sha256(orig.read_bytes()).digest() != sha256(replay.read_bytes()).digest()

    assert import_sheets([*args, str(replay)]) == 0
    assert load_json(registry)["research_universes"] == scope
    assert manifest.read_bytes() == original_manifest
    assert archive.read_bytes() == orig.read_bytes()
    assert len(list(archive_root.iterdir())) == 1

    archive.write_bytes(b"corrupted")
    assert import_sheets([*args, str(orig)]) == 4
    assert archive.read_bytes() == b"corrupted"
    archive.unlink()
    assert import_sheets([*args, str(orig)]) == 4
    assert not archive.exists()

    archive.write_bytes(orig.read_bytes())
    assert import_sheets([*args, str(changed)]) == 0
    other, = [p for p in archive_root.glob("*/source.xlsx") if p != archive]
    assert other.read_bytes() == changed.read_bytes()
    assert archive.read_bytes() == orig.read_bytes()
    assert manifest.read_bytes() == original_manifest


def test_round_trip_and_validation(tmp_path: Path):
    root = empty_root(tmp_path)
    report, payload = build_import(snapshot(), root=root)
    assert report["conflicts"] == 0 and report["invalid_rows"] == 0
    facility_source, = payload["facilities"][0]["provenance"]
    assert (facility_source["sheet_name"], facility_source["source_row"]) == ("Facilities", 2)
    persist_import(snapshot(), payload, root=root)
    build_project_analysis(root)
    projection = build_projection(root)
    assert {"Company_Master", "Annual_Financials", "CapEx_Projects", "Facilities", "Orders_Backlog", "Customer_Commitments"}.issubset(projection)
    result = validate(root)
    assert result["status"] == "PASS", result
    round_trip = validate_round_trip(root)
    assert round_trip["status"] == "PASS", round_trip
