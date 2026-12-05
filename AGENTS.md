# 半導体決算・財務データ研究基盤の作業規約

[MISSION.md](MISSION.md) は目的、`AGENTS.md` は作業規約、`README.md` は利用の入口。`docs/` は設計と使い方を説明し、モデルの仕様と台帳はdbtの定義から生成する。

## 処理の置き場

| 場所 | 役割 |
| :--- | :--- |
| `src/io/get.py` | 取得の入口。一次資料を取得し、識別子・取得時点・出典とともに原本を保存する |
| `data/` | 原本、出典、参照データを保存する |
| `dbt/` | 型付け、単位・期間の正規化、結合、集計、分析表を定義する |
| `src/io/api.py` | 配布の入口。dbtの結果をAPIやファイルで渡す |
| `site/` | dbtの結果を表示する。財務ページは [fin-styler](https://github.com/KAFKA2306/kafstyler/blob/main/skills/didactization/references/fin-styler.md) に従い、金額は米ドルなら100万米ドル、日本円なら億円で表示する |
| `config/project.json` | プロジェクト固有の設定の正本 |
| `mise.toml` と `.github/workflows/` | 実行手順はmise、GitHubの起動入口は1ワークフロー |

`src/io/` の2ファイルは移行先。既存の計算はdbtへ移し、呼び出し先を切り替えて旧経路を消す。新しい処理は同じ役割を持つ既存ファイルに置く。

## 作業の入口

共通の作業規約は [Kafstyler](https://github.com/KAFKA2306/kafstyler/blob/main/AGENTS.md) を参照する。Codexの導入は[開発手順](docs/development.md#kafstylerの導入)に従う。

利用を止めている公開・出典・データ品質の問題を優先する。次に、決算の確認、データ再利用、実現純利益に効く既存Issueを選ぶ。既存の収集・集計コマンドと担当を使う。

## 1. Fixed Point

A claim becomes work only when deleting it makes one acceptance criterion unprovable.

### Functional Contract

Data provenance is reproducible.

- [構成と正本の一覧](docs/architecture.md)に従う。決算開示の証拠の正本は `data/earnings_ledger/` とする。取得側が一次資料の取得と検証、元データの保存、識別子を担う。SEC/EDGAR、TDnet/JPX、企業IR、公式API、契約で認められた提供元を使う。
- スキーマが求める資料の識別子・URL、公開日時・観測日時、会計期間と会計基準、単位と通貨、値の種別、証拠ID、ハッシュを保つ。実績、会社予想、市場予想、推計、シナリオ、派生値、棄却記録を区別する。派生値で実績を上書きしない。
- 欠損、古さ、矛盾、非開示、比較不能を表示する。欠損をゼロとして処理せず、不明な値、期間、会計基準、出典、通貨、桁、予想を推測で補わない。出典欠落、スキーマ不正、ハッシュや来歴不整合、期間・単位の曖昧さ、監査失敗では該当する公開処理を止める。
- テーブルの型付け・正規化・結合・集計はdbtで定義する。モデルはstg（原本の整形）・int（中間変換）・mart（用途別の表）に分ける。dbtの変換をUI・API・Google Sheets・BIへ複製しない。確立していない因果は、既存の証拠へ追加の結合や注記で表す。dbtの検証失敗でも該当する分析・公開を止める。

### Non-Functional Contract

Audit results can be replayed. Observability is preserved.

- 公開監査は配布の版、応答内容、正本の値を直接照合する。`.github/workflows/` の所管ワークフローが要求する `audit_latest.json` を保存する。

### Operational Contract

Rollback remains possible.

- データ契約は `pytest` と既存チェックで検証する。予定時刻の実行、mainへの統合、公開を個別に確認する。可逆な変更は `git revert` で戻せるようにする。

## 画面と分析の受入条件

- 決算画面を変えたら、公開トップから企業を選び、同じ四半期の売上高・営業利益を見つけ、各指標の提出書類を開く。PCとスマートフォン幅で、取得日、対象期間、通貨、実績、未収録、詳細分析との往復、共有済みの絞り込みURLを確認する。
- 分析画面は、観測、問い、仮説、必要な証拠、反証、次の行動、測定できる結果をつなぐ。利用者が別の説明と比較し、仮説を修正できるようにする。利用者の仮説とAIが提案した仮説を表示で区別する。新しい機能には、対象の仮説、検証できる証拠、影響を受ける判断を示す。
- 分析を変更するときは、仮説、観測指標、反証条件、証拠の版を実行手段から独立させる。判断時点で入手できた証拠を復元し、訂正、分割、古さ、未取得、未知の期間を含めて検証する。出典、計算、再現、公開停止の条件が通った候補を採用する。同じ入力で所要時間と取得できたトークン使用量を比べる。

## 実現純利益の確認

- [収益検証](https://github.com/KAFKA2306/semiconductor-earnings-model/issues/231)では、支払意思や実際の購入で確かめられる仮説を優先する。価格、成約、返金、外部費用、保守工数、観測期間を記録し、実測と推計を区別する。
- 使える仮説、独立した検証、判断に使われた件数、実現純利益を評価する。必要な範囲で利用状況を計測し、法令、利用契約、プライバシー、公開・費用の権限、出典とデータ品質の条件を守る。
