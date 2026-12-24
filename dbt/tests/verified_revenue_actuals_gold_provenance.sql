{{ config(severity='warn') }}
-- 既知の未解消（Issue #376）: gold の売上実績は証拠IDと payload hash を必ず持つ。
-- 欠落行は公開対象から外すか補完するまで warn で件数を出す。持ち主の判断後に error へ上げる。
select entity_id, metric, accession_number, period_end, 'missing_evidence_or_payload_hash' as issue
from {{ ref('mart_verified_revenue_actuals') }}
where nullif(trim(evidence_id), '') is null
   or source_payload_sha256 is null
