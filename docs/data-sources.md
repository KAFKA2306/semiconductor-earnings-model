# Data sources

## 正本

Data Platform Standard v1 の正本は `data/earnings_ledger/` です。MCP・Data API・CLIは、この台帳を読む `src/data_platform.py` を共用し、各adapter側で値を再計算しません。

一次情報の採否と接続先は `data/earnings_ledger/source_registry.json` を正準registryとします。UIや検索結果ページを正本としてscrapeしません。取得した候補が一次情報であること、対象期間、公開時刻、会計basis、必須fieldを検証した後だけ `events.ndjson` へ昇格します。

## Data layers

| Layer | 責務 | 主なartifact |
| --- | --- | --- |
| `raw/bronze` | 取得候補、棄却、source state | `rejected.ndjson`, `source_registry.json`, `source_state.json` |
| `normalized/silver` | 正規化済み事実、監査、lineage | `events.ndjson`, `*audit_latest.json`, `lineage_latest.json`, `site/public/api/v2/{facts,events,capex,facilities,customer-commitments,orders-backlog,projects}/**` |
| `public/gold` | fail-close監査を通った公開snapshot/API | `publication_latest.json`, `site/public/api/v2/gold/**` |

`site/public/api/v2/{facts,events,capex,facilities,customer-commitments,orders-backlog,projects}` は Research Workbench 用 Silver API で、`imported_unverified` を含めて調査可能です。公開判断に使う Gold API は `site/public/api/v2/gold/` 配下の同名7種のみです。Gold は `quality_flag == primary_source_extracted` を満たすrecordだけを生成時に採用し、qualityが欠落・未知・`imported_unverified` のrecordは fail-close で除外します。したがって `site/public/api/**` 全体を Gold とみなしません。

物理directory名をlayer名へ強制的に合わせるのではなく、Data Platform serviceが返す各recordの `data_layer` で機械判定可能にします。

## dbt execution boundary

`dbt/` は Medallion の変換契約を実行可能にする分析層です。source acquisition や canonical identity の所有権は移しません。

- Bronze は既存の Python ingestion が所有し、raw snapshot・棄却・source state を保存します。
- Silver は `data/canonical/*.jsonl` を正規化済み境界として dbt から read-only で参照します。
- Gold は Silver からのみ生成し、verification と provenance を満たさないrecordを fail-close で除外します。
- UI・API・Google Sheets は独自に事実を再計算せず、canonical service または Gold projection を利用します。

dbt のローカル検証は `dbt/` から次を実行します。

```bash
uv run --with "dbt-duckdb==1.11.0" dbt build --profiles-dir .
```

生成される `target/medallion.duckdb` は再生成可能な分析artifactであり、正本ではありません。

## Provenance contract

主要recordは以下を欠落させません。

`canonical_id`, `schema_version`, `data_layer`, `data_as_of`, `generated_at`, `source_type`, `source_id`, `source_doc_id`, `source_url`, `source_observed_at`, `source_hash`, `freshness`, `stale`, `null_reason`, `derivation_method`, `basis`, `provenance`

`source_hash` は正本artifactのSHA-256です。値が取得できない場合は0・false・空の推定値へ置換せず、recordを空にして `null_reason` を返します。

## External source policy

外部source固有の認証情報はenvironment variableでのみ与えます。repositoryへAPI keyや非公開payloadを保存しません。sourceの追加・変更はregistry、取得adapter、監査、fixtureを同じ変更線で更新し、監査を通らないsourceはpublic/goldへ昇格しません。

## Issue #336 semiconductor coverage

`data/registry/entities.json` の `semiconductor-research-50` はIssue #336で選ばれた50社の研究範囲です。これは指数構成を表しません。各社に1つのcanonical issuer IDを使い、現地株・ADR・クロスリストは同じ発行体の `security_codes` にまとめます。価値連鎖の `value_chain_stage` は比較用の分析分類であり、会社が報告した財務事実ではありません。分類には `ai_cloud_hyperscaler`、`gpu_asic`、`memory`、`foundry`、`equipment`、`materials_substrates`、`optical_power_analog_eda`、`assembly_test` を使います。AI cloud hyperscalerは需要側の分類で、研究対象50社の範囲外です。

