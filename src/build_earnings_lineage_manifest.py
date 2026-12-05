from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER_DIR = ROOT / "data" / "earnings_ledger"
OUT_PATH = LEDGER_DIR / "lineage_latest.json"

CORE_ARTIFACTS = (
    "events.ndjson",
    "rejected.ndjson",
    "source_registry.json",
    "state.json",
    "audit_latest.json",
    "publication_latest.json",
    "source_state.json",
)

DERIVED_AUDIT_ARTIFACTS = (
    "semantic_duplicate_audit_latest.json",
    "period_normalization_latest.json",
    "accounting_basis_audit_latest.json",
    "rejection_reason_audit_latest.json",
    "published_at_audit_latest.json",
    "source_registry_audit_latest.json",
    "consensus_separation_audit_latest.json",
)

LINEAGE_ARTIFACTS = CORE_ARTIFACTS + DERIVED_AUDIT_ARTIFACTS
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"invalid required JSON artifact: {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"required JSON artifact is not an object: {path.name}")
    return value


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def require_clean_audit(name: str, value: dict) -> None:
    if value.get("status") != "PASS":
        raise RuntimeError(f"derived audit is not PASS: {name}")
    if value.get("issues") != []:
        raise RuntimeError(f"derived audit has issues: {name}")


def build_manifest(ledger_dir: Path = LEDGER_DIR) -> dict:
    missing = [name for name in LINEAGE_ARTIFACTS if not (ledger_dir / name).is_file()]
    if missing:
        raise RuntimeError(f"missing required lineage artifacts: {', '.join(missing)}")

    state = read_json(ledger_dir / "state.json")
    audit = read_json(ledger_dir / "audit_latest.json")
    publication = read_json(ledger_dir / "publication_latest.json")
    source_state = read_json(ledger_dir / "source_state.json")

    run_at = state.get("last_run_at")
    if not isinstance(run_at, str) or not run_at:
        raise RuntimeError("state.last_run_at is required")
    if state.get("audit_status") != "PASS":
        raise RuntimeError("state audit_status is not PASS")
    if audit.get("status") != "PASS" or audit.get("issues") != []:
        raise RuntimeError("ledger audit is not a clean PASS")

    bindings = {
        "audit_latest.json": audit.get("run_at"),
        "publication_latest.json": publication.get("generated_from_run_at"),
        "source_state.json": source_state.get("generated_from_run_at"),
    }
    mismatched = {name: value for name, value in bindings.items() if value != run_at}
    if mismatched:
        raise RuntimeError(f"run binding mismatch: expected {run_at}, got {mismatched}")
    if publication.get("audit_status") != "PASS":
        raise RuntimeError("publication audit_status is not PASS")

    for name in DERIVED_AUDIT_ARTIFACTS:
        require_clean_audit(name, read_json(ledger_dir / name))

    artifacts = []
    for name in LINEAGE_ARTIFACTS:
        path = ledger_dir / name
        artifacts.append(
            {
                "path": f"data/earnings_ledger/{name}",
                "sha256": sha256_file(path),
                "size_bytes": path.stat().st_size,
            }
        )

    return {
        "schema_version": "earnings-ledger-lineage.v2",
        "generated_from_run_at": run_at,
        "status": "PASS",
        "artifacts": artifacts,
        "contract": {
            "sha256_bound": True,
            "single_run_binding_required": True,
            "ledger_audit_pass_required": True,
            "publication_audit_pass_required": True,
            "derived_audit_clean_pass_required": True,
            "fail_closed": True,
        },
    }


def verify_manifest(root: Path, manifest_path: Path) -> dict[str, object]:
    root = root.resolve()
    manifest_path = manifest_path.resolve()
    if root != manifest_path and root not in manifest_path.parents:
        raise RuntimeError("manifest path escapes repository root")
    if not manifest_path.is_file():
        raise RuntimeError(f"lineage manifest missing: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") != "PASS":
        raise RuntimeError("lineage manifest status is not PASS")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        raise RuntimeError("lineage manifest artifacts must be a non-empty list")

    seen: set[str] = set()
    verified: list[dict[str, object]] = []
    for index, item in enumerate(artifacts):
        if not isinstance(item, dict):
            raise RuntimeError(f"artifact entry {index} is not an object")
        relative = str(item.get("path") or "").strip().replace("\\", "/")
        expected_hash = str(item.get("sha256") or "").strip().lower()
        expected_size = item.get("size_bytes")
        if not relative:
            raise RuntimeError(f"artifact entry {index} missing path")
        if relative in seen:
            raise RuntimeError(f"duplicate lineage artifact path: {relative}")
        seen.add(relative)
        if not SHA256_RE.fullmatch(expected_hash):
            raise RuntimeError(f"invalid SHA-256 for {relative}")
        if not isinstance(expected_size, int) or expected_size < 0:
            raise RuntimeError(f"invalid size_bytes for {relative}")

        artifact_path = (root / relative).resolve()
        if root != artifact_path and root not in artifact_path.parents:
            raise RuntimeError(f"artifact path escapes repository root: {relative}")
        if artifact_path == manifest_path:
            raise RuntimeError("lineage manifest must not bind itself")
        if not artifact_path.is_file():
            raise RuntimeError(f"lineage artifact missing: {relative}")

        actual_hash = sha256_file(artifact_path)
        actual_size = artifact_path.stat().st_size
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"lineage SHA-256 mismatch for {relative}: expected {expected_hash}, got {actual_hash}"
            )
        if actual_size != expected_size:
            raise RuntimeError(
                f"lineage size mismatch for {relative}: expected {expected_size}, got {actual_size}"
            )
        verified.append({"path": relative, "sha256": actual_hash, "size_bytes": actual_size})

    return {
        "schema_version": manifest.get("schema_version"),
        "generated_from_run_at": manifest.get("generated_from_run_at"),
        "status": "PASS",
        "verified_artifact_count": len(verified),
        "artifacts": verified,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build or read the earnings lineage manifest")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--manifest", type=Path, default=Path("data/earnings_ledger/lineage_latest.json"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.verify:
        return _verify(args)
    manifest = build_manifest()
    OUT_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": manifest["status"], "artifacts": len(manifest["artifacts"])}))
    return 0


def _verify(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    manifest = args.manifest if args.manifest.is_absolute() else root / args.manifest
    result = verify_manifest(root, manifest)
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        output = args.output if args.output.is_absolute() else root / args.output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
