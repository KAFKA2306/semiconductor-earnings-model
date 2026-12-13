# Python and dbt responsibility inventory

## Current source of truth

This report is reconciled to `origin/main` at `d3a34a8dee6c9ba89a4af5545f1c26e19357f255`. The canonical transformation project is `dbt/`; the obsolete `analytics/dbt/` migration paths and the former 2026-08 worktree baseline do not describe current main. `data/earnings_ledger/` and the registries under `data/` remain source and identity records; dbt does not replace their acquisition or acceptance boundaries.

## Calculation placement

| Workstream | Current dbt transformation | Python responsibility retained |
|---|---|---|
| Verified SEC revenue | `stg_earnings_ledger__verified_revenue_actuals`, `mart_verified_revenue_actuals`, `mart_company_revenue_latest` | SEC retrieval, filing/source identity, request policy, ledger acceptance, JSON/API serialization |
| Financial statements and observations | `mart_company_financial_statements`, `int_financial_observations`, `mart_financial_database_latest` | Input parsing, canonical row IDs and provenance, validation, JSON/SQLite/API output |
| Semiconductor research comparison | `mart_semiconductor_research_comparison`, `mart_semiconductor_resilience`, `mart_semiconductor_profit_quarters` | SEC Company Facts retrieval, input assembly, API projection, hashes, serialization |
| Issue #336 coverage | `mart_semiconductor_company_research_coverage`, `mart_semiconductor_product_demand_inputs`, `mart_semiconductor_2031_scenarios`, `mart_semiconductor_value_chain_stage_coverage`, `mart_semiconductor_index_metadata` | Public-source acquisition and validation; the dbt layer preserves typed nulls and provenance states |
| Capital projects and equipment orders | `int_capex_projects_with_evidence`, `mart_capex_projects`, `mart_capex_project_analysis`, `mart_equipment_orders`, `mart_capex_company_coverage` | Source extraction, evidence acceptance and canonical ledger updates |
| AI infrastructure | `mart_ai_infrastructure_observations`, `mart_ai_infrastructure_sec_cash_ppe`, `mart_ai_investment_bridge` | SEC/IR retrieval, source and quality checks, API projection |
| NAND operating indicators | `int_nand_kpi_changes`, `mart_nand_collection_freshness`, financial database projection | IR/PDF parsing, source context, unit/period preservation, collection state |
| Kioxia annual analysis | `mart_kioxia_annual_financial_analysis` | Allowlisted EDINET DB projection retrieval and provenance preservation |
| Factor research | `mart_factor_inputs_point_in_time`, `int_factor_forward_returns`, `mart_factor_lab_statistics` | Input validation, market/source acquisition, audit and serialized output |

The dbt models own repeatable relational selection, joins, aggregations, formulas and quality tests. Python remains responsible for network and file boundaries, source-specific parsing, cryptographic/source audits, error handling, stateful workflows and output contracts. API, site, and Sheets adapters do not independently recalculate Gold values.

## Issue #336 public-data boundary

The 50-company scope in `data/registry/entities.json` is a research universe, not an official index roster. The new coverage mart left-joins verified SEC annual revenue facts and retains every scoped issuer. Product demand and 2031 scenario rows expose typed fields, source metadata, and explicit pending states; unavailable values stay null. Company-level results, SOX metadata, value-chain classifications, and any future index-weighted aggregate have separate meanings. The public marts do not ingest J-Quants, KOFIA, Swoopr, Zacks, iShares, unverified Nasdaq constituent fields, private analysis, or unverified SOX weights.

## Reconciliation notes

This replaces the preserved draft inventory, which referred to an older SHA, a stale `analytics/dbt/` tree, non-current model names, and unsupported verification claims. No stale Python calculation claim or duplicate migration model was carried forward. Source-specific redistribution rights remain a gate: only primary sources already accepted under repository policy and explicitly allowlisted projections may feed public outputs.

## Validation record

Validation on 2026-12-13: `mise run dbt` passed 127/127 nodes (43 tables, 28 views, 56 data tests; 0 warnings/errors); `mise exec -- uv run python -m pytest -q` passed 59 tests with one upstream AnyIO deprecation warning; `mise exec -- uv run python -m src.io.api financial-database --with-star --output $env:TEMP\sem_findb_verify` completed, wrote three artifacts outside the repository, and included Micron (`micron`, ticker `MU`) in its entity dimension. `git diff --check` passed. These checks establish SQL and contract validity; they do not establish populated disclosures where the source registry or coverage mart marks them pending.
