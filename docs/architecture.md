# データ基盤の設計

**原本を残し、分析値はdbtで一度だけ作る。** API・画面・Sheetsは同じ結果を使う。共通規約は [Kafstyler](https://github.com/KAFKA2306/kafstyler/blob/main/AGENTS.md)。

## 実装の入口

| 場所 | 役割 |
| :--- | :--- |
| `data/` | 原本と出典を保存する。単純な取得は既存CLI、認証・再試行・再開が必要な専用収集はGoを第一候補にする |
| `dbt/` | DuckDBとSQLで型付け、結合、期間集計を行う |
| `site/` | AstroとTypeScriptでdbtの出力を表示する。本文・表・リンクはHTML、操作部品だけJavaScript |
| `docs/` | 人向けの説明を集約する |

設定の正本は `config/project.json`。ツール固有の設定は指定の位置に置く。dbtは `stg_<出典>__<対象>` → `int_<対象>_<変換>` → `mart_<用途>`。Silver・Goldは公開品質の区分。

## 原本と持ち主

| データ | 正本 |
| :--- | :--- |
| 決算開示、棄却記録、来歴、公開状態 | `data/earnings_ledger/`（[決算台帳](canonical-earnings-flow.md)） |
| 設備投資、施設、顧客契約、受注、AI需要 | `data/canonical/`（[インフラ台帳](semiconductor-infrastructure-ledger.md)・[AI需要](#ai需要)）。企業IDは `data/registry/` |
| 分析用の辞書と審査済み手入力 | `data/financial_db/`（[Financial Database v3](financial-database.md)） |

## 取得から公開まで

1. **取得**。一次資料・許諾済みのデータから、粒度、期間、単位、観測方法、出典を保存する。SEC EDGARの取得・照合の入口は `python -m src.io.get`。[取得元](data-sources.md)
2. **変換**。dbtで実績・会社予想・市場予想・推計を分ける。欠測は欠損値、競合は根拠付きで保持する。[計算の意味](methodology.md)
3. **配布**。公開条件を満たした結果を配る。決算の読み取りは `DataPlatformService` を経由してREST・CLI・[MCP](mcp.md)へ渡す。インフラの派生結果は `data/derived/` に置き、`src/io/api.py` と `src.io.api google-sheets` が配布する。[品質と訂正](data-quality.md)

dbtの実行は `mise run dbt`、設計仕様と台帳の生成は `mise run docs`。[開発手順](development.md)

## AI需要

月次実売上、年換算ペース、経路別の利用量と推計支出、契約継続は別々に表示する。月次実売上には月次の出典を使い、経路別の数字には集計範囲を添える。

- **OpenRouterの利用量**：`stg_openrouter__daily_model_tokens` はUTC日×モデルID×配信形態×指標。総トークンは入力＋出力。キャッシュと推論は内訳。観測日数も保持する。[モデル活動アーカイブ](https://routerflow.vercel.app/docs/data.html#openrouter_model_daily)の収録期間は2026年8月20日〜11月30日。
- **OpenRouterの全体・開発元**：[06.ai](https://06.ai/trackers/openrouter/)の2026年12月5日取得版から8〜11月を収録。[OpenRouter公開データ](https://openrouter.ai/rankings)は[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。支出は公表単価ベースの推計。実効単価は推計支出÷利用量。
- **Vercelのモデル別シェア**：[テキストの公式エクスポート](https://vercel.com/changelog/open-data-and-shareable-charts-for-ai-gateway-leaderboards)は2026年10月6日〜11月30日、[全モダリティのアーカイブ](https://routerflow.vercel.app/docs/data.html#vercel_leaderboard_daily)は8〜11月。[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。指標は日次シェア。部分掲載モデルの下限は既知分、上限は未掲載日の未配分枠を足した値。`Other` は別枠にし、カタログには取得時点と名称の照合結果を残す。
- **有料契約**：`mart_ai_subscription_retention` は製品・母集団・指標・期間・出典を保持する。パネルの月次解約推計と初回決済から12か月後の継続率は別の指標。
