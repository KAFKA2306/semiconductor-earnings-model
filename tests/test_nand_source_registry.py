from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).parents[1]
REGISTRY = ROOT / "data/financial_db/nand_kpi_sources.json"


def test_all_discovery_and_document_urls_stay_on_allowlisted_official_domains() -> None:
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    for source in registry["sources"]:
        domains = set(source["official_domains"])
        urls = list(source.get("discovery_urls", []))
        for document in source.get("documents", []):
            urls.extend([document["source_url"], document.get("period_source_url")])
        for url in filter(None, urls):
            host = (urlparse(url).hostname or "").lower()
            assert any(host == domain or host.endswith("." + domain) for domain in domains), (source["entity_id"], url)
