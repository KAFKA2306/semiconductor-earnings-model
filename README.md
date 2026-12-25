---
type: "documentation"
description: "半導体企業の実績・会社予想・設備投資を一次資料と期間・単位を保って検証する研究基盤の入口。"
tags:
  - semiconductor/earnings
  - semiconductor/research
  - data/evidence
---

# 半導体決算・財務データ研究基盤

[GitHub Actions](https://github.com/KAFKA2306/semiconductor-earnings-model/actions/workflows/hf-bucket-smoke.yml)


**半導体企業の「利益」を追いかけると、決算書だけでは終わらない。NANDのASP、ビット出荷、設備投資、データセンター電力、信用需給までつながってくる。**

このプロジェクトは、そのつながりを推測で埋めず、企業の決算資料、規制開示、業界KPIを、期間・単位・情報種別・出典を保ったまま収集して検証する研究基盤です。

**公開サイト:** https://kafka2306.github.io/semiconductor-earnings-model/

実績、会社予想、アナリスト予想、独自推計、シナリオ、株価観測を混ぜず、すべての計算を元データまで追跡できる形で公開します。

[目的と完了条件](MISSION.md)

## 設計・運用ドキュメント

- [ドキュメント索引](docs/README.md)
- [正本・派生・公開の境界](docs/architecture.md)
- [開発・検証手順とKafstylerの導入](docs/development.md)
- [自律改善の進め方](AGENTS.md#一回の自律改善)


## Vision

半導体企業の決算を単発の売上・利益数字として読むのではなく、**需要、ASP、bit shipment、設備投資、生産能力、財務、会社予想までを同じ証拠線上でたどり、「なぜ利益が動くのか」を検証できる分析体験**を作ります。

対象は、決算数字そのものよりも、その数字がどの期間・定義・一次資料に基づき、どの需要・価格・数量・設備投資要因とつながっているかを確認したい投資家・研究者・事業分析者です。

## Design philosophy

- **実績と予想を混ぜない。** Actual / Guidance / Consensus / Market observation / Estimate / Scenario を別の value type として保持します。
- **数字より証拠線を優先する。** 派生値から source URL、period、unit、basis、計算式へ戻れる状態を正準とします。
- **比較不能を推測で埋めない。** 未取得、非開示、定義差、期間差は欠損理由として残します。
- **企業ごとの表記差を利用者へ押し付けない。** 年次・四半期、期間値・時点値、連結・セグメント、通貨・scaleを明示して正規化します。
- **API / DB / UIで別々の真実を作らない。** 同じ正準データとevidence lineageを異なる入口から利用します。

## Why / 差別化

一般的な決算まとめやscreeningでは、同じ表の中に実績・会社予想・市場予想・独自推計が並び、比較条件や計算根拠が見えにくくなることがあります。本リポジトリは、DBやAPIの機能数ではなく、**「この数字は実績か予想か」「どの期間か」「何から計算したか」「本当に比較可能か」を利用者自身が一次情報まで逆引きできること**を差別化の中心に置きます。

そのため、値を増やすことよりも、source URL / period / unit / basis / value type / evidence edge を失わないことを優先します。比較できない値は、見栄えのために補完しません。

## 最初に見るページ

- [企業別の四半期決算](https://kafka2306.github.io/semiconductor-earnings-model/earnings/)で企業を選ぶと、売上高・営業利益の実績とSEC提出書類を確認できます。
- [設備投資・生産計画](https://kafka2306.github.io/semiconductor-earnings-model/projects/)で投資案件を調べ、[現金と投資](https://kafka2306.github.io/semiconductor-earnings-model/financials/)で、直近の通期の営業CFが設備投資をまかなえたかを企業ごとに確認できます。
- [直近24時間の決算台帳](https://kafka2306.github.io/semiconductor-earnings-model/ledger/)は公開監査を通過した開示を掲載します。

### データを再利用する

- [AI需要の月次データ](https://kafka2306.github.io/semiconductor-earnings-model/data/ai-demand-monthly.json)：OpenAIの売上と年換算、OpenRouterの利用量と推計支出、モデル別の観測を別系列で収録。 `ai_capability_observations` にはAnthropicのAECI、推定された年間上昇幅、2028年末のシナリオ別到達ケース割合を収録。期間日は公表スナップショット日（2026年12月10日、初回指数の測定版は12月4日）であり、予測対象日ではない。シナリオ割合は発生確率や半導体需要・株価の予測ではない。指数、利用量、設備投資、財務は別系列として比較する。
  - `ai_investment_bridge`：5年間の条件付き試算。AECI上昇→過去のタスク時間換算→仮定した仕事量弾力性→計算支出（仕事量×仕事当たり計算量÷1ドル当たり計算能力）→半導体売上（支出×ハードウェア比率の変化×供給者取り分の変化）→利益・EPS（純利益率・非AI利益・株数）→指数価格（EPS倍率×PER倍率）を計算する。NASDAQ-100のAI関連利益は半導体支出と同一視せず独立入力とする。3ケースは仮定の感度分析であり、実際の指数構成・利益比率・市場予想・確率・期待リターンではない。SOXが上回るための計算支出、仕事量、AECIの条件付き損益分岐も出力する。配当・費用・為替・構成銘柄入替は未反映。実際の指数順位は、各入力を同時点の一次資料で検証できるまで未判定とする。
  - `ai_physical_outcome_observations`：薬の試験規模と到達段階、A-Labの合成実績、AlphaChipの設計採用を、各出典の公表版で記録。A-Labの36/57は[2026年1月19日訂正版](https://www.nature.com/articles/s41586-025-09992-y)に基づく著者報告。2026年の実験でも科学的に新規な素材数でもない。試験到達は承認・販売、合成成功は量産、設計採用は歩留まり改善を意味しない。
  - `ai_physical_outcome_sensitivity`：各工程の処理能力を同じ候補単位で比べ、最も小さい工程の処理量に、最終成果の通過率を掛ける。全工程の初期処理能力は同じ、通過率は初期50%、変化後も100%以下という説明用の仮定。`illustrative_contribution_profit_multiple` は成果量×正の単位貢献利益の試算で、固定費・設備投資・既存売上の代替・指数利益の帰属を含まない。
  - `ai_combined_investment_sensitivity`：デジタル需要3ケースと物理的成果4ケースを同じdbtモデルで結合。SOX・NASDAQ-100の価格倍率差を埋める追加EPS倍率、物理的成果の利益増分当たりに必要な相対的な株価寄与を出力する。追加EPSは既にデジタル側の利益に含めた分を除き、初期EPSで割る。実際の産業別利益配分は未取得なので、順位は確定しない。
  - `index_comparison` / `investment_observation` / `portfolio_sensitivity`：指数提供者の予想PER（Nasdaq 2026年12月2日、MSCI 11月30日）、配当利回り、過去平均、四半期EPS伸び、投資信託の信託報酬（bp）、NISA対象表示を一次資料と観測日別に保存。比較に用いた5年EPS成長率・終点PER・60/25/15の配分は独立した説明用仮定。未取得の指数や投信はnull、NYGBIGとSTOXXの異なる指数を混同しない。費用は年率乗算し、配当・為替・その他費用を除く価格感度を出力。個人資産額を公開しない。指数間の方法・基準日・将来EPS予測の不一致は未解決で、投資順位を確定しない。
  - [投信比較のローカル分析](dbt/analyses/nisa_fund_comparison.sql)：実投信の円建て分配金再投資基準価額は、共通日を100として比較。2本の組合せは初期比率のみで、途中売買なし。共有された試算要約は別種として二軸の非劣位を計算するだけで、予測モデルは再実行しない。両方のCSVをローカル絶対パスで `nisa_private_nav_csv` / `nisa_private_scenario_csv` に渡し、既存のdbtで `compile --select nisa_fund_comparison`。生成されたSQLを手元のDuckDBで読む。CSV無しの既定結果は空で、公開エクスポートには含めない。
- [信用需給・デレバレッジAPI](https://kafka2306.github.io/semiconductor-earnings-model/api/v1/market-positioning/index.json)
- [Financial Database v3 JSON](https://kafka2306.github.io/semiconductor-earnings-model/api/v3/financial-database/index.json)
- [Analytical Star Schema](https://kafka2306.github.io/semiconductor-earnings-model/api/v3/financial-database/star-schema.json)
- [Financial Database v3 SQLite](https://kafka2306.github.io/semiconductor-earnings-model/api/v3/financial-database/financial.db)
- [Research API v2](https://kafka2306.github.io/semiconductor-earnings-model/api/v2/semiconductor-research/index.json)
- [API v1 index](https://kafka2306.github.io/semiconductor-earnings-model/api/v1/index.json)
- [Anthropic S-1（2026-10-26）財務実績とIPO申請状況](docs/report-2026-10-26-anthropic-s1.md)

## 利用者ができる主要な分析

- 売上高、営業利益、営業CF、設備投資、FCF、現金、負債、利益剰余金
- 四半期成長率、利益率、年次推移、CAGR、変動性
- 流動性、負債負担、下振れ時の資金耐久力
- データセンター設備投資、減価償却、電力容量、受注残
- NANDのASP、ビット出荷量、在庫日数、稼働率、製造能力
- HBM、先端パッケージ、ウェハ能力などの業界KPI
- 日本の個別信用倍率、韓国の信用融資・反対売買、世界半導体月次売上
- 市場価格、時価総額、企業価値、予想PER、コンセンサス
- 会社予想と実績、予想と独自シナリオの差分

## 主要な分析経路

### `/earnings/`

SECの10-Qから同じ期間の売上高と営業利益を確認できた四半期を会社別に表示します。会社ページには、対象期間、米ドル建ての実績、各指標の提出日と提出書類リンクを掲載します。トップもこの企業一覧を表示します。

### `/projects/` と `/financials/`

`/projects/` は設備投資案件を検索、比較、書き出しできます。`/financials/` は直近の通期の営業CFと設備投資を同じ期間・通貨で比べます。原本のハッシュがない値は判定に使いません。`/model/` は設備投資案件、`/resilience/` はデータ品質を表示します。

### `/ledger/`

一次資料と24時間の鮮度条件を満たし、公開監査を通った決算開示を表示します。

### `/api/v1/market-positioning/`

J-Quants、韓国の公共データポータル、SIA公式リリースから、信用需給、強制デレバレッジ、世界半導体売上を定期取得します。J-Quantsの生データは公開せず、信用倍率などの派生分析値だけを保存します。

### `/api/v3/financial-database/`

実績、ガイダンス、コンセンサス、市場観測、推計、シナリオ、NAND KPIを別の値種別として保持する再利用可能な分析DBです。

## Star Schema + Ontology

分析系は `fact_observation` を中心に `dim_company / dim_metric / dim_period / dim_source / dim_value_type / dim_scope` を接続するStar Schemaへ投影します。集計・比較・BIはStar Schema、意味・関係・操作はOntologyに分離し、どちらもcanonical evidenceから決定論的に再生成します。

- [Star Schema contract](docs/star-schema.md)
- 公開JSON: `/api/v3/financial-database/star-schema.json`
- SQLite: 同じ `financial.db` 内に `dim_*` / `fact_*` テーブルを併設

## Ontology runtime

Palantir Foundry型の `Object Type / Property / Link Type / Action Type / Interface` を
repository横断で再利用できる上位契約として実装しています。

- 定義: [`data/ontology/semiconductor.ontology.json`](data/ontology/semiconductor.ontology.json)
- 運用: [`docs/ontology-runtime.md`](docs/ontology-runtime.md)
- CLI / REST / MCP: Ontology定義、Snapshot、Object検索、Link traversal
- Controlled Action: `supersedeObservation`
- Action state: `data/ontology_runtime/action_state.json`
- Action log: `data/ontology_runtime/action_log.jsonl`

canonical sourceはread-onlyのまま維持し、Actionはoverlay-onlyです。実行には明示的なenvironment gate、actor/role、idempotency key、expected_versionを要求し、rollbackもAction Logへ残します。

## データモデル

1. **Entity** — 企業、証券、ティッカー、CIK、同業グループ
2. **Concept** — 財務項目、業界KPI、会社予想、市場観測、計算指標
3. **Observation** — 値、単位、対象期間、観測日、改訂、出典
4. **Source** — 規制開示、会社IR、許諾された予想、市場データ、モデル
5. **Derived metric** — 計算式と入力証拠を持つ派生値
6. **Evaluation** — 判定ルール、閾値、結果、根拠指標
7. **Evidence edge** — 計算・判定から元データへの系譜
8. **Audit issue** — 欠損、古さ、競合、形式不良、根拠不足

年次と四半期、期間値と時点値、連結とセグメントを暗黙に混ぜません。

## 金額単位の契約

`/earnings/` が読む金額factと派生四半期値は、すべて明示的な `unit` を持ちます。HTML生成へ渡す正準単位は **base USD (`unit: "USD"`)** です。`USD_million`、`USD_billion`、`JPY`、`JPY_million`、`JPY_billion` は入力・fixtureで識別可能ですが、そのままHTMLへ流しません。

- `USD_million` は `value × 1,000,000`、`USD_billion` は `value × 1,000,000,000` でbase USDへ正規化します。
- JPYをUSDへ換算する場合は、観測日・出典を持つ明示的な `JPY_per_USD` を入力し、`JPY / JPY_per_USD` で換算します。暗黙の為替レートや固定レートは使いません。
- SEC Companyfacts由来の金額はAPIのunit配列から `USD` のfactだけを採用し、表示時に `$...B` へ縮尺する処理とデータ単位を分離します。
- `site/scripts/audit-units.ts` はAstro buildの前に一次API、半導体利益API、需要APIの比較対象を監査し、欠損unit、未対応unit、million/billionの未正規化、JPYの未換算を検出したら非0終了します。
- 単位換算の純関数とfail-closed動作は `npm --prefix site run test:unit-audit` で検証します。

SECのEDGAR XBRL GuideはUSD金額のunitを `iso4217:USD` とし、「thousands/millions of USD」のようなunit自体を定義しないよう要求しています。そのため本リポジトリでも、SEC由来データはbase USDを正準形とし、million/billionは表示・外部入力側のscaleとしてのみ扱います。

## NAND KPIの扱い

NAND ASPとビット出荷量は、次を明示して保存します。

- 前四半期比の実績
- 4四半期を複利計算した前年同期比
- 比較可能な会社想定との差
- 会社が使用した原文表現
- 数値非開示または比較不能の状態

比較可能な開示がない場合は、差分を推測せず`not_disclosed_or_not_comparable`として残します。

関連資料:

- [信用需給・強制デレバレッジ取得パイプライン](docs/market-positioning-pipeline.md)
- [NAND KPI recurring pipeline](docs/nand-kpi-pipeline.md)
- [Kioxia / NAND sector CapEx audit](docs/report-2026-07-30-kioxia-nand-sector-capex.md)
- [Financial database operating contract](docs/financial-database.md)
- [Metric catalog](data/financial_db/metric_catalog.json)

## 更新と公開の流れ

```text
一次資料を取得
  → 期間・タグ・単位を正規化
  → 派生指標を計算
  → 同業比較・シナリオ評価
  → 出典・計算系譜を監査
  → Financial Databaseを生成
  → Star Schema / Ontologyへ決定論的に投影
  → JSON / SQLite / Web画面を生成
  → GitHub Pages公開後に実URLを再検証
```

取得失敗、期間の古さ、根拠のない値、壊れた証拠リンク、DB監査エラー、SQLite不整合、テスト失敗、公開後検証失敗がある場合はデプロイを停止します。

機械可読な定義:

- [Financial research ontology](data/ontology/financial_research_ontology.json)
- [Cross-project ontology](data/ontology/project.yaml)

## Data Platform Standard v1

`data/earnings_ledger/` を一次事実の正本とし、同じ `DataPlatformService` をREST Data API・CLI・MCPから利用します。一次事実はread-onlyで、書き込みはOntology overlayだけに限定します。adapter側で財務値、freshness、quality statusを再計算しません。

- [Data sources / data layers](docs/data-sources.md)
- [Methodology / deterministic replay](docs/methodology.md)
- [Data quality / correction policy](docs/data-quality.md)
- [MCP 2026-07-28 / tool catalog](docs/mcp.md)
- [Machine-readable standard contract](config/project.json)

主要recordは `canonical_id`、source URL/hash、freshness、null reason、derivation、basis、provenanceを保持します。欠損を0/falseへ補完せず、source不明・basis不明・矛盾はfail-closeします。

MCPは公式Python SDK v2の `MCPServer` を使うstateless Streamable HTTP `/mcp` で、`server/discover` と `tools/list` をCI検証します。

## ローカル検証

[環境を準備](docs/development.md#setup)し、[変更範囲別の検査](docs/development.md#fast-checks-by-change-type)を選んでください。複数のデータ経路を変更する場合やマージ前に全体を確かめる場合は、[一括検証](docs/development.md#full-local-verification)を実行してください。

## 注意

このプロジェクトは財務・業界研究用です。投資助言、売買推奨、将来利益の保証ではありません。

**README最終監査:** 2026-08-14

[キオクシアの投資仮説を再現するCLI](docs/equity-brief.md)
