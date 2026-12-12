# 信用需給・強制デレバレッジ取得パイプライン

## 目的

キオクシア型の「業績・値上げが継続する一方、レバレッジ投資家の強制売却で株価だけが極端に下がる局面」を再現可能に検出するため、信用残高、韓国市場の信用融資・反対売買、世界半導体売上を同じ監査可能な台帳へ保存します。

## 正準データ源

| 地域・指標 | 正準元 | 取得方式 | 認証 |
|---|---|---|---|
| 日本の個別信用買残・売残 | J-Quants API V2 `/markets/margin-interest` | REST API | `JQUANTS_API_KEY` |
| 日本の株価・出来高 | J-Quants API V2 `/equities/bars/daily` | REST API | `JQUANTS_API_KEY` |
| 韓国の信用融資残高 | data.go.kr 金融投資協会統計 `/getGrantingOfCreditBalanceInfo` | REST API | `DATA_GO_KR_SERVICE_KEY` |
| 韓国の預り金・未収金・反対売買 | 同 `/getSecuritiesMarketTotalCapitalInfo` | REST API | `DATA_GO_KR_SERVICE_KEY` |
| 世界半導体月次売上 | SIAの公式Market Dataリリース（WSTS集計） | 公式HTML | 不要 |

Yahoo!ファイナンス、掲示板、検索結果の抜粋は正準値にしません。KRX Data Marketplaceは有用ですが、文書化された公開APIを確認できるまで、内部OTP・ブラウザ用エンドポイントを自動化しません。

## 市場全体との比較（#280）

