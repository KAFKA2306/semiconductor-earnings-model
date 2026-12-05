# EDINET DBの共同取得

半導体リポジトリが取得枠を一括管理し、各利用先に必要な企業と項目だけを配る。取得計画と利用先の正本は [`config/project.json`](../config/project.json)。

## 取得枠と再利用

| 項目 | 1日 | 1カ月 |
| :--- | ---: | ---: |
| EDINET DB Freeのアカウント上限 | 100 | 3,000 |
| このリポジトリの使用上限 | 90 | 2,700 |

RESTとMCPはアカウントで合算する。[API](https://edinetdb.jp/docs/api)・[MCP](https://edinetdb.jp/docs/mcp-guide)・[実装例](https://edinetdb.jp/docs/cookbook)

取得前にメソッド・パス・パラメーターが同じ依頼を一つにまとめ、企業マスターは最大50社ずつ取得する。失敗分を含め、実行で使う最大回数を `data/edinetdb_quota/usage.json` に事前予約する。同じUTC日に取得済みで配布先ファイルも揃っていれば再利用する。再取得は `--force` で指定する。

現在はトヨタ（`E02144`）とキオクシア（`E35948`）。企業マスターをまとめて1回、財務を各社1回、計3リクエスト。公式の[更新時刻](https://edinetdb.jp/docs/data-sources)に合わせ、毎日08:20 JSTと取得契約の変更時に同期する。

## 利用先への配布

認証付き取得は半導体リポジトリが担当する。FactoryとInvestor2は、契約で指定された企業・項目だけを中央のHugging Faceデータレイクから読む。利用先の追加は、先に `config/project.json` の登録と項目の許可リストを更新する。

応答はメモリで処理し、取得日時、リクエスト識別子、応答のSHA-256、必要項目と出典を保存する。配布時に利用先・項目・取得先を契約と照合する。公開画面には `Powered by EDINET DB` 相当の出典を表示し、[EDINET DB利用規約](https://edinetdb.jp/legal/terms)に従う。

## 実行

```bash
uv run python src/edinetdb_quota_owner.py --plan-only
uv run python src/edinetdb_quota_owner.py
```

1行目は取得枠を使わず計画を表示する。実取得には環境変数 `EDINETDB_API_KEY` を設定する。
