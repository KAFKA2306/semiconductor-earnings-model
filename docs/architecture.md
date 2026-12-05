# データ基盤の設計

**原本を残し、分析値はdbtで一度だけ作る。API・画面・Sheetsは同じ計算をやり直さない。** 共通の作業規約は [Kafstyler](https://github.com/KAFKA2306/kafstyler/blob/main/AGENTS.md) に置く。

## 原本と持ち主

| データ | 正本 |
| :--- | :--- |
| 決算開示、棄却記録、来歴、公開状態 | `data/earnings_ledger/`。受理ルールは[決算台帳](canonical-earnings-flow.md) |
| 設備投資、施設、顧客契約、受注、AI需要の公開観測 | `data/canonical/`。企業ID等は `data/registry/`。取得は[インフラ台帳](semiconductor-infrastructure-ledger.md)と[AI需要](ai-demand.md) |
| 分析用の辞書と審査済み手入力 | `data/financial_db/`。[Financial Database v3](financial-database.md)専用。決算・インフラ台帳は置き換えない |

## 取得から公開まで

1. **取得・保存**。公開資料・許諾済みの出典を取得し、粒度、期間、単位、観測方法、出典を維持する。Sheetsは入力または出力であり、正本ではない。[取得元](data-sources.md)
2. **変換**。[`analytics/dbt/`](../analytics/dbt/README.md) が型付け、期間集計、結合、分析用の表を担う。実績・会社予想・市場予想・推計は別。欠測をゼロにせず、競合は根拠と共に保存する。[計算の意味](methodology.md)
3. **配布**。決算の読み取りは `src/data_platform.py` の `DataPlatformService` に集約する。REST、CLI、[MCP](mcp.md)はその入口。既存のインフラ派生出力は `data/derived/`、API v2は `semicon/build_api_v2.py`、Sheets出力は `semicon/export/google_sheets.py` が担う。Pages、JSON、SQLite、Sheets、Hugging Faceは原本から再生成する。

出典や期間、単位が不明な行、または契約に適合しない行は公開へ流さない。リポジトリへの反映と本番への反映は別。[品質と訂正](data-quality.md)・[開発手順](development.md)
