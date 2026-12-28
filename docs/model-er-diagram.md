# dbt model ER diagram

Generated from `dbt/target/manifest.json` by `mise run docs`. Arrows show dbt model and source dependencies, not declared database foreign keys.

```mermaid
flowchart LR
  m_int_capex_projects_with_evidence["int_capex_projects_with_evidence"]
  m_int_earnings_ledger_reporting_periods["int_earnings_ledger_reporting_periods"]
  m_int_factor_forward_returns["int_factor_forward_returns"]
  m_int_financial_observations["int_financial_observations"]
  m_int_market_positioning_indicators["int_market_positioning_indicators"]
  m_int_market_positioning_publication["int_market_positioning_publication"]
  m_int_nand_kpi_changes["int_nand_kpi_changes"]
  m_int_persisted_revenue_growth["int_persisted_revenue_growth"]
  m_int_primary_sec_quarterly_facts["int_primary_sec_quarterly_facts"]
  m_int_sec_verified_revenue_durations["int_sec_verified_revenue_durations"]
  m_int_verified_sec_financial_actuals["int_verified_sec_financial_actuals"]
  m_mart_ai_demand_monthly["mart_ai_demand_monthly"]
  m_mart_ai_infrastructure_observations["mart_ai_infrastructure_observations"]
  m_mart_ai_infrastructure_sec_cash_ppe["mart_ai_infrastructure_sec_cash_ppe"]
  m_mart_ai_investment_bridge["mart_ai_investment_bridge"]
  m_mart_ai_subscription_retention["mart_ai_subscription_retention"]
  m_mart_canonical_api_publication["mart_canonical_api_publication"]
  m_mart_capex_company_coverage["mart_capex_company_coverage"]
  m_mart_capex_project_analysis["mart_capex_project_analysis"]
  m_mart_capex_projects["mart_capex_projects"]
  m_mart_company_annual_cash_flow["mart_company_annual_cash_flow"]
  m_mart_company_financial_statements["mart_company_financial_statements"]
  m_mart_company_revenue_latest["mart_company_revenue_latest"]
  m_mart_demand_cash_flow_quarters["mart_demand_cash_flow_quarters"]
  m_mart_earnings_breakdown["mart_earnings_breakdown"]
  m_mart_earnings_cross_ledger_identity["mart_earnings_cross_ledger_identity"]
  m_mart_earnings_history_order["mart_earnings_history_order"]
  m_mart_earnings_ledger_page["mart_earnings_ledger_page"]
  m_mart_earnings_ledger_publication["mart_earnings_ledger_publication"]
  m_mart_earnings_run_coherence["mart_earnings_run_coherence"]
  m_mart_earnings_semantic_duplicates["mart_earnings_semantic_duplicates"]
  m_mart_earnings_source_state["mart_earnings_source_state"]
  m_mart_equipment_orders["mart_equipment_orders"]
  m_mart_factor_inputs_point_in_time["mart_factor_inputs_point_in_time"]
  m_mart_factor_lab_statistics["mart_factor_lab_statistics"]
  m_mart_financial_database_latest["mart_financial_database_latest"]
  m_mart_financial_star_schema["mart_financial_star_schema"]
  m_mart_google_sheets_projection["mart_google_sheets_projection"]
  m_mart_investor2_kioxia_universe_annual["mart_investor2_kioxia_universe_annual"]
  m_mart_kioxia_annual_financial_analysis["mart_kioxia_annual_financial_analysis"]
  m_mart_nand_collection_freshness["mart_nand_collection_freshness"]
  m_mart_openrouter_model_tokens_monthly["mart_openrouter_model_tokens_monthly"]
  m_mart_openrouter_monthly_lab_mix["mart_openrouter_monthly_lab_mix"]
  m_mart_openrouter_monthly_token_price["mart_openrouter_monthly_token_price"]
  m_mart_primary_facts_snapshot["mart_primary_facts_snapshot"]
  m_mart_quarterly_cash_audit["mart_quarterly_cash_audit"]
  m_mart_research_workbench_projection["mart_research_workbench_projection"]
  m_mart_sandisk_investment_policy["mart_sandisk_investment_policy"]
  m_mart_semiconductor_2031_scenarios["mart_semiconductor_2031_scenarios"]
  m_mart_semiconductor_company_research_coverage["mart_semiconductor_company_research_coverage"]
  m_mart_semiconductor_index_metadata["mart_semiconductor_index_metadata"]
  m_mart_semiconductor_product_demand_inputs["mart_semiconductor_product_demand_inputs"]
  m_mart_semiconductor_profit_quarters["mart_semiconductor_profit_quarters"]
  m_mart_semiconductor_research_comparison["mart_semiconductor_research_comparison"]
  m_mart_semiconductor_resilience["mart_semiconductor_resilience"]
  m_mart_semiconductor_value_chain_stage_coverage["mart_semiconductor_value_chain_stage_coverage"]
  m_mart_vercel_model_monthly_share["mart_vercel_model_monthly_share"]
  m_mart_verified_metric_accounting_basis["mart_verified_metric_accounting_basis"]
  m_mart_verified_revenue_actuals["mart_verified_revenue_actuals"]
  m_mart_verified_revenue_yoy_duration_audit["mart_verified_revenue_yoy_duration_audit"]
  m_mart_verified_sec_facts["mart_verified_sec_facts"]
  m_mart_verified_sec_financial_actuals["mart_verified_sec_financial_actuals"]
  m_stg_ai_demand_archive__observations["stg_ai_demand_archive__observations"]
  m_stg_company_ir__infrastructure_seeds["stg_company_ir__infrastructure_seeds"]
  m_stg_earnings_ledger__statement_facts["stg_earnings_ledger__statement_facts"]
  m_stg_earnings_ledger__verified_revenue_actuals["stg_earnings_ledger__verified_revenue_actuals"]
  m_stg_earnings_ledger__verified_sec_financial_actuals["stg_earnings_ledger__verified_sec_financial_actuals"]
  m_stg_edinetdb__investor2_kioxia_quarters["stg_edinetdb__investor2_kioxia_quarters"]
  m_stg_financial_database__view_inputs["stg_financial_database__view_inputs"]
  m_stg_infrastructure_ledger__capex_projects["stg_infrastructure_ledger__capex_projects"]
  m_stg_infrastructure_ledger__customer_commitments["stg_infrastructure_ledger__customer_commitments"]
  m_stg_infrastructure_ledger__orders_backlog["stg_infrastructure_ledger__orders_backlog"]
  m_stg_openrouter__daily_model_tokens["stg_openrouter__daily_model_tokens"]
  m_stg_openrouter__daily_usage["stg_openrouter__daily_usage"]
  m_stg_sandisk__long_term_model["stg_sandisk__long_term_model"]
  m_stg_sec_edgar__bulk_records["stg_sec_edgar__bulk_records"]
  m_stg_vercel__daily_model_shares["stg_vercel__daily_model_shares"]
  s_canonical_capex_projects[("canonical.capex_projects")]
  s_canonical_customer_commitments[("canonical.customer_commitments")]
  m_stg_infrastructure_ledger__capex_projects --> m_int_capex_projects_with_evidence
  m_stg_infrastructure_ledger__customer_commitments --> m_int_capex_projects_with_evidence
  m_stg_infrastructure_ledger__orders_backlog --> m_int_capex_projects_with_evidence
  m_stg_financial_database__view_inputs --> m_int_financial_observations
  m_int_financial_observations --> m_int_nand_kpi_changes
  m_stg_earnings_ledger__verified_sec_financial_actuals --> m_int_verified_sec_financial_actuals
  m_mart_ai_investment_bridge --> m_mart_ai_demand_monthly
  m_mart_ai_subscription_retention --> m_mart_ai_demand_monthly
  m_mart_openrouter_model_tokens_monthly --> m_mart_ai_demand_monthly
  m_mart_openrouter_monthly_lab_mix --> m_mart_ai_demand_monthly
  m_mart_openrouter_monthly_token_price --> m_mart_ai_demand_monthly
  m_mart_vercel_model_monthly_share --> m_mart_ai_demand_monthly
  m_stg_ai_demand_archive__observations --> m_mart_ai_demand_monthly
  m_int_verified_sec_financial_actuals --> m_mart_ai_investment_bridge
  m_mart_verified_revenue_actuals --> m_mart_ai_investment_bridge
  m_stg_ai_demand_archive__observations --> m_mart_ai_investment_bridge
  m_stg_earnings_ledger__statement_facts --> m_mart_ai_investment_bridge
  m_stg_ai_demand_archive__observations --> m_mart_ai_subscription_retention
  m_mart_capex_project_analysis --> m_mart_canonical_api_publication
  m_mart_capex_projects --> m_mart_capex_company_coverage
  m_int_capex_projects_with_evidence --> m_mart_capex_project_analysis
  m_stg_infrastructure_ledger__capex_projects --> m_mart_capex_projects
  m_stg_earnings_ledger__statement_facts --> m_mart_company_financial_statements
  m_mart_verified_revenue_actuals --> m_mart_company_revenue_latest
  m_stg_earnings_ledger__statement_facts --> m_mart_earnings_breakdown
  m_stg_infrastructure_ledger__orders_backlog --> m_mart_equipment_orders
  m_int_financial_observations --> m_mart_financial_database_latest
  m_int_nand_kpi_changes --> m_mart_financial_database_latest
  m_stg_financial_database__view_inputs --> m_mart_financial_database_latest
  m_mart_capex_project_analysis --> m_mart_google_sheets_projection
  m_stg_edinetdb__investor2_kioxia_quarters --> m_mart_investor2_kioxia_universe_annual
  m_stg_openrouter__daily_model_tokens --> m_mart_openrouter_model_tokens_monthly
  m_stg_ai_demand_archive__observations --> m_mart_openrouter_monthly_lab_mix
  m_stg_ai_demand_archive__observations --> m_mart_openrouter_monthly_token_price
  m_mart_equipment_orders --> m_mart_research_workbench_projection
  m_stg_sandisk__long_term_model --> m_mart_sandisk_investment_policy
  m_mart_semiconductor_company_research_coverage --> m_mart_semiconductor_2031_scenarios
  m_mart_capex_company_coverage --> m_mart_semiconductor_company_research_coverage
  m_mart_company_revenue_latest --> m_mart_semiconductor_company_research_coverage
  m_mart_verified_revenue_actuals --> m_mart_semiconductor_company_research_coverage
  m_mart_verified_sec_financial_actuals --> m_mart_semiconductor_company_research_coverage
  m_stg_earnings_ledger__statement_facts --> m_mart_semiconductor_company_research_coverage
  m_stg_infrastructure_ledger__orders_backlog --> m_mart_semiconductor_company_research_coverage
  m_mart_semiconductor_company_research_coverage --> m_mart_semiconductor_product_demand_inputs
  m_stg_earnings_ledger__statement_facts --> m_mart_semiconductor_product_demand_inputs
  m_int_verified_sec_financial_actuals --> m_mart_semiconductor_research_comparison
  m_mart_semiconductor_2031_scenarios --> m_mart_semiconductor_research_comparison
  m_mart_semiconductor_company_research_coverage --> m_mart_semiconductor_research_comparison
  m_mart_semiconductor_product_demand_inputs --> m_mart_semiconductor_research_comparison
  m_mart_semiconductor_value_chain_stage_coverage --> m_mart_semiconductor_research_comparison
  m_mart_verified_revenue_actuals --> m_mart_semiconductor_research_comparison
  m_stg_earnings_ledger__statement_facts --> m_mart_semiconductor_research_comparison
  m_stg_ai_demand_archive__observations --> m_mart_vercel_model_monthly_share
  m_stg_earnings_ledger__verified_revenue_actuals --> m_mart_verified_revenue_actuals
  m_int_verified_sec_financial_actuals --> m_mart_verified_sec_financial_actuals
  m_stg_openrouter__daily_usage --> m_stg_ai_demand_archive__observations
  m_stg_vercel__daily_model_shares --> m_stg_ai_demand_archive__observations
  s_canonical_capex_projects --> m_stg_infrastructure_ledger__capex_projects
  s_canonical_customer_commitments --> m_stg_infrastructure_ledger__customer_commitments
```
