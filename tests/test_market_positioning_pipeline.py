from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from update_market_positioning import (  # noqa: E402
    build_derived_observations,
    calculate_market_positioning,
    parse_jquants_margin_interest,
    parse_kofia_credit_balance,
    parse_kofia_market_funds,
    parse_sia_monthly_sales,
)

FETCHED_AT = "2026-08-06T03:00:00+00:00"


def _kofia_payload(items):
    return {
        "response": {
            "header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
            "body": {"items": {"item": items}},
        }
    }


def test_jquants_margin_ratio_uses_buy_divided_by_sell():
    observations = parse_jquants_margin_interest(
        [
            {
                "Date": "2026-07-31",
                "Code": "285A0",
                "IssType": "2",
                "LongVol": 12_321_600,
                "ShrtVol": 544_600,
                "LongNegVol": 0,
                "LongStdVol": 12_321_600,
                "ShrtNegVol": 0,
                "ShrtStdVol": 544_600,
            }
        ],
        source_url="https://api.jquants.com/v2/markets/margin-interest",
        fetched_at=FETCHED_AT,
    )
    derived = build_derived_observations(observations, fetched_at=FETCHED_AT)
    ratio = next(
        item for item in derived if item["metric"] == "margin_buy_to_sell_ratio"
    )
    assert ratio["entity"] == "JPX:285A"
    assert round(ratio["value"], 2) == 22.63


def test_derived_korea_credit_ratio_and_drawdown_are_point_in_time():
    rows = []
    for day, credit, deposits in (
        ("2026-01-01", 100, 200),
        ("2026-01-02", 120, 240),
        ("2026-01-03", 90, 180),
    ):
        rows.extend(
            [
                {
                    "source_id": "credit",
                    "entity": "KR:equity_market",
                    "metric": "credit_financing_total_won",
                    "observed_date": day,
                    "value": credit,
                },
                {
                    "source_id": "deposit",
                    "entity": "KR:equity_market",
                    "metric": "investor_deposits_won",
                    "observed_date": day,
                    "value": deposits,
                },
            ]
        )
    derived = build_derived_observations(rows, fetched_at=FETCHED_AT)
    ratios = [
        item
        for item in derived
        if item["metric"] == "credit_to_investor_deposits_ratio"
    ]
    drawdowns = [
        item
        for item in derived
        if item["metric"] == "credit_drawdown_from_60_observation_peak_pct"
    ]
    assert [item["value"] for item in ratios] == [0.5, 0.5, 0.5]
    assert drawdowns[-1]["value"] == 25.0
