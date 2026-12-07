from __future__ import annotations

import copy
from pathlib import Path

import pytest

from src.ontology_runtime import (
    ONTOLOGY_SCHEMA_VERSION,
    OntologyContractError,
    OntologyRuntime,
)

ROOT = Path(__file__).resolve().parents[1]


def test_snapshot_projects_real_repository_data_into_objects_and_links() -> None:
    runtime = OntologyRuntime(ROOT)
    snapshot = runtime.build_snapshot()

    assert snapshot["schema_version"] == "kafka-ontology-snapshot.v0.3"
    assert snapshot["action_state_version"] == 0
    assert snapshot["definition_hash"]
    assert snapshot["input_hashes"]["data/primary/entities.json"]
    assert snapshot["input_hashes"]["data/financial_db/metric_catalog.json"]

    counts = snapshot["object_type_counts"]
    assert counts["Issuer"] >= 10
    assert counts["Security"] >= 8
    assert counts["NormalizedConcept"] >= 40
    assert snapshot["link_type_counts"]["issuedBy"] == counts["Security"]
    assert counts["Observation"] > 0
    assert counts["Source"] > 0
    assert counts["Document"] > 0
    assert snapshot["link_type_counts"]["observationSubject"] == counts["Observation"]
    assert snapshot["link_type_counts"]["observationConcept"] == counts["Observation"]
    assert snapshot["link_type_counts"]["observationSource"] == counts["Observation"]
    assert snapshot["link_type_counts"]["disclosedIn"] == counts["Observation"]

    identities = {
        (row["object_type"], row["primary_key"])
        for row in snapshot["objects"]
    }
    for link in snapshot["links"]:
        assert (
            link["source"]["object_type"],
            link["source"]["primary_key"],
        ) in identities
        assert (
            link["target"]["object_type"],
            link["target"]["primary_key"],
        ) in identities


def test_executable_actions_require_overlay_only_no_canonical_writes() -> None:
    runtime = OntologyRuntime(ROOT)

    bad_mode = copy.deepcopy(runtime.definition())
    bad_mode["action_execution"]["mode"] = "direct"
    with pytest.raises(OntologyContractError, match="overlay_only"):
        runtime.validate_definition(bad_mode)

    canonical_write = copy.deepcopy(runtime.definition())
    canonical_write["action_execution"]["direct_canonical_writes"] = True
    with pytest.raises(OntologyContractError, match="cannot write canonical"):
        runtime.validate_definition(canonical_write)
