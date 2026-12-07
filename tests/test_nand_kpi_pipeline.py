from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))

CORE_PATH = ROOT / "src/update_nand_kpis.py"
BUILDER_PATH = ROOT / "src/build_financial_database_with_nand.py"
LEDGER_PATH = ROOT / "data/financial_db/nand_kpi_observations.json"
FINANCIAL_JSON = ROOT / "site/public/api/v3/financial-database/index.json"
FINANCIAL_DB = ROOT / "site/public/api/v3/financial-database/financial.db"

core_spec = importlib.util.spec_from_file_location("nand_kpi_core", CORE_PATH)
core = importlib.util.module_from_spec(core_spec)
assert core_spec.loader
core_spec.loader.exec_module(core)

builder_spec = importlib.util.spec_from_file_location("nand_builder", BUILDER_PATH)
builder = importlib.util.module_from_spec(builder_spec)
assert builder_spec.loader
builder_spec.loader.exec_module(builder)


def test_micron_real_release_formats_and_pdf_page_header() -> None:
    # Minimal excerpts of the 2025-Q4 through 2026-Q4 official remarks formats.
    examples = [
        ("Q4", "declined in the mid-single-digit", "increased in the high single-digit", (-0.06, -0.04), (0.07, 0.09)),
        ("Q1", "increased in the mid- to-high-single-digit", "increased in the mid-teens", (0.04, 0.09), (0.14, 0.16)),
        ("Q2", "increased in the low-single-digit", "increased in the high-70s", (0.01, 0.03), (0.77, 0.79)),
        ("Q3", "increased in the mid-single-digit", "increased in the mid-80s", (0.04, 0.06), (0.84, 0.86)),
        ("Q4", "increased approximately 10%", "increased approximately 30%", (0.095, 0.105), (0.295, 0.305)),
    ]
    for quarter, bit_change, price_change, expected_bits, expected_price in examples:
        extra_header = " Micron Technology, Inc. Fiscal Q4 Prepared Remarks " if "declined" in bit_change else ""
        text = (
            "DRAM Fiscal Q3 DRAM revenue. Bit shipments increased in the high-70s percentage range. "
            "Prices increased in the low-60s percentage range. "
            f"NAND Fiscal {quarter} NAND revenue. Sequentially, NAND revenue increased 5%. "
            f"NAND bit shipments {bit_change}{extra_header} percentage range. "
            f"Prices {price_change} percentage range. Gross margin."
        )
        result = core.extract_micron_nand_kpis(text)
        assert (result["bit_shipments"]["value_low"], result["bit_shipments"]["value_high"]) == expected_bits
        assert (result["asp"]["value_low"], result["asp"]["value_high"]) == expected_price


def test_micron_parser_rejects_missing_nand_shipment_evidence() -> None:
    import pytest

    with pytest.raises(ValueError, match="shipment change"):
        core.extract_micron_nand_kpis(
            "DRAM Fiscal Q3 DRAM revenue. Bit shipments increased in the high-70s percentage range. "
            "NAND Fiscal Q3 NAND revenue. Prices increased in the mid-80s percentage range."
        )
