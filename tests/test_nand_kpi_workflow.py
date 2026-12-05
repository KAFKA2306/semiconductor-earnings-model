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


def test_nand_kpi_workflow_cleans_rebuild_outputs_before_guarded_retry_push() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["nand-kpi-update"]["steps"]

    for step in steps:
        uses = step.get("uses")
        if uses:
            assert "@" in uses, f"action must be pinned: {uses}"
            ref = uses.rsplit("@", 1)[1]
            assert SHA40_RE.fullmatch(ref), f"action must be pinned to 40-char SHA: {uses}"

    checkout = next(step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0

    commit_step = next(step for step in steps if step.get("name") == "Commit reviewed ledger changes")
    script = commit_step["run"]

    assert "git add data/financial_db/nand_kpi_observations.json data/financial_db/nand_kpi_collection_state.json" in script
    assert "git pull --rebase" not in script
    assert "git push " not in script

    idx_commit = script.index('git commit -m "data: update NAND industry KPIs"')
    idx_reset = script.index("git reset --hard HEAD")
    idx_clean = script.index("git clean -fd")
    idx_status = script.index("git status --porcelain --untracked-files=all")
    idx_guard = script.index(
        'PUSH_GUARD_PATHS="data/financial_db/nand_kpi_observations.json data/financial_db/nand_kpi_collection_state.json"'
    )
    idx_push = script.index("bash src/push_earnings_commit_with_retry.sh")

    assert idx_commit < idx_reset < idx_clean < idx_status < idx_guard < idx_push


def test_commit_clean_and_rebase_flow_succeeds_with_dirty_build_outputs(tmp_path: Path) -> None:
    origin, local, upstream = _init_repo_with_upstream(tmp_path)

    (upstream / "README.md").write_text("concurrent upstream commit\n", encoding="utf-8")
    _git(upstream, "add", "README.md")
    _git(upstream, "commit", "-m", "chore: concurrent main update")
    _git(upstream, "push", "origin", "main")

    # Simulate update_nand_kpis.py + API/DB rebuilders leaving tracked and untracked artifacts.
    (local / "data/financial_db/nand_kpi_observations.json").write_text('{"observations": ["v2"]}\n', encoding="utf-8")
    (local / "data/financial_db/nand_kpi_collection_state.json").write_text('{"generated_at": "t1"}\n', encoding="utf-8")
    (local / "site/public/api/v1/index.json").write_text('{"generated_at": "t1"}\n', encoding="utf-8")
    (local / "site/public/api/v3/financial-database").mkdir(parents=True)
    (local / "site/public/api/v3/financial-database/index.json").write_text('{"schema_version": "financial-database.v3"}\n', encoding="utf-8")

    _git(local, "add", "data/financial_db/nand_kpi_observations.json", "data/financial_db/nand_kpi_collection_state.json")
    _git(local, "commit", "-m", "data: update NAND industry KPIs")

    # Without cleaning, rebasing fails just as observed in production runs.
    dirty_rebase = _git(local, "pull", "--rebase", "origin", "main", check=False)
    assert dirty_rebase.returncode != 0
    assert "unstaged changes" in dirty_rebase.stderr

    # With the workflow fix: discard unrelated tracked/untracked rebuild outputs and verify clean HEAD.
    _git(local, "reset", "--hard", "HEAD")
    _git(local, "clean", "-fd")
    assert _git(local, "status", "--porcelain", "--untracked-files=all").stdout == ""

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
    assert guard_diff.returncode == 0
    _git(local, "rebase", "origin/main")
    _git(local, "push", "origin", "HEAD:main")

    verify = tmp_path / "verify"
    _git(tmp_path, "clone", "--branch", "main", str(origin), str(verify))
    assert (verify / "data/financial_db/nand_kpi_observations.json").read_text(encoding="utf-8") == '{"observations": ["v2"]}\n'
    assert (verify / "data/financial_db/nand_kpi_collection_state.json").read_text(encoding="utf-8") == '{"generated_at": "t1"}\n'
    assert (verify / "site/public/api/v1/index.json").read_text(encoding="utf-8") == '{"generated_at": "t0"}\n'
    assert not (verify / "site/public/api/v3/financial-database/index.json").exists()
    assert (verify / "README.md").read_text(encoding="utf-8") == "concurrent upstream commit\n"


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
