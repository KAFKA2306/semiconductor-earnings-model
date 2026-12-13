from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))

CORE_PATH = ROOT / "src/update_nand_kpis.py"
LEDGER_PATH = ROOT / "data/financial_db/nand_kpi_observations.json"
FINANCIAL_JSON = ROOT / "site/public/api/v3/financial-database/index.json"
FINANCIAL_DB = ROOT / "site/public/api/v3/financial-database/financial.db"

core_spec = importlib.util.spec_from_file_location("nand_kpi_core", CORE_PATH)
core = importlib.util.module_from_spec(core_spec)
assert core_spec.loader
core_spec.loader.exec_module(core)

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


def test_kioxia_presentation_highlights_and_sandisk_sec_yoy() -> None:
    kioxia_q2_fy26 = (
        "Three Months Ended September 30, 2026 Results Bit Growth5 （QoQ） Low-teens % increase "
        "ASP4 （QoQ） Mid 20% increase Low 30% increase on Like-for-Like basis"
    )
    kioxia_res = core.extract_kioxia_nand_kpis(kioxia_q2_fy26)
    assert (kioxia_res["bit_shipments"]["value_low"], kioxia_res["bit_shipments"]["value_high"]) == (0.11, 0.13)
    assert (kioxia_res["asp"]["value_low"], kioxia_res["asp"]["value_high"]) == (0.24, 0.26)

    kioxia_q4_fy25 = (
        "Three Months Ended March 31, 2026 Results Bit Growth5 （QoQ） Around 10% decrease "
        "ASP4 （QoQ） More than doubled Like-for-Like and Blended ASPs broadly aligned"
    )
    kioxia_q4 = core.extract_kioxia_nand_kpis(kioxia_q4_fy25)
    assert (kioxia_q4["bit_shipments"]["value_low"], kioxia_q4["bit_shipments"]["value_high"]) == (-0.105, -0.095)
    assert "asp" not in kioxia_q4

    sandisk_q3 = (
        "Net revenue increased 248% in the three months ended April 3, 2026, "
        "primarily due to a 248% increase in average selling prices (\"ASP\") per gigabyte. "
        "The exabytes sold remained flat from the comparable period in the prior year."
    )
    sndk = core.extract_sandisk_sec_nand_yoy(sandisk_q3)
    assert (sndk["asp_yoy"]["value_low"], sndk["asp_yoy"]["value_high"]) == (2.48, 2.48)
    assert (sndk["bit_shipments_yoy"]["value_low"], sndk["bit_shipments_yoy"]["value_high"]) == (0.0, 0.0)