米国10年国債の名目パー利回りと、物価連動債（TIPS）の実質パー利回りは [investor2の正本](https://github.com/KAFKA2306/investor2/blob/main/data/treasury_rates/latest.json) から10年だけを取り出し、米財務省の出典・米東部時間15:30頃・取得時点・入力スナップショットのSHA-256を付けます。名目・実質は別系列、別の米財務省原表として保持し、休日は補完しません。実質は名目から直近の物価上昇率を引いた値ではありません。2026-12-08までの初回投影は234観測、同日の値は5.01%です。これは指数の共通235取引日とは異なる暦です。

ドル円は [FRB H.10](https://www.federalreserve.gov/releases/h10/Hist/dat00_ja.htm) の公式表を取得し、[FRED DEXJPUS](https://fred.stlouisfed.org/series/DEXJPUS) と照合します。米東部12:00の買いレート（円/ドル）で、日銀17時の仲値や米株終値時点の為替とは別系列です。日次観測を原則週次で公表し、観測日と取得時点は別に保存します。休日・未発表日は補完せず、新規・訂正観測だけを取り込みます。FRBを出典とし、取得した原本と観測行のSHA-256を記録します。

4指数の原系列と派生系列は許諾確認まで公開せず、日銀17時のドル円も商用転載条件を確認するまで数値を出しません。予想12か月PERはNasdaq Global Indexes「Global Markets Dashboard」2026年12月4日版（12月2日基準）でSOX・NASDAQ-100・S&P 500を同じ欄で確認しました。見つかったのは比較用の原典で、数値は再配布許諾が確認できるまで載せません。同表のMSCI ACWI ex-USAはMSCI ACWIと別の指数です。2027年暦年EPSの前年比予想は別指標で、4指数で比較可能な値は未確認です。非上場投信の費用は比較可能な正本が未確認です。公開APIの `comparison_coverage` と決算トップの市場比較欄に出典・未収録理由を表示します。SOXをETFで置換しません。

## データ契約

各観測は次を必須とします。

- `source_id`
- `entity`
- `metric`
- `observed_date`
- `value`
- `unit`
- `frequency`
- `quality`
- `source_url`
- `fetched_at`
- `raw_sha256`

取得に失敗した値を0や推定値で補いません。既存の正常な観測を保持し、`collection_state.json`へ失敗理由を保存します。
再取得時刻だけが変わった行は更新しません。`new_observations` は公開台帳の新規・訂正件数です。実際の差分と取得状態の変化がなければGitに保存せず、今回の確認時刻・応答ハッシュは既存の実行ログへ出します。

## 派生指標

### 日本の信用倍率

```text
信用倍率 = 信用買残株数 / 信用売残株数
```

J-Quants V2の`LongVol`を買残、`ShrtVol`を売残として計算します。売残が0の場合は無限大を保存せず、派生値を欠損とします。加えて、買残の前週比、買残を直近20観測日の平均出来高で割った処分必要日数、暦年最初の終値を100とする株価指数を計算します。J-Quantsの生の株価・出来高・信用残高はリポジトリへ保存しません。

### 韓国のレバレッジ

```text
信用融資・預り金比率 = 信用融資残高 / 投資家預り金
60観測ピークからの整理率 = 1 - 当日信用融資残高 / 過去60観測の最大残高
```

休場日の架空行は作らず、公式応答にある基準日だけを使います。

### ロスカット強度

```text
反対売買5観測平均 = 直近5公表日の反対売買額の平均
```

「雰囲気」をニュース件数で代用せず、実際の反対売買額を主系列にします。

### セクター売上

SIA公式リリースで対象月・年・世界売上額（十億米ドル）が同じ文に明記された場合だけ採用します。売上額は月の原数値ではなく、WSTS/SIAの3か月移動平均です。`monthly_sales_mom_pct` は台帳の隣接月の額から計算するため、前月値が発表後に訂正された場合、同一リリース内で比較したSIA公表の前月比とは一致しないことがあります。長期比較は[WSTSの原表](https://www.wsts.org/67/Historical-Billings-Report)の同一版を使います。[転載条件](https://www.wsts.org/135/263/Disclosure)の許諾が確認できるまでは原表を配布せず、公開APIの `comparison_coverage` に参照先を載せます。

## 出力

- 正準台帳: `data/market_positioning/observations.json`（J-Quantsの生データは保存せず、派生指標だけを保存）
- 取得状態: `data/market_positioning/collection_state.json`
- 情報源台帳: `data/market_positioning/source_registry.json`
- FRB H.10の`observed_date`はNY正午の観測日、`snapshot_release_date`は取得元の累積表の版。週報原表の値と一致した観測だけに、`weekly_release`（週報公表日・原表の値・原表URL）を付ける。過去検証では取得版の日付を初回公表日に代用せず、週報未照合の行は公表日不明として扱う。本項は訂正前の版を復元するものではない。
- 公開API: `site/public/api/v1/market-positioning/index.json`

## CI

`market-positioning-update` ジョブ は次に実行します。

- 平日07:30 JST: 韓国統計と海外月次リリースの反映
- 平日18:30 JST: JPX当日データ公開後の反映
- 手動実行
- 関連コードのPull Request検証

取得・派生計算・テストが通った台帳を保存します。Pagesはその版の台帳からdbtで公開APIを生成し、配布先とビルド成果物のハッシュを照合します。

## GitHub Actions Secrets

Repository settingsのActions secretsへ次を登録します。

- `JQUANTS_API_KEY`
- `DATA_GO_KR_SERVICE_KEY`

秘密情報が未登録の場合、その情報源だけを`disabled_missing_secret`として記録します。SIAの公開系列とテストは継続します。

## ローカル実行

```bash
export JQUANTS_API_KEY='...'
export DATA_GO_KR_SERVICE_KEY='...'
uv run python src/update_market_positioning.py --strict
```

## HFポジション（私的分析）

Goldman Sachsの[11月23日収録の一次資料](https://www.goldmansachs.com/insights/the-markets/how-hedge-funds-are-navigating-stock-market-volatility)と[7月22日収録の一次資料](https://www.goldmansachs.com/insights/the-markets/are-hedge-funds-still-bullish-on-ai-stocks)を参照する。12月3日基準の週次値は[12月7日報道](https://uk.investing.com/news/stock-market-news/hedge-funds-return-to-buying-global-stocks-after-fiveweek-pause-93CH-5021748)と[12月8日報道](https://www.tickmill.com/blog/institutional-insights-goldman-sachs-positioning-key-levels-update-81226)で確認可能だが、一次報告書は未取得。公開データには入れない。

許諾された入力CSVをリポジトリ外に置き、通常公開用とは別のローカルDBに `mart_hf_positioning` を構築する。CSV列はモデルのread_csv定義を正本とする。二次報道にはsource_tier=secondary、原本未取得の場合はraw_sha256を空欄とする。期間粒度・対象・指標・提供元が同じ系列内でのみ前回差を計算する。報告された週次差と観測間の差を区別する。公表日の上限を指定して後知恵を排除する。欠損をゼロにせず、低いポジションだけでSOXの底を判定しない。

```bash
cd dbt
SEMICON_DBT_DATABASE=/absolute/private/hf.duckdb uv run --no-project --with 'dbt-duckdb==1.11.0' dbt run --profiles-dir . --select mart_hf_positioning --vars '{"hf_positioning_private_csv":"/absolute/private/hf.csv","hf_positioning_as_of":"2026-12-12"}'
```
