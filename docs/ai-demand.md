# AI需要とOpenAIの月次売上

OpenAIの月次実売上と年換算ペース、流通経路別のAI利用量を分ける。OpenRouterの利用量は世界全体ではない。世界推計とは別の系列として残す。

## 入力から月次表まで

| テーブル | 1行が表すもの |
| :--- | :--- |
| `openrouter_daily_by_region.csv` | UTC日×地域別指標。全モデル合計はこのファイルの総量列を使う |
| `openrouter_daily_by_lab.csv` | UTC日×出典上の開発元・分類。出典の表記を保存する |
| `silver_openrouter_daily` | UTC日×集計範囲×開発元。トークン数と推計支出USD、出典URLを持つ |
| `silver_openrouter_monthly` | UTC月×集計範囲×開発元。総量・開発元データの日付が両方そろった月だけ集計する |
| `silver_ai_demand_observations` | 期間×対象範囲×主体×指標×単位×観測方法。企業開示・報道や他経路の観測値を保存する |
| `gold_ai_demand_monthly` | UTC月。OpenAIの実売上、年換算、OpenRouterの利用量を別列で比較する |
| `gold_openrouter_monthly_lab_mix` | UTC月×集計範囲×出典の開発元・分類×指標。全件を出し、主要項目の選定は表示側だけで行う |

OpenRouterの日次スナップショットは2026年8〜11月。出典は [OpenRouter](https://openrouter.ai/rankings) の公開トークンデータ（[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)）を集計した [06.aiのCSV](https://06.ai/trackers/openrouter/)。12月5日取得版から対象期間の行を抽出した。開発元への帰属は日次上位50モデルに基づく。内訳表は出典の分類をそのまま残し、OpenAIの比較指標だけオープンウェイト版を含める。推計支出は公表単価ベースで、OpenAIやOpenRouter自身の売上ではない。

四半期実売上・月末の年換算ペースは月次実売上に割り振らない。Vercelの日次シェア平均は月間トークンの実数に変えない。欠けた実売上はNULLのままにし、3か月の実売上がそろったときだけ横ばいか判定する。

## 実行

`analytics/dbt/` で実行する。保存した入力の読み込みから月次集計まで、依存パッケージを導入済みならネット接続は不要。集計にLLMは使わない。

```sh
uv run --with "dbt-duckdb==1.11.0" dbt run --profiles-dir . --select +gold_ai_demand_monthly +gold_openrouter_monthly_lab_mix
```
