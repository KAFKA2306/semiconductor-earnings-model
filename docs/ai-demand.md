# AI需要のデータ基盤

OpenAIの実売上が伸びなくても、別の経路では利用量が伸びうる。実売上、年換算ペース、トークン、推計支出、シェアを別の指標として保存する。OpenRouterの公開利用量を世界全体に外挿しない。

| 層 | 役割 |
| :--- | :--- |
| 入力 | OpenRouterはUTC日別のCSVを出典の分類のまま保存。他の出典は実際に公表された期間をJSONLに記録する |
| `silver_openrouter_daily` | UTC日×集計範囲×出典の分類。CSVを型付けし、重複や欠損値を止める |
| `silver_vercel_model_daily` | UTC日×対象モダリティ×モデル名×指標。Vercelが公表した支出・トークン・リクエストのシェア |
| `silver_ai_demand_observations` | 全ソースが合流する事実表。期間・対象範囲・分類・指標・単位・観測方法・出典ごとに値を持つ |
| `gold_openrouter_monthly_lab_mix` | 事実表からOpenRouterの月次内訳を全件返す。上位だけ表示する判断はここに持ち込まない |
| `gold_openrouter_monthly_token_price` | OpenRouterの月次実効単価。推計支出÷利用量を100万トークンあたりUSDで出す |
| `gold_vercel_model_monthly_share` | UTC月×対象モダリティ×モデル名×指標。観測日平均とカバー日数を返し、全日を観測した場合は通月値、それ以外は通月に取り得る下限・上限 |
| `gold_vercel_model_catalog_coverage` | 12月5日の公式モデル一覧と11月の支出系列を照合する。未掲載と名前の曖昧さを区別する |
| `gold_ai_demand_monthly` | 暦月ごとにOpenAIの実売上・年換算ペースとOpenRouterの利用量を別列に並べる |

OpenRouterの日次データは[06.aiの集計](https://06.ai/trackers/openrouter/)（[OpenRouter公開データ](https://openrouter.ai/rankings)は[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)）。12月5日取得版から2026年8〜11月を収録した。全体と開発元別の月次値は、各集計範囲で全日付がそろったときだけ出す。日次上位50モデルから帰属した分類の `observed_days` はその分類が出典に載った日数で、観測されなかった日をゼロとみなさない。推計支出は公表単価ベースで、各社の売上ではない。実効単価にはモデル構成や無料利用も反映される。モデルごとの入力・出力の公表単価とは別物。OpenAIの比較指標にはオープンウェイト版も含むが、全件内訳では元の分類を保つ。

月次実売上は四半期実売上や年換算ペースから補わない。Vercelの日次シェア平均は月間トークン数に変換しない。出典の数字が割れた場合は観測値を両方残し、比較表の値は空欄にする。月次実売上が3か月分そろった場合だけ横ばいか判定する。

## モデルごとのトークン利用

OpenRouterの[公開モデル活動を保存したアーカイブ](https://routerflow.vercel.app/docs/data.html#openrouter_model_daily)から、確定後に取得された2026年8月20日〜11月30日を保存した。`silver_openrouter_model_token_daily` はUTC日×モデルID×配信形態×指標。入力・出力・キャッシュ・推論の数を原子行で保持し、標準・バッチ・無料・TEEを混ぜない。月次ビュー `gold_openrouter_model_tokens_monthly` の総トークンは入力＋出力だけ。キャッシュと推論をもう一度足さない。8月は12日分で、完全な月のように扱わない。

モデル活動は公開カタログで観測できた利用量。OpenRouterの全量、Vercelのシェア、GPU時間は別の指標。日付とモデル単位の観測を、後から設備・売上の系列と比較できるように残す。

## モデルごとの支出を読む

[Vercel AI Gatewayのモデル別データ](https://vercel.com/changelog/open-data-and-shareable-charts-for-ai-gateway-leaderboards)（[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)）から、2026年12月5日に取得したテキスト分類のうち対象期間に含まれる2026年10月6日〜11月30日をCSVに変換した。全モダリティは [RouterFlowのVercel公開データの日次アーカイブ](https://routerflow.vercel.app/docs/data.html#vercel_leaderboard_daily)から2026年8〜11月の確定日を復元した。対象が異なるため `vercel_gateway_text` と `vercel_gateway_all` は別系列にする。他のモデルが出典の `Other` に含まれる場合があるので、個別モデルに配賦しない。アーカイブは異なる取得版の掲載モデルを保持するので、Otherと掲載モデルの値を足して市場全体を再計算しない。

日次支出シェアの算術平均は、月の支出総額で重み付けしたシェアでも、モデルの売上USDでもない。ドル実額・推計支出・シェアは別の指標とし、同じ期間に別のゲートウェイで観測したドル総額を分母にしない。

全日分がある月は、掲載された個別モデルのシェア合計を100%から引くと、その日の未配分枠が分かる。部分掲載モデルの下限は既知のシェア、上限は未掲載日の未配分枠がすべて当該モデルだった場合。0を代入した推計値ではなく範囲として扱う。公式一覧は取得日のカタログであり、11月に全モデルが配信されていたとはみなさない。同名のIDを推測で結びつけない。

## 有料契約の継続

`gold_ai_subscription_retention` は製品×母集団×指標×期間×出典。月次解約のパネル推計と、初回決済から12か月後のカード決済継続率を別の行にする。公表日を月次実績の月とみなさない。調査ごとの契約者数・解約件数が非公表なら作らない。API利用、個人サブスク、法人契約を混ぜない。

## 実行

`analytics/dbt/` から実行する。事実表はDuckDBに1回だけ保存し、出力はそこを参照するビュー。LLMは使わない。

```sh
uv run --with "dbt-duckdb==1.11.0" dbt run --profiles-dir . --select +gold_ai_demand_monthly +gold_openrouter_monthly_lab_mix +gold_openrouter_monthly_token_price +gold_vercel_model_monthly_share +gold_vercel_model_catalog_coverage +gold_openrouter_model_tokens_monthly +gold_ai_subscription_retention
```
