#!/usr/bin/env python3
"""Run the resilience builder with recency-aware SEC XBRL tag selection."""

from __future__ import annotations

from typing import Any, Iterable

import build_semiconductor_resilience_api as legacy


REVENUE_EQUIVALENT_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)
CAPEX_EQUIVALENT_TAGS = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsForAdditionsToPropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
)


def expanded_equivalent_tags(tags: Iterable[str], *, annual: bool) -> tuple[str, ...]:
    requested = tuple(tags)
    if not annual:
        return requested
    if len(requested) == 1 and requested[0] in REVENUE_EQUIVALENT_TAGS:
        return tuple(dict.fromkeys((*requested, *REVENUE_EQUIVALENT_TAGS)))
    if requested and all(tag in CAPEX_EQUIVALENT_TAGS for tag in requested):
        return tuple(dict.fromkeys((*requested, *CAPEX_EQUIVALENT_TAGS)))
    return requested


def choose_recency_aware_tag_rows(
    facts: dict[str, Any],
    tags: Iterable[str],
    *,
    annual: bool,
) -> tuple[str | None, dict[Any, dict[str, Any]]]:
    return legacy.choose_tag_rows(facts, expanded_equivalent_tags(tags, annual=annual),
                                  annual=annual, prefer_recency=True)


def main() -> None:
    legacy.main(prefer_recency=True, expand_tags=expanded_equivalent_tags)


if __name__ == "__main__":
    main()