企業カバレッジmartはこの50社を基点に左結合します。2026-12-13時点でSEC Company Factsの検証済み通期売上は8社で `covered`、米国SEC issuer 26社は `sec_primary_pending`、米国外16社は `non_sec_primary_pending` です。出典URL、提出日 (`as_of_date`)、対象期末、単位、通貨を保持し、提出日は対象期末と混同しません。一次資料を確認して非開示と判断した場合だけ `not_disclosed` とします。営業利益・年次CapEx・FCFは現状50社すべて未収録で、推測値は入れません。別粒度の一次資料台帳ではCapEx案件7件が5社、報告済み受注・受注残観測29件が4社にあり、covered/pendingの財務値と混同しない独立した出典付きカバレッジ項目として表示します。観測なしは非開示を意味しません。

製品・需要martは企業 × AI/非AI × metricの粒度で数量、ASP、売上、利益率、CapEx、FCFを記録します。現状のAI/非AI組合せ700行は一次資料で裏付けた値がなく、型付きnullとpending状態です。これとは別にMicronの公式事業部開示から事業部売上4件と営業利益率4件を収録しています。これら8件は segment 粒度で、AI/非AI需要への帰属を開示が裏付けないため `demand_type=not_disclosed` とし、製品・AI需要へ推定配賦しません。各収録値は単位、通貨または比率、期間、確認日、公式IR URLを伴います。

Micronの[2027年度第1四半期10-Q注記15](https://www.sec.gov/Archives/edgar/data/723125/000072312526000044/mu-20261203.htm)から4事業部の売上、営業利益、減価償却・償却費、営業利益率を収録します。同注記はセグメント別設備投資を社内で把握・報告していないと明示しているため、設備投資は `not_disclosed`、投資後セグメント現金は `not_calculable` の型付きnullとし、連結キャッシュフローを配賦しません。既存のFY2026事業部観測はv3に残し、v2には同一指標・事業部の最新開示を出します。

TSMCの[2025年度20-F](https://www.sec.gov/Archives/edgar/data/1046179/000162828026025362/tsm-20251231.htm)はCompany Factsを待たずに連結財務諸表のiXBRLを原本として収録します。現金、負債合計、流動の借入、非流動の社債・借入はTWDで区別し、社債と銀行借入の合計は同じ提出書類・単位の3入力からのみ計算します。この合計にリース負債は含みません。元の提出書類は`data/raw/sec/`に圧縮保存し、展開した原本のSHA-256とiXBRLの識別子を保持します。

v3の減価償却・償却、減損、残存履行義務は標準US GAAP factの全社連結値です。AI専用の資産寿命、AI資産の減損、AI契約期間やAIのみの残存義務を意味せず、AI専用の寿命は未収録の理由付きnullです。TSMCの20-F注記5には機械装置5年、建物10〜20年が主に適用されるとあり、会社の会計上の見積りとして収録します。これはAI専用でも実測された経済寿命でもありません。開示された期間・範囲・タグ・提出書類を確認して比較してください。

2031年のBear/Base/Bull martは50社それぞれに3シナリオ（計150行）を持ちます。需要別数量成長、ASP、シェア変化、売上、粗利率・営業利益率、CapEx、FCF、EPS、現在EPS・株価、market exit P/E、配当性向、永続成長率、要求収益率を別々の型付き入力欄として持ちます。一次資料または明示的なシナリオ入力がない欄はnullです。現状150行すべて入力待ちです。計算契約は `justified_exit_pe = payout_ratio × (1 + terminal_growth_rate) / (required_return - terminal_growth_rate)`、`market_implied_eps_growth_cagr = (current_share_price / (current_eps × market_exit_pe))^(1/5) - 1`、`projected_eps_growth_cagr = (eps_2031 / current_eps)^(1/5) - 1`、`eps_growth_spread = projected - implied`、`expected_return_cagr = (eps_2031 × justified_exit_pe / current_share_price)^(1/5) - 1` です。未入力の計算値を0で埋めません。

`data/registry/indexes.json` は会社研究範囲と分けて公式SOX情報を保持します。[Nasdaqの公式概要](https://indexes.nasdaq.com/Index/Overview/SOX)で2026-12-11時点の構成社数30を記録していますが、構成社名・ウェイトの検証件数は0です。[公式methodology](https://indexes.nasdaq.com/docs/Methodology_SOX.pdf)のmodified market-cap方式、上位3社の12/10/8%上限、他社4%上限、3/6/9/12月のリバランス、9月の年次再構成を記録します。研究50社は選定された企業別研究範囲、SOXは公式構成とウェイトの別データです。公式ウェイトが未検証の間、構成社加重集計は計算せず、会社別評価を指数寄与として扱いません。分類別・会社別の集計も研究ユニバースの集計として明示し、SOX加重とは区別します。Swoopr、J-Quants、KOFIA、Zacks、iSharesその他の未検証または利用権未確認のvendor値はこれらの公開martへ入力しません。
