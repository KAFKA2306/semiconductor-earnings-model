"""Emit the reference ledger from the project settings and dbt model sources."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def main() -> None:
    config = json.loads((ROOT / "config/project.json").read_text(encoding="utf-8"))
    models = ROOT / "analytics/dbt/models"
    catalog = {
        "settings": sorted(key for key in config if key != "schema_version"),
        "models": [
            {"name": path.stem, "path": path.relative_to(ROOT).as_posix()}
            for path in sorted(models.rglob("*.sql"))
        ],
    }
    print(json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True))

if __name__ == "__main__":
    main()
