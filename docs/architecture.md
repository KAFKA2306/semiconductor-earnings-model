# データ基盤の設計

**原本を残し、分析値はdbtで一度だけ作る。API・画面・Sheetsは同じ計算をやり直さない。** 共通の作業規約は [Kafstyler](https://github.com/KAFKA2306/kafstyler/blob/main/AGENTS.md) に置く。

## 実装の入口は四つ

- `data/`：原本と出典。単純なファイル取得は既存CLI。認証・再試行・ページ送り・再開をまとめた専用収集が要るならGoを第一候補にする。公開形式は言語と独立させる。
- `dbt/`：SQLの変換。DuckDBで原子的な観測を結合・集計する。収集や配信はdbtの仕事にしない。
- `site/`：AstroとTypeScriptで表示する。dbt出力の読み込みとUIを担当し、売上や解約率を再計算しない。インタラクションが不要なページは静的HTML。
- `docs/`：人が読む説明を集約する。READMEとエージェント規約は入口を残す。既存Pythonは取得・公開の境界を保つ移行対象とし、同じ仕事をSQL・Go・Rustに並立させない。

dbtのモデル名は `stg_<出典>__<対象>`、`int_<対象>_<変換>`、`mart_<用途>`。公開品質を示すSilver・Goldとは区別する。

独自設定は `config/project.json` に集約する。ツールが固定名で読む設定はその位置に置き、同じ値を複製しない。

## 原本と持ち主

| データ | 正本 |
| :--- | :--- |
| 決算開示、棄却記録、来歴、公開状態 | `data/earnings_ledger/`。受理ルールは[決算台帳](canonical-earnings-flow.md) |
| 設備投資、施設、顧客契約、受注、AI需要の公開観測 | `data/canonical/`。企業ID等は `data/registry/`。取得は[インフラ台帳](semiconductor-infrastructure-ledger.md)と[AI需要](#ai需要) |
| 分析用の辞書と審査済み手入力 | `data/financial_db/`。[Financial Database v3](financial-database.md)専用。決算・インフラ台帳は置き換えない |

## 取得から公開まで

1. **取得・保存**。公開資料・許諾済みの出典を取得し、粒度、期間、単位、観測方法、出典を維持する。Sheetsは入力または出力であり、正本ではない。[取得元](data-sources.md)
2. **変換**。`dbt/` が型付け、期間集計、結合、分析用の表を担う。実績・会社予想・市場予想・推計は別。欠測をゼロにせず、競合は根拠と共に保存する。[計算の意味](methodology.md)
3. **配布**。決算の読み取りは `src/data_platform.py` の `DataPlatformService` に集約する。REST、CLI、[MCP](mcp.md)はその入口。既存のインフラ派生出力は `data/derived/`、API v2は `src/build_api_v2.py`、Sheets出力は `src/export_google_sheets.py` が担う。Pages、JSON、SQLite、Sheets、Hugging Faceは原本から再生成する。

出典や期間、単位が不明な行、または契約に適合しない行は公開へ流さない。リポジトリへの反映と本番への反映は別。[品質と訂正](data-quality.md)・[開発手順](development.md)

全変換は `dbt/` で `uv run --with "dbt-duckdb==1.11.0" dbt build --profiles-dir .`。系譜カタログが必要なら同じ入口で `dbt docs generate --profiles-dir .` を使う。

## AI需要

企業の月次実売上、年換算ペース、経路別のトークン数と推計支出、契約継続は別の指標。四半期売上や年換算から月次売上を補わない。経路の数字を世界全体に外挿せず、モデルの利用量をGPU時間や半導体売上へ直接換算しない。

- **利用量**：`stg_openrouter__daily_model_tokens` はUTC日×モデルID×配信形態×指標。月次の総トークンは入力＋出力で、キャッシュや推論は二重加算しない。[OpenRouterのモデル活動アーカイブ](https://routerflow.vercel.app/docs/data.html#openrouter_model_daily)の2026年8月20日〜11月30日を収録。月の途中しか観測できない場合は日数を残す。
- **OpenRouterの全体・開発元**：[06.ai集計](https://06.ai/trackers/openrouter/)の12月5日取得版から2026年8〜11月を収録。元の[OpenRouter公開データ](https://openrouter.ai/rankings)は[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。公表単価ベースの推計支出は企業売上ではない。実効単価は推計支出÷利用量。
- **Vercelのモデル別シェア**：[公式エクスポート](https://vercel.com/changelog/open-data-and-shareable-charts-for-ai-gateway-leaderboards)のテキストは2026年10月6日〜11月30日、[アーカイブ](https://routerflow.vercel.app/docs/data.html#vercel_leaderboard_daily)の全モダリティは8〜11月。[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。日次シェアの平均を月間ドルに換算しない。全日に載らないモデルは、既知分を下限、未掲載日の未配分枠を加えた値を上限とする。`Other` は個別モデルに割り振らず、カタログは取得時点と名前の曖昧さを保つ。
- **有料契約**：`mart_ai_subscription_retention` は製品・母集団・指標・期間・出典を分け、パネルの月次解約推計と初回決済から12か月後の継続率を混ぜない。
