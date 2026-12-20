import hashlib
import json
import urllib.error
from datetime import date

import pytest

from src.io import get
from src.io.get import _sec_fact_date, extract_research_sec_company_facts


def test_archived_inline_filings_support_tsm_and_micron_values():
    import gzip
    from decimal import Decimal
    from html.parser import HTMLParser
    from pathlib import Path

    class InlineFacts(HTMLParser):
        def __init__(self, wanted):
            super().__init__()
            self.wanted, self.facts, self.contexts = wanted, {}, {}
            self.fact = self.context = None
            self.text = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'ix:nonfraction' and attrs.get('id') in self.wanted:
                self.fact = [attrs, []]
            elif tag == 'xbrli:context' and attrs.get('id'):
                self.context = [attrs['id'], []]

        def handle_data(self, data):
            self.text.append(data)
            if self.fact is not None:
                self.fact[1].append(data)
            if self.context is not None:
                self.context[1].append(data)

        def handle_endtag(self, tag):
            if tag == 'ix:nonfraction' and self.fact is not None:
                self.facts[self.fact[0]['id']] = self.fact
                self.fact = None
            elif tag == 'xbrli:context' and self.context is not None:
                self.contexts[self.context[0]] = ''.join(self.context[1])
                self.context = None

    root = Path(__file__).resolve().parents[1]
    ledger = [json.loads(line) for line in (root / 'data/earnings_ledger/financial_statements.jsonl').read_text(encoding='utf-8').splitlines()]
    tsm = next(row for row in ledger if row['source_id'] == '0001628280-26-025362')
    segment = json.loads((root / 'data/financial_db/primary_segment_disclosures.json').read_text(encoding='utf-8'))
    micron = [row for row in segment['observations'] if row.get('source_tag') and row.get('entity_id') == 'US:MU']
    assert len(tsm['facts']) == 10 and len(micron) == 12
    for accession, records, digest, multiplier in [
        (tsm['source_id'], tsm['facts'], tsm['source_sha256'], Decimal(1000000)),
        ('0000723125-26-000044', micron, micron[0]['source_sha256'], Decimal(1)),
    ]:
        raw = gzip.decompress((root / 'data/raw/sec' / f'{accession}.html.gz').read_bytes())
        assert hashlib.sha256(raw).hexdigest() == digest
        ids = {row['source_locator'].split()[-1] for row in records}
        parser = InlineFacts(ids)
        parser.feed(raw.decode('utf-8'))
        assert set(parser.facts) == ids
        for row in records:
            attrs, text = parser.facts[row['source_locator'].split()[-1]]
            context = parser.contexts[attrs['contextref']]
            assert attrs['name'] == row['source_tag']
            assert attrs['unitref'].lower() == ('twd' if accession == tsm['source_id'] else 'usd')
            assert row.get('period_end', row.get('end')) in context
            if accession == tsm['source_id']:
                assert 'Member' not in context
            else:
                assert 'mu:' + row['record_id'].split(':')[-2] + 'Member' in context
                assert row['period_start'] in context
            value = Decimal(''.join(text).strip().replace(',', '')) * (Decimal(10) ** int(attrs['scale']))
            assert value == Decimal(str(row['value'])) * multiplier
        text = ' '.join(' '.join(parser.text).split())
        if accession == tsm['source_id']:
            manual = json.loads((root / 'data/financial_db/manual_observations.json').read_text(encoding='utf-8'))
            policies = {row['concept_id']: row for row in manual['observations']
                        if row['id'].startswith('US:TSM:2025-12-31:')}
            equipment = policies['machinery_equipment_useful_life_years']
            buildings = policies['buildings_useful_life_years']
            assert equipment['value_type'] == buildings['value_type'] == 'reported_accounting_estimate'
            assert equipment['value'] == 5 and buildings['value'] is None
            assert (buildings['value_low'], buildings['value_high']) == (10, 20)
            assert all(row['ai_attribution'] == 'not_disclosed' and row['source_payload_sha256'] == digest
                       for row in (equipment, buildings))
            assert 'buildings (assets used by the Company and assets subject to operating leases) - 10 to 20 years' in text
            assert 'machinery and equipment (assets used by the Company and assets subject to operating leases) - 5 years' in text
        else:
            assert 'capital expenditures by segment' in text


