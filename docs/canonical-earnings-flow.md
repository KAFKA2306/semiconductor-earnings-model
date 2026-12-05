# Canonical earnings flow

The earnings ledger is the only canonical state for newly published earnings evidence.

## One production line

1. **Evidence discovery** — collect only first-party earnings disclosures with a verified publication timestamp.
2. **Ledger decision** — write accepted evidence to `data/earnings_ledger/events.ndjson`; write rejected candidates once to `data/earnings_ledger/rejected.ndjson` with the rejection reason.
3. **Audit** — validate the ledger deterministically and publish the latest machine-readable result to `data/earnings_ledger/audit_latest.json`.
4. **Report** — generate `docs/earnings-daily-YYYY-MM-DD.md` only from audited PASS events.

`state.json` records the collection window and counts; it is operational state, not a second event ledger. Downstream datasets, Pages views, Hugging Face exports, and analysis outputs are projections and must remain reproducible from canonical evidence/ledger state rather than becoming competing fact stores.

## 一次資料と収集条件

`source_registry.json` が監視対象、`state.json` が最新の収集窓。収集窓は実行時刻から遡る24時間で、公表時刻は検索結果の日付では補わない。古い資料、未来時刻、重複、決算無関係、時刻が不明な候補は棄却する。

- SEC：`acceptanceDateTime` を使う。8-KはItem 2.02、10-Q・10-K・20-Fは財務報告、6-Kは原文の決算キーワードを条件とする。
- TDnet：公式の日次一覧から対象企業コードと決算・業績関連タイトルを拾い、開示日と時刻（JST）を使う。
- 公表時刻を取得できない情報源は `enabled: false`。決算期・数値・コンセンサスを補完しない。
- 一時障害は既存の収集ジョブで再試行し、監査に通った台帳だけを反映する。Markdownは別の[日次レポートジョブ](../.github/workflows/earnings-daily-report.yml)が監査済み台帳から生成する。

## Failure ownership

A candidate rejected before acceptance belongs in `rejected.ndjson`. A canonical ledger invariant that fails after acceptance belongs in `audit_latest.json` and fails closed. A failure must not be represented by a separate ad-hoc status store or reimplemented by an unrelated workflow.

## Repository KPIs

Only these three repository-level operating KPIs are canonical:

1. `acquisition_success_rate` — enabled primary-source adapters completing their scheduled collection successfully.
2. `freshness_pass_rate` — accepted events satisfying the canonical publication-time freshness gate.
3. `audit_pass_rate` — deterministic ledger audits that complete with PASS.

Unknown or unavailable measurements remain unknown; they are never converted to zero.

## CI contract

CI should directly protect this line: required canonical files exist, failure ownership remains explicit, the ledger contract is documented, and known non-canonical automation does not reappear. Product-specific downstream checks may exist, but they must not create another canonical earnings state.
