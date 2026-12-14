# Semiconductor Infrastructure Ledger

`semiconductor-earnings-model` is the only repository-of-record for semiconductor infrastructure evidence and earnings projections.

Primary Source -> raw archive -> canonical infrastructure ledger -> derived project economics / decision evidence / earnings inputs -> earnings model -> API / Pages / Google Sheets.

Google Sheets is an import/export surface, not the source of truth after migration.

## Canonical ownership

`data/earnings_ledger/` remains the canonical event ledger for newly published earnings disclosures and its fail-close freshness/audit contract is unchanged. `data/canonical/` owns normalized infrastructure facts, CapEx projects, facilities, customer commitments and order/backlog evidence.

## Invariants

Source priority is SEC/EDINET raw filing > company primary IR > existing canonical > imported Google Sheets/XLSX. Matching imports add provenance only. Mismatches never overwrite higher-priority data and stop with a conflict report.

NULL is not zero. Blank cells never become zero; undisclosed/non-applicable are distinct; stale observations keep their original fiscal year; missing periods, units, source identity and native concepts are not guessed. Derived ratios/economics never enter `facts.jsonl`.

## Commands

Import:
```bash
uv run python -m src.ingest_google_sheets --spreadsheet-id 1lClRXXTUW8-yJtC_PxwvzQ03llC08nW6ovMzQMk5XDQ
uv run python -m src.ingest_google_sheets --spreadsheet-id 1lClRXXTUW8-yJtC_PxwvzQ03llC08nW6ovMzQMk5XDQ --dry-run
```

Archived workbooks use the same parser with `--xlsx /path/to/workbook.xlsx`.

Derived/API/validation:
```bash
uv run python -m src.io.api canonical --analysis-only
uv run python -m src.io.api canonical
uv run python -m src.validate_canonical --with-round-trip
uv run python -m pytest -q tests/test_semicon_canonical_ledger.py
```

Google Sheets projection:
```bash
uv run python -m src.io.api google-sheets --output-json data/derived/google_sheets_projection.json

# Apply regenerated view tabs to a target Sheet. The ledger remains canonical.
GOOGLE_OAUTH_ACCESS_TOKEN=... uv run python -m src.io.api google-sheets \
  --spreadsheet-id <target-spreadsheet-id> \
  --apply
```

The canonical round-trip check verifies canonical -> generated Sheet projection -> canonical.
The archived-source round-trip check separately verifies that the archived original live Sheet's
entity/index/CapEx/source semantics survive canonicalization and regeneration.

The deterministic projection contains Company_Master, Annual_Financials, CapEx_Projects, Facilities, Orders_Backlog, Customer_Commitments, Project_Lifecycle, Project_Economics, Decision_Evidence, Sources and Coverage. Authenticated application of this payload to Google Sheets belongs at the connected Google Drive/Sheets boundary.

## Sheet classification

Canonical: Company_Master, Issuer_Master, Latest_CapEx, Annual_Financials, Financials, CapEx_Plans, CapEx_Events, Project_CapEx, CapEx_Projects, Facilities, Orders_Backlog, Main_Customers, Customer_Commitments, Demand_Commitments, Capacity_Metrics.

Derived: Decision_Evidence, Decision_View, Economics_Model, Project_Lifecycle.

Metadata/QA: README, Coverage, Data_Dictionary, Data_Quality, Sources, Ingestion_Status, US_Index_Master, Index_Membership, Decision_Framework.

Presentation: Dashboard.

## Migration source status 2026-09-22

The live workbook has 10 tabs and 328 non-header rows: 142 issuer rows, 162 index-membership rows, five CapEx events and three source rows. Financial/commitment/capacity/decision tabs are header-only.

Google's XLSX export is not byte-stable, so import identity uses a semantic content hash. Current semantic SHA-256 is `a5ab21206c397dcf7d7603bb32c0a8e7cd6636d2b4efedbe3d88ff5c8a79a8dd`; the archived XLSX binary SHA-256 is `101e506d876da0b8794722dd4d99116c2ab91def1c6ed1d44bf6b8a24f631d90`.

The handoff names `semiconductor_capex_database_v0_4.xlsx` with 19 tabs, but the exact binary is not available in the current container or accessible file library. Data existing only there is not fabricated. `data/raw/import_sources.json` records it as missing until the exact workbook can be archived and replayed.

### 先端パッケージの開示
DNP久喜とTOPPAN AST第2期の投資計画は、`projects` と `capex` の既存APIで読む。予定として収録し、投資実績・稼働実績・量産受注へは換算しない。
`data/ai-demand-monthly.json` の `semicon_packaging_evidence` では、装置の一回の受注とその受注を含む累計、企業全体の能力目標、開発仕様、生産開始予定、生産開始の会社説明を別指標として収録する。観測日は発表日。重複加算せず、NANDの受注母集団や指数の利益予想には入れない。出典本文で裏づけられない展示の口頭数値・取材推測は対象外。

同じ配布物の `hbm_supply_evidence` は、会社開示（仕様・サンプル出荷・会社計画）と報道（量産の予定月・ビット単価差・検証投入枚数）を分ける。予定・検証投入は商用出荷や月産能力に合算しない。観測日は開示・報道日で、予定月は別の値（YYYYMM）。

[LE-TECHNOLOGYの海外向けLAMBDI量産機の受注](https://www.vtec.co.jp/ja/ir/news/auto_20261112577311/pdfFile.pdf#page=2)は約70億円で、開示の累計約160億円に含まれる。この注文の売上計上は2028年3月期以降の予定。2027年3月期の連結業績に影響せず、計上額・納入台数の実績はこの資料からは分からない。

TSMCは[2026年7月16日の決算説明会](https://investor.tsmc.com/english/encrypt/files/encrypt_file/reports/2026-08/3e494f0c14dd0890f897aa044415e21d93486cc4/TSMC%202Q26%20Transcript.pdf#page=15)で、COUPEプラットフォームの生産を開始したと説明した。対象品種・数量・売上は示していないため、4月発表のCOUPE on substrateの生産開始予定とは分けて記録する。

[Micas Networksは2025年3月](https://micasnetworks.com/company/news/30202)にBroadcomと開発した51.2 TbpsのCPOスイッチの量産・販売開始を発表した。同発表に出荷台数はない。[Broadcomが同年10月に報告したMetaの400G換算で100万ポート時・リンクフラップ0件の試験](https://investors.broadcom.com/news-releases/news-release-details/broadcom-showcases-industry-leading-quality-and-reliability-co)は高温試験室の結果であり、同じ製品の量産や本番ネットワークでの稼働実績に読み替えない。

[LPKFは2026年11月16日](https://www.lpkf.com/en/news-press/press-releases-teaser/lpkf-receives-further-order-for-production-equipment)に、CPO向けガラス部品の量産に使うLIDE装置をアジアの部品メーカーから受注したと発表した。金額は数百万ユーロ台半ばという表現にとどまり、正確な金額・台数・顧客名は非開示。納入は2026年内に一部、残りは2027年1〜3月の予定で、納入実績・売上ではない。[同年9月23日のガラス基板向け購入意向書（LOI）](https://www.lpkf.com/en/news-press/press-releases-teaser/leading-asian-advanced-semiconductor-packaging-manufacturer-selects-lpkfs-glass-processing-equipment-for-production-ramp-up)とは顧客や案件の同一性を確認できないため、同一案件の成約や合算額として扱わない。