def _fact(value, accession, *, concept_form="10-K", start="2020-01-01", end="2020-12-31", filed="2021-02-01"):
    return {
        "accn": accession,
        "form": concept_form,
        "start": start,
        "end": end,
        "filed": filed,
        "fy": 2020,
        "fp": "FY",
        "val": value,
    }


def test_research_backfill_uses_exact_historical_filing_facts_with_provenance():
    entity = {"id": "teradyne", "ticker": "TER", "cik": 97210}
    accession = "0000097210-21-000001"
    facts = {
        "Revenues": {"units": {"USD": [_fact(100, accession)]}},
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [_fact(90, accession, end="2019-12-31")] }},
        "OperatingIncomeLoss": {"units": {"USD": [_fact(20, accession)]}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [_fact(30, accession)]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [_fact(5, accession)]}},
    }
    source_url = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000097210.json"
    digest = hashlib.sha256(b"official payload bytes").hexdigest()
    result, financial_rows, _ = extract_research_sec_company_facts(
        entity,
        {"cik": 97210, "entityName": "TERADYNE, INC.", "facts": {"us-gaap": facts}},
        digest,
        source_url,
        today=date(2026, 12, 13),
    )

    revenue_metric, revenue_facts = result["revenue_source"]
    assert revenue_metric["concept"] == "Revenues"
    assert revenue_facts == facts["Revenues"]["units"]["USD"]
    assert result["status"] == "covered"
    assert {row["metric"] for row in financial_rows} == {
        "operating_income", "operating_cash_flow", "capital_expenditures",
    }
    assert all(row["entity_id"] == "US:TER" for row in financial_rows)
    assert all(row["source_payload_sha256"] == digest for row in financial_rows)
    assert all(row["collection_mode"] == "historical_companyfacts_backfill" for row in financial_rows)
    assert all(row["period_end"] == "2020-12-31" and row["unit"] == "USD" for row in financial_rows)


def test_research_backfill_does_not_accept_future_filing_dates():
    entity = {"id": "teradyne", "ticker": "TER", "cik": 97210}
    payload = {
        "cik": 97210,
        "facts": {"us-gaap": {
            "Revenues": {"units": {"USD": [_fact(100, "0001", filed="2027-01-01")]}},
        }},
    }
    result, financial_rows, _ = extract_research_sec_company_facts(
        entity, payload, "a" * 64,
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000097210.json",
        today=date(2026, 12, 13),
    )
    assert result["revenue_source"] is None
    assert result["rejected_candidates"]
    assert financial_rows == []


def test_research_backfill_rejects_companyfacts_cik_mismatch():
    with pytest.raises(ValueError, match="CIK mismatch"):
        extract_research_sec_company_facts(
            {"id": "teradyne", "ticker": "TER", "cik": 97210},
            {"cik": 1, "facts": {"us-gaap": {}}},
            "a" * 64,
            "https://data.sec.gov/api/xbrl/companyfacts/CIK0000097210.json",
            today=date(2026, 12, 13),
        )


def test_research_backfill_preserves_identity_when_taxonomy_is_unsupported():
    result, financial_rows, _ = extract_research_sec_company_facts(
        {"id": "example-dei", "ticker": "EXD", "cik": 1046179},
        {"cik": 1046179, "entityName": "EXAMPLE DEI ONLY LTD", "facts": {"dei": {}}},
        "a" * 64,
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0001046179.json",
        today=date(2026, 12, 13),
    )

    assert result["status"] == "unsupported_taxonomy"
    assert result["entity_id"] == "US:EXD"
    assert result["company_id"] == "example-dei"
    assert result["taxonomy"] == ["dei"]
    assert result["revenue_source"] is None
    assert financial_rows == []


