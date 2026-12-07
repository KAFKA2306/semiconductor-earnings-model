from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/hf-bucket-smoke.yml"
SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=check,
    )


def _init_repo_with_upstream(tmp_path: Path) -> tuple[Path, Path, Path]:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    local = tmp_path / "local"
    upstream = tmp_path / "upstream"

    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(origin))
    _git(tmp_path, "clone", str(origin), str(seed))
    _git(seed, "checkout", "-B", "main")
    _git(seed, "config", "user.name", "test-user")
    _git(seed, "config", "user.email", "test@example.com")

    (seed / "data/financial_db").mkdir(parents=True)
    (seed / "site/public/api/v1").mkdir(parents=True)
    (seed / "data/financial_db/nand_kpi_observations.json").write_text('{"observations": ["v1"]}\n', encoding="utf-8")
    (seed / "data/financial_db/nand_kpi_collection_state.json").write_text('{"generated_at": "t0"}\n', encoding="utf-8")
    (seed / "site/public/api/v1/index.json").write_text('{"generated_at": "t0"}\n', encoding="utf-8")
    (seed / "README.md").write_text("initial\n", encoding="utf-8")

    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", "-u", "origin", "main")

    _git(tmp_path, "clone", "--branch", "main", str(origin), str(local))
    _git(local, "config", "user.name", "github-actions[bot]")
    _git(local, "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")

    _git(tmp_path, "clone", "--branch", "main", str(origin), str(upstream))
    _git(upstream, "config", "user.name", "upstream-bot")
    _git(upstream, "config", "user.email", "upstream@example.com")
    return origin, local, upstream


def test_guarded_input_change_blocks_rebase_even_on_clean_tree(tmp_path: Path) -> None:
    _, local, upstream = _init_repo_with_upstream(tmp_path)

    (upstream / "data/financial_db/nand_kpi_observations.json").write_text('{"observations": ["upstream"]}\n', encoding="utf-8")
    _git(upstream, "add", "data/financial_db/nand_kpi_observations.json")
    _git(upstream, "commit", "-m", "data: upstream nand observation edit")
    _git(upstream, "push", "origin", "main")

    (local / "data/financial_db/nand_kpi_observations.json").write_text('{"observations": ["local"]}\n', encoding="utf-8")
    (local / "data/financial_db/nand_kpi_collection_state.json").write_text('{"generated_at": "t1"}\n', encoding="utf-8")
    (local / "site/public/api/v1/index.json").write_text('{"generated_at": "t1"}\n', encoding="utf-8")
    _git(local, "add", "data/financial_db/nand_kpi_observations.json", "data/financial_db/nand_kpi_collection_state.json")
    _git(local, "commit", "-m", "data: update NAND industry KPIs")
    _git(local, "reset", "--hard", "HEAD")
    _git(local, "clean", "-fd")

    _git(local, "fetch", "origin", "main")
    guard_diff = _git(
        local,
        "diff",
        "--quiet",
        "HEAD^",
        "origin/main",
        "--",
        "data/financial_db/nand_kpi_observations.json",
        "data/financial_db/nand_kpi_collection_state.json",
        check=False,
    )
    assert guard_diff.returncode == 1
