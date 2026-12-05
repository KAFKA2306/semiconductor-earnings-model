# 設計仕様と生成台帳

最初に[全体設計](architecture.md)を読む。用途別の入口は以下。

- [取得元](data-sources.md)・[計算](methodology.md)・[品質と訂正](data-quality.md)
- [決算台帳](canonical-earnings-flow.md)・[インフラ台帳](semiconductor-infrastructure-ledger.md)・[分析DB](financial-database.md)
- [dbtとAI需要](architecture.md#ai需要)・[NAND](nand-kpi-pipeline.md)・[市場需給](market-positioning-pipeline.md)・[Factor Lab](factor-lab.md)
- [開発](development.md)・[MCP](mcp.md)・[データレイク](central-data-lake.md)・[公開](project-publication-standard.md)
- EDINET DB：[利用側台帳](edinetdb-consumer-registry.md)・[取得枠](edinetdb-quota-owner.md)
- 調査記録は同じフォルダの `report-*.md`。

設定とdbtモデルの一覧は、同じ正本から `mise run docs` で生成する。生成結果をMarkdownとしてコミットしない。MISSION.mdなど共通の文書の役割は[Kafstyler](https://github.com/KAFKA2306/kafstyler/blob/main/AGENTS.md#文書の役割と構成)に従う。