def test_research_backfill_supports_ifrs_twd_eur_and_non_us_sec_filers():
    tsm_facts = {
        "cik": 1046179,
        "entityName": "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD",
        "facts": {
            "ifrs-full": {
                "Revenue": {
                    "units": {
                        "TWD": [_fact(2894307700000, "0001628280-25-017000", concept_form="20-F", start="2024-01-01", end="2024-12-31", filed="2025-04-17")],
                        "USD": [_fact(89000000000, "0001628280-25-017000", concept_form="20-F", start="2024-01-01", end="2024-12-31", filed="2025-04-17")],
                    }
                },
                "ProfitLossFromOperatingActivities": {"units": {"TWD": [_fact(1322053000000, "0001628280-25-017000", concept_form="20-F", start="2024-01-01", end="2024-12-31", filed="2025-04-17")]}},
                "CashFlowsFromUsedInOperatingActivities": {"units": {"TWD": [_fact(1826177100000, "0001628280-25-017000", concept_form="20-F", start="2024-01-01", end="2024-12-31", filed="2025-04-17")]}},
                "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities": {"units": {"TWD": [_fact(956006500000, "0001628280-25-017000", concept_form="20-F", start="2024-01-01", end="2024-12-31", filed="2025-04-17")]}},
            }
        },
    }
    digest = "b" * 64
    result, financial_rows, _ = extract_research_sec_company_facts(
        {"id": "ase-technology", "entity_id": "TW:3711", "ticker": "ASX", "cik": 1046179, "reporting_currency": "TWD"},
        tsm_facts,
        digest,
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0001046179.json",
        today=date(2026, 12, 13),
    )
    revenue_metric, revenue_facts = result["revenue_source"]
    assert result["status"] == "covered"
    assert result["taxonomy"] == "ifrs-full"
    assert result["currency"] == "TWD"
    assert revenue_metric["unit"] == "TWD"
    assert revenue_metric["taxonomy"] == "ifrs-full"
    assert len(revenue_facts) == 1
    assert {row["metric"] for row in financial_rows} == {"operating_income", "operating_cash_flow", "capital_expenditures"}
    assert all(row["entity_id"] == "TW:3711" and row["unit"] == "TWD" and row["taxonomy"] == "ifrs-full" for row in financial_rows)
    assert all(row["document_type"] == "20-F" for row in financial_rows)


def test_research_backfill_parses_sec_iso_week_period_dates():
    assert _sec_fact_date("2025-W27-7") == date(2025, 7, 6)


