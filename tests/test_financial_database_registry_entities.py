import json
from pathlib import Path

from src.io.api import register_semiconductor_research_entities


ROOT = Path(__file__).parents[1]


def test_registered_issuer_with_empty_history_remains_valid_for_manual_facts() -> None:
    registry = json.loads(
        (ROOT / "data/primary/semiconductor_entities.json").read_text(encoding="utf-8")
    )
    entity_inputs = {
        "primary_entity": [],
        "research_entity": [{"id": "nvidia", "name": "Existing research record"}],
        "industry_entity": [],
    }

    register_semiconductor_research_entities(entity_inputs, registry["entities"])

    registered_ids = [entity["id"] for entity in entity_inputs["research_entity"]]
    assert "micron" in registered_ids
    assert registered_ids.count("nvidia") == 1
