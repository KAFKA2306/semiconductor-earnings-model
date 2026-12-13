import json
from pathlib import Path

from src.io.api import run_financial_models


ROOT = Path(__file__).parents[1]


def test_db_keeps_registered_issuer_without_history_and_preserves_existing_metadata() -> None:
    registry = json.loads(
        (ROOT / "data/primary/semiconductor_entities.json").read_text(encoding="utf-8")
    )
    inputs = {
        "research_entity": [{"id": "nvidia", "name": "Existing research record"}],
        "semiconductor_registry_entity": registry["entities"],
        "audit_context": [{"generated_date": "2026-12-13"}],
    }
    result = run_financial_models(inputs)
    entities = {entity["id"]: entity for entity in result["entities"]}
    assert entities["micron"]["class"] == "public"
    coverage = {row["entity_id"]: row for row in result["audit"]["entity_coverage"]}
    assert coverage["micron"]["actual_count"] == 0
    assert entities["nvidia"] == {
        "id": "nvidia", "name": "Existing research record", "type": "issuer"
    }
    assert len(entities) == len(result["entities"])