def test_research_backfill_keeps_verified_company_when_another_issuer_fetch_fails(tmp_path, monkeypatch, capsys):
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    research_registry = tmp_path / "entities.json"
    research_registry.write_text(json.dumps({
        "research_universes": [{"id": "semiconductor-research-50", "members": [
                {"entity_id": "US:TER"}, {"entity_id": "US:NXPI"}, {"entity_id": "FR:STMPA"}, {"entity_id": "JP:285A"},
        ]}],
        "entities": [
            {"id": "US:TER", "name": "Teradyne", "ticker": "TER"},
            {"id": "US:NXPI", "name": "NXP Semiconductors", "ticker": "NXPI"},
            {"id": "FR:STMPA", "name": "STMicroelectronics", "ticker": "STM"},
            {"id": "JP:285A", "name": "Kioxia Holdings", "ticker": "KXHCF"},
        ],
    }), encoding="utf-8")
    source_registry = tmp_path / "sources.json"
    source_registry.write_text(json.dumps({"sources": [
        {"id": "teradyne", "ticker": "TER", "cik": 97210, "adapter": "sec_edgar", "enabled": True},
        {"id": "nxp", "ticker": "NXPI", "cik": 1413447, "adapter": "sec_edgar", "enabled": True},
        {"id": "stmicroelectronics", "ticker": "STM", "cik": 932787, "reporting_currency": "USD",
         "adapter": "sec_edgar", "enabled": False, "research_entity_id": "FR:STMPA"},
        {"id": "kioxia-sec-adr", "ticker": "KXHCF", "cik": 2053383, "adapter": "sec_edgar", "enabled": False,
         "research_entity_id": "JP:285A"},
    ]}), encoding="utf-8")
    teradyne_facts = {"cik": 97210, "entityName": "TERADYNE, INC.", "facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [_fact(100, "0000097210-21-000001")]}},
        "OperatingIncomeLoss": {"units": {"USD": [_fact(20, "0000097210-21-000001")]}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [_fact(30, "0000097210-21-000001")]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [_fact(5, "0000097210-21-000001")]}},
    }}}
    stm_facts = {"cik": 932787, "entityName": "STMICROELECTRONICS N.V.", "facts": {"ifrs-full": {
        "Revenue": {"units": {"USD": [_fact(11800, "0001628280-26-000010", concept_form="20-F")]}},
        "ProfitLossFromOperatingActivities": {"units": {"USD": [_fact(175, "0001628280-26-000010", concept_form="20-F")]}},
    }}}
    submissions = {
        97210: {"cik": "0000097210", "tickers": ["TER"]},
        1413447: {"cik": "0001413447", "tickers": ["NXPI"]},
        932787: {"cik": "0000932787", "tickers": ["STM"]},
        2053383: {"cik": "0002053383", "tickers": ["KXHCF"]},
    }

    def request_bytes(url, user_agent, timeout=60):
        for cik, payload in submissions.items():
            if url == get.SEC_SUBMISSIONS_JSON_URL.format(cik=cik):
                return json.dumps(payload).encode("utf-8")
        if url.endswith("CIK0000097210.json"):
            return json.dumps(teradyne_facts).encode("utf-8")
        if url.endswith("CIK0000932787.json"):
            return json.dumps(stm_facts).encode("utf-8")
        if url.endswith("CIK0002053383.json"):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        raise urllib.error.URLError("temporary SEC response failure")

    monkeypatch.setattr(get, "RESEARCH_ENTITIES_PATH", research_registry)
    monkeypatch.setattr(get, "REGISTRY_PATH", source_registry)
    monkeypatch.setattr(get, "ROOT", tmp_path)
    monkeypatch.setattr(get, "LEDGER_DIR", ledger)
    monkeypatch.setattr(get, "VERIFIED_RESEARCH_FINANCIALS_PATH", ledger / "verified_sec_financial_actuals.ndjson")
    monkeypatch.setattr(get, "VERIFIED_RESEARCH_BACKFILL_MANIFEST_PATH", ledger / "verified_research_sec_backfill_manifest.json")
    monkeypatch.setattr(get, "MIN_REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(get, "request_bytes", request_bytes)

    growth = get

    def project_actuals(metrics):
        projected = []
        for metric, rows in metrics:
            row = rows[0]
            projected.append({
                "company_id": metric["company_id"], "entity_id": metric["entity_id"],
                "ticker": metric["ticker"], "concept": metric["concept"],
                "taxonomy": metric["taxonomy"], "unit": metric["unit"],
                "accession_number": row["accn"], "period_start": row["start"], "period_end": row["end"],
                "value": row["val"],
            })
        return projected

    monkeypatch.setattr(growth, "project_actuals", project_actuals)
    monkeypatch.setenv("SEC_USER_AGENT", "test contact@example.invalid")

    assert get.backfill_research_sec_actuals(["--now", "2026-12-13"]) == 0
    manifest = json.loads((ledger / "verified_research_sec_backfill_manifest.json").read_text(encoding="utf-8"))
    revenue_rows = [json.loads(line) for line in (ledger / "verified_revenue_actuals.ndjson").read_text(encoding="utf-8").splitlines()]
    financial_rows = [json.loads(line) for line in (ledger / "verified_sec_financial_actuals.ndjson").read_text(encoding="utf-8").splitlines()]
    assert manifest["status"] == "PARTIAL"
    assert manifest["target_issuer_count"] == 4
    assert manifest["identity_verified_count"] == 4
    assert manifest["revenue_covered_count"] == 2
    assert manifest["issues"] == [
        {
            "ticker": "NXPI", "cik": 1413447, "code": "SEC_COMPANYFACTS_FETCH_OR_VALIDATION_FAILED",
            "detail": "<urlopen error temporary SEC response failure>",
        },
        {
            "ticker": "KXHCF", "entity_id": "JP:285A", "code": "OUT_OF_SCOPE_NO_SEC_COMPANYFACTS",
            "reason": "HTTP 404 on data.sec.gov/api/xbrl/companyfacts (no public SEC XBRL Company Facts)",
        },
    ]
    assert {row["entity_id"] for row in revenue_rows} == {"US:TER", "FR:STMPA"}
    assert {row["metric"] for row in financial_rows} == {"operating_income", "operating_cash_flow", "capital_expenditures"}
    assert "\"status\": \"PARTIAL\"" in capsys.readouterr().out
