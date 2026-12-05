# dbtによる分析

収集、出典の受理、企業IDの管理は上流の台帳が担う。dbtは原本を書き換えず、**型付け・集計・結合を一か所で行う**。APIや画面で同じ計算を複製しない。[全体の責任分界](../../docs/architecture.md)

- Silverは決算台帳と原子的な観測を読み、期間・型・単位・出典を揃える。
- Goldは検証済み決算、設備投資と売上の比較、[AI需要](../../docs/ai-demand.md)を再利用できる形にする。併記は因果を意味しない。

`analytics/dbt/` から実行する。

~~~sh
uv run --with "dbt-duckdb==1.11.0" dbt build --profiles-dir .
uv run --with "dbt-duckdb==1.11.0" dbt docs generate --profiles-dir .
~~~

`target/` のDuckDBとカタログは再生成物。出典・単位・期間の契約に合わない分析は公開しない。
