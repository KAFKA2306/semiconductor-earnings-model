-- Gold revenue actuals must carry evidence_id and a 64-char payload hash.
-- Unprovenanced legacy rows are excluded in mart_verified_revenue_actuals
-- (see its header comment); this test now enforces the contract.
select entity_id, metric, accession_number, period_end, 'missing_evidence_or_payload_hash' as issue
from {{ ref('mart_verified_revenue_actuals') }}
where nullif(trim(evidence_id), '') is null
   or source_payload_sha256 is null
   or length(source_payload_sha256) <> 64
