from __future__ import annotations

import errno
import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any


ONTOLOGY_SCHEMA_VERSION = "kafka-ontology.v0.2"
ALLOWED_PROPERTY_TYPES = {
    "boolean",
    "date",
    "datetime",
    "integer",
    "number",
    "string",
    "vector",
}


class OntologyContractError(RuntimeError):
    """Raised when the ontology definition or a projection violates the contract."""


class OntologyRuntime:
    """Deterministic read-only ontology compiler and projection runtime."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
        self.root = self.root.resolve()
        self.definition_path = self.root / "data" / "ontology" / "semiconductor.ontology.json"

    def _read_json(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            raise OntologyContractError(f"required JSON artifact missing: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise OntologyContractError(f"expected JSON object: {path}")
        return payload

    @staticmethod
    def _sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _unique_by_api_name(
        rows: list[dict[str, Any]],
        label: str,
    ) -> dict[str, dict[str, Any]]:
        index: dict[str, dict[str, Any]] = {}
        for row in rows:
            api_name = str(row.get("api_name") or "").strip()
            if not api_name:
                raise OntologyContractError(f"{label} missing api_name")
            if api_name in index:
                raise OntologyContractError(f"duplicate {label} api_name: {api_name}")
            index[api_name] = row
        return index

    def definition(self) -> dict[str, Any]:
        payload = self._read_json(self.definition_path)
        self.validate_definition(payload)
        return payload

    @staticmethod
    def _validate_property(prop: dict[str, Any], owner: str) -> None:
        if prop.get("type") not in ALLOWED_PROPERTY_TYPES:
            raise OntologyContractError(
                f"{owner} property {prop.get('api_name')!r} has unsupported type "
                f"{prop.get('type')!r}"
            )
        if not isinstance(prop.get("nullable"), bool):
            raise OntologyContractError(
                f"{owner} property {prop.get('api_name')!r} must declare nullable"
            )

    def validate_definition(self, payload: dict[str, Any]) -> None:
        if payload.get("schema_version") != ONTOLOGY_SCHEMA_VERSION:
            raise OntologyContractError(
                f"unsupported ontology schema: {payload.get('schema_version')!r}"
            )

        interfaces = self._unique_by_api_name(
            payload.get("interfaces", []),
            "interface",
        )
        objects = self._unique_by_api_name(
            payload.get("object_types", []),
            "object type",
        )
        links = self._unique_by_api_name(
            payload.get("link_types", []),
            "link type",
        )
        actions = self._unique_by_api_name(
            payload.get("action_types", []),
            "action type",
        )

        interface_properties: dict[str, dict[str, dict[str, Any]]] = {}
        for api_name, interface in interfaces.items():
            props = self._unique_by_api_name(
                interface.get("properties", []),
                f"interface {api_name} property",
            )
            for prop in props.values():
                self._validate_property(prop, f"interface {api_name}")
            interface_properties[api_name] = props

        object_properties: dict[str, dict[str, dict[str, Any]]] = {}
        for api_name, object_type in objects.items():
            props = self._unique_by_api_name(
                object_type.get("properties", []),
                f"object {api_name} property",
            )
            for prop in props.values():
                self._validate_property(prop, f"object {api_name}")

            primary_key = str(object_type.get("primary_key") or "")
            if primary_key not in props:
                raise OntologyContractError(
                    f"object {api_name} primary_key {primary_key!r} "
                    "is not a declared property"
                )

            for interface_name in object_type.get("implements", []):
                if interface_name not in interfaces:
                    raise OntologyContractError(
                        f"object {api_name} implements unknown interface "
                        f"{interface_name}"
                    )
                for prop_name, contract in interface_properties[interface_name].items():
                    current = props.get(prop_name)
                    if current is None:
                        raise OntologyContractError(
                            f"object {api_name} misses interface property "
                            f"{interface_name}.{prop_name}"
                        )
                    if current.get("type") != contract.get("type"):
                        raise OntologyContractError(
                            f"object {api_name} property {prop_name} type "
                            f"disagrees with {interface_name}"
                        )
            object_properties[api_name] = props

        for api_name, link in links.items():
            source = link.get("source_object_type")
            target = link.get("target_object_type")
            if source not in objects or target not in objects:
                raise OntologyContractError(
                    f"link {api_name} references unknown endpoint: "
                    f"{source!r} -> {target!r}"
                )
            if link.get("source_cardinality") not in {"one", "many"}:
                raise OntologyContractError(
                    f"link {api_name} has invalid source_cardinality"
                )
            if link.get("target_cardinality") not in {"one", "many"}:
                raise OntologyContractError(
                    f"link {api_name} has invalid target_cardinality"
                )

        for api_name, action in actions.items():
            target = action.get("target_object_type")
            if target not in objects:
                raise OntologyContractError(
                    f"action {api_name} references unknown target object type "
                    f"{target!r}"
                )
            parameters = self._unique_by_api_name(
                action.get("parameters", []),
                f"action {api_name} parameter",
            )
            for parameter in parameters.values():
                if parameter.get("type") not in ALLOWED_PROPERTY_TYPES:
                    raise OntologyContractError(
                        f"action {api_name} parameter "
                        f"{parameter['api_name']} has unsupported type"
                    )
            for mutation in action.get("mutations", []):
                prop = mutation.get("property")
                if prop not in object_properties[target]:
                    raise OntologyContractError(
                        f"action {api_name} mutates unknown property "
                        f"{target}.{prop}"
                    )
                parameter = mutation.get("parameter")
                if parameter and parameter not in parameters:
                    raise OntologyContractError(
                        f"action {api_name} references unknown parameter "
                        f"{parameter}"
                    )
            if action.get("executable"):
                execution = payload.get("action_execution") or {}
                if execution.get("mode") != "overlay_only":
                    raise OntologyContractError(
                        f"executable action {api_name} requires overlay_only mode"
                    )
                if execution.get("direct_canonical_writes") is not False:
                    raise OntologyContractError(
                        f"executable action {api_name} cannot write canonical data"
                    )
                if not action.get("required_role"):
                    raise OntologyContractError(
                        f"executable action {api_name} must declare required_role"
                    )

    def describe(self) -> dict[str, Any]:
        payload = self.definition()
        return {
            "schema_version": payload["schema_version"],
            "ontology_id": payload["ontology_id"],
            "display_name": payload["display_name"],
            "read_only": payload["read_only"],
            "action_execution": payload.get("action_execution"),
            "counts": {
                "object_types": len(payload["object_types"]),
                "link_types": len(payload["link_types"]),
                "action_types": len(payload["action_types"]),
                "interfaces": len(payload["interfaces"]),
            },
            "object_types": payload["object_types"],
            "link_types": payload["link_types"],
            "action_types": payload["action_types"],
            "interfaces": payload["interfaces"],
        }

    def _apply_action_overlays(
        self,
        definition: dict[str, Any],
        objects: list[dict[str, Any]],
    ) -> int:
        execution = definition.get("action_execution") or {}
        state_relative = execution.get("state_path")
        if not state_relative:
            return 0
        state_path = self.root / str(state_relative)
        if not state_path.is_file():
            return 0
        state = self._read_json(state_path)
        if state.get("schema_version") != "ontology-action-state.v1":
            raise OntologyContractError("unsupported ontology action state schema")
        overrides = state.get("overrides")
        if not isinstance(overrides, dict):
            raise OntologyContractError("ontology action overrides must be an object")

        object_index = {
            (row["object_type"], row["primary_key"]): row
            for row in objects
        }
        object_contracts = {
            row["api_name"]: {
                prop["api_name"]
                for prop in row["properties"]
            }
            for row in definition["object_types"]
        }
        for key, override in overrides.items():
            if "|" not in key:
                raise OntologyContractError(
                    f"invalid ontology action target key: {key}"
                )
            object_type, primary_key = key.split("|", 1)
            identity = (object_type, primary_key)
            row = object_index.get(identity)
            if row is None:
                raise OntologyContractError(
                    f"ontology action override target missing: {identity}"
                )
            properties = override.get("properties")
            if not isinstance(properties, dict):
                raise OntologyContractError(
                    f"ontology action override properties invalid: {identity}"
                )
            allowed = object_contracts[object_type]
            unknown = set(properties) - allowed
            if unknown:
                raise OntologyContractError(
                    f"ontology action override has unknown properties "
                    f"{identity}: {sorted(unknown)}"
                )
            row["properties"].update(properties)
        return int(state.get("global_version") or 0)

    def _base_graph(
        self, definition: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
        kinds = {"Issuer": "issuer", "NormalizedConcept": "concept", "Observation": "observation"}
        sources: list[tuple[str, str]] = []
        hashes: dict[str, str] = {}
        for entry in definition["projections"]:
            if entry["object_type"] not in kinds:
                continue
            relative = entry["source"]
            source = (self.root / relative).resolve()
            if not source.is_relative_to(self.root / "data") or not source.is_file():
                raise OntologyContractError(f"invalid or missing ontology source: {relative}")
            hashes[relative] = self._sha256(source)
            sources.append((kinds[entry["object_type"]], relative))

        model = Path(__file__).resolve().parents[1] / "dbt/models/intermediate/int_ontology_graph.sql"
        model_hash = self._sha256(model)
        definition_hash = self._sha256(self.definition_path)
        fingerprint = hashlib.sha256(f"{model_hash}:{definition_hash}".encode()).hexdigest()
        path = self.root / "dbt/target/ontology-projection.json"
        cached = self._read_json(path) if path.is_file() else {}
        if cached.get("input_hashes") != hashes or cached.get("projection_sha256") != fingerprint:
            from src.io.api import run_dbt
            with TemporaryDirectory(prefix="semicon-ontology-") as directory:
                work = Path(directory)
                output = work / "graph.json"
                with (work / "compile.log").open("w+", encoding="utf-8") as log:
                    try:
                        run_dbt(work, "run", "--select", "int_ontology_graph", "--vars", json.dumps({
                            "repo_root": str(self.root),
                            "ontology_projection_inputs": sources,
                            "ontology_projection_output": str(output),
                        }), stdout=log)
                    except subprocess.CalledProcessError as error:
                        log.seek(0)
                        raise OntologyContractError(log.read().strip()) from error
                produced, = json.loads(output.read_text(encoding="utf-8"))
                cached = produced["payload"]
                cached["projection_sha256"] = fingerprint
                if (cached.get("input_hashes") != hashes or self._sha256(model) != model_hash
                        or self._sha256(self.definition_path) != definition_hash):
                    raise OntologyContractError("ontology sources changed during projection")
                temporary = None
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as handle:
                        temporary = Path(handle.name)
                        json.dump(cached, handle, ensure_ascii=False)
                    temporary.replace(path)
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EPERM, errno.EROFS}:
                        raise
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)

        if cached.get("schema_version") != "kafka-ontology-base-graph.v1":
            raise OntologyContractError("unsupported ontology projection schema")
        objects, links = cached.get("objects"), cached.get("links")
        if not isinstance(objects, list) or not isinstance(links, list):
            raise OntologyContractError("invalid ontology projection objects or links")
        return objects, links, hashes

    def build_snapshot(self) -> dict[str, Any]:
        definition = self.definition()
        objects, links, input_hashes = self._base_graph(definition)
        action_state_version = self._apply_action_overlays(
            definition,
            objects,
        )

        self._validate_instances(definition, objects, links)
        objects.sort(
            key=lambda row: (row["object_type"], row["primary_key"])
        )
        links.sort(
            key=lambda row: (
                row["link_type"],
                row["source"]["object_type"],
                row["source"]["primary_key"],
                row["target"]["object_type"],
                row["target"]["primary_key"],
            )
        )

        object_type_counts: dict[str, int] = {}
        for row in objects:
            object_type_counts[row["object_type"]] = (
                object_type_counts.get(row["object_type"], 0) + 1
            )
        link_type_counts: dict[str, int] = {}
        for row in links:
            link_type_counts[row["link_type"]] = (
                link_type_counts.get(row["link_type"], 0) + 1
            )

        state_relative = (
            definition.get("action_execution") or {}
        ).get("state_path")
        if state_relative:
            state_path = self.root / str(state_relative)
            if state_path.is_file():
                input_hashes[str(state_relative)] = self._sha256(state_path)

        return {
            "schema_version": "kafka-ontology-snapshot.v0.3",
            "ontology_id": definition["ontology_id"],
            "definition_hash": self._sha256(self.definition_path),
            "input_hashes": input_hashes,
            "action_state_version": action_state_version,
            "object_type_counts": object_type_counts,
            "link_type_counts": link_type_counts,
            "objects": objects,
            "links": links,
        }

    def search_objects(
        self,
        *,
        object_type: str = "",
        query: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        if limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200")
        needle = query.strip().casefold()
        snapshot = self.build_snapshot()
        rows: list[dict[str, Any]] = []
        for row in snapshot["objects"]:
            if object_type and row["object_type"] != object_type:
                continue
            haystack = json.dumps(
                row,
                ensure_ascii=False,
                sort_keys=True,
            ).casefold()
            if needle and needle not in haystack:
                continue
            rows.append(row)
            if len(rows) >= limit:
                break
        return {
            "schema_version": snapshot["schema_version"],
            "ontology_id": snapshot["ontology_id"],
            "object_type": object_type or None,
            "query": query,
            "count": len(rows),
            "records": rows,
        }

    def get_object(
        self,
        *,
        object_type: str,
        primary_key: str,
    ) -> dict[str, Any]:
        snapshot = self.build_snapshot()
        for row in snapshot["objects"]:
            if (
                row["object_type"] == object_type
                and row["primary_key"] == primary_key
            ):
                return {
                    "schema_version": snapshot["schema_version"],
                    "ontology_id": snapshot["ontology_id"],
                    "record": row,
                    "null_reason": None,
                }
        return {
            "schema_version": snapshot["schema_version"],
            "ontology_id": snapshot["ontology_id"],
            "record": None,
            "null_reason": "NOT_FOUND",
        }

    def get_neighbors(
        self,
        *,
        object_type: str,
        primary_key: str,
        link_type: str = "",
    ) -> dict[str, Any]:
        snapshot = self.build_snapshot()
        object_index = {
            (row["object_type"], row["primary_key"]): row
            for row in snapshot["objects"]
        }
        identity = (object_type, primary_key)
        if identity not in object_index:
            return {
                "schema_version": snapshot["schema_version"],
                "ontology_id": snapshot["ontology_id"],
                "object": None,
                "links": [],
                "neighbors": [],
                "null_reason": "NOT_FOUND",
            }

        matched_links: list[dict[str, Any]] = []
        neighbor_ids: set[tuple[str, str]] = set()
        for row in snapshot["links"]:
            if link_type and row["link_type"] != link_type:
                continue
            source = (
                row["source"]["object_type"],
                row["source"]["primary_key"],
            )
            target = (
                row["target"]["object_type"],
                row["target"]["primary_key"],
            )
            if source == identity:
                matched_links.append(row)
                neighbor_ids.add(target)
            elif target == identity:
                matched_links.append(row)
                neighbor_ids.add(source)

        neighbors = [
            object_index[item]
            for item in sorted(neighbor_ids)
            if item in object_index
        ]
        return {
            "schema_version": snapshot["schema_version"],
            "ontology_id": snapshot["ontology_id"],
            "object": object_index[identity],
            "links": matched_links,
            "neighbors": neighbors,
            "null_reason": None,
        }

    def _validate_instances(
        self,
        definition: dict[str, Any],
        objects: list[dict[str, Any]],
        links: list[dict[str, Any]],
    ) -> None:
        object_types = {
            row["api_name"]: row for row in definition["object_types"]
        }
        link_types = {
            row["api_name"]: row for row in definition["link_types"]
        }
        identities: set[tuple[str, str]] = set()

        for row in objects:
            object_type_name = row.get("object_type")
            object_type = object_types.get(object_type_name)
            if object_type is None:
                raise OntologyContractError(
                    f"instance uses unknown object type "
                    f"{object_type_name!r}"
                )

            primary_key = str(row.get("primary_key") or "")
            identity = (object_type_name, primary_key)
            if not primary_key:
                raise OntologyContractError(
                    f"{object_type_name} instance missing primary_key"
                )
            if identity in identities:
                raise OntologyContractError(
                    f"duplicate object identity: {identity}"
                )
            identities.add(identity)

            properties = row.get("properties")
            if not isinstance(properties, dict):
                raise OntologyContractError(
                    f"{identity} properties must be an object"
                )
            property_contracts = {
                prop["api_name"]: prop
                for prop in object_type["properties"]
            }
            undeclared = set(properties) - set(property_contracts)
            if undeclared:
                raise OntologyContractError(
                    f"{identity} has undeclared properties: "
                    f"{sorted(undeclared)}"
                )

            for prop_name, contract in property_contracts.items():
                if prop_name not in properties:
                    raise OntologyContractError(
                        f"{identity} missing property {prop_name}"
                    )
                if (
                    properties[prop_name] is None
                    and not contract["nullable"]
                ):
                    raise OntologyContractError(
                        f"{identity} has null for non-nullable property "
                        f"{prop_name}"
                    )

        for row in links:
            link_type_name = row.get("link_type")
            contract = link_types.get(link_type_name)
            if contract is None:
                raise OntologyContractError(
                    f"instance uses unknown link type "
                    f"{link_type_name!r}"
                )

            source = row.get("source") or {}
            target = row.get("target") or {}
            source_identity = (
                source.get("object_type"),
                str(source.get("primary_key") or ""),
            )
            target_identity = (
                target.get("object_type"),
                str(target.get("primary_key") or ""),
            )

            if source_identity[0] != contract["source_object_type"]:
                raise OntologyContractError(
                    f"link {link_type_name} source type mismatch: "
                    f"{source_identity[0]!r}"
                )
            if target_identity[0] != contract["target_object_type"]:
                raise OntologyContractError(
                    f"link {link_type_name} target type mismatch: "
                    f"{target_identity[0]!r}"
                )
            if source_identity not in identities:
                raise OntologyContractError(
                    f"link {link_type_name} source does not exist: "
                    f"{source_identity}"
                )
            if target_identity not in identities:
                raise OntologyContractError(
                    f"link {link_type_name} target does not exist: "
                    f"{target_identity}"
                )


def main() -> None:
    runtime = OntologyRuntime()
    definition = runtime.describe()
    snapshot = runtime.build_snapshot()
    assert snapshot["schema_version"] == "kafka-ontology-snapshot.v0.3"
    assert snapshot["action_state_version"] >= 0
    assert snapshot["object_type_counts"].get("Observation", 0) > 0
    assert snapshot["object_type_counts"].get("Source", 0) > 0
    assert snapshot["object_type_counts"].get("Document", 0) > 0
    assert snapshot["link_type_counts"].get("observationSource", 0) == snapshot["object_type_counts"]["Observation"]

    print(
        json.dumps(
            {
                "status": "PASS",
                "ontology_id": definition["ontology_id"],
                "object_types": definition["counts"]["object_types"],
                "link_types": definition["counts"]["link_types"],
                "action_types": definition["counts"]["action_types"],
                "interfaces": definition["counts"]["interfaces"],
                "object_type_counts": snapshot["object_type_counts"],
                "link_type_counts": snapshot["link_type_counts"],
                "definition_hash": snapshot["definition_hash"],
                "input_hashes": snapshot["input_hashes"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
