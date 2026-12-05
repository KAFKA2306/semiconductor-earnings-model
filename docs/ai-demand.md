# OpenAIの売上とAI利用量を分けて読む

OpenAIの売上が横ばいでも、利用量は別の経路で増えうる。会社の月次実売上、月末の年換算ペース、公開ゲートウェイの利用量を同じ月の行に置き、別の指標として扱う。

2026年9月から11月に、OpenAIの月末の年換算ペースは約500億ドルから約500億ドル。OpenRouterの全モデル利用量は575.9兆から1,060.5兆トークンへ84.2%増えた。OpenAIの実売上は3か月分がそろわず、横ばい判定は出さない。OpenRouterは世界全体ではなく、[ECBの11月推計](https://www.ecb.europa.eu/press/financial-stability-publications/fsr/pdf/ecb.fsr202611~e03b919d36.en.pdf#page=48)で世界のトークン消費の約2%。

## 表を出す

`analytics/dbt/` で既存のDuckDBプロファイルを使う。

```sh
uv run --with "dbt-duckdb==1.11.0" dbt run --profiles-dir . --select +gold_ai_demand_monthly
```

`gold_ai_demand_monthly` の1行はUTCの1暦月。直近3か月の月次実売上がすべてある場合だけ横ばいか判定する。四半期実売上と年換算ペースは月次実売上に変換しない。利用量の伸びは3か月窓の最初の月と最後の月を同じ経路で比べる。

元データは [AI需要の観測値](../data/canonical/ai_demand_observations.jsonl)。ゲートウェイ需要は [OpenRouterの日次データ](https://06.ai/trackers/openrouter/) と [Vercelの日次シェア](https://vercel.com/api/ai/leaderboard-export?dataset=labs) を別系列に保存し、Vercelは日次シェアの平均を絶対量に変換しない。OpenRouterデータの出典は [OpenRouter](https://openrouter.ai/rankings)、取得時点は2026年12月5日。国際比較や世界総量への外挿はしない。
