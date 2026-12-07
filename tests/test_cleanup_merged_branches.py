from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "cleanup_merged_branches.py"
SPEC = importlib.util.spec_from_file_location("cleanup_merged_branches", MODULE_PATH)
assert SPEC and SPEC.loader
gc = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gc
SPEC.loader.exec_module(gc)

REPO = "KAFKA2306/semiconductor-earnings-model"


def decision_map(*, branches, open_heads=(), closed_heads=(), default_sha="main-sha"):
    decisions = gc.select_branch_decisions(
        branches=branches,
        default_branch="main",
        default_sha=default_sha,
        open_pr_heads=open_heads,
        closed_pr_heads=closed_heads,
        repo_full_name=REPO,
    )
    return {item.branch: (item.action, item.reason) for item in decisions}


def head(ref: str, sha: str, *, merged: bool, repo: str = REPO):
    return gc.PullRequestHead(
        ref=ref,
        sha=sha,
        merged=merged,
        repo_full_name=repo,
    )


def test_protected_branch_is_never_deleted() -> None:
    result = decision_map(
        branches=[
            gc.Branch("main", "main-sha"),
            gc.Branch("fix/protected", "abc", protected=True),
        ],
        closed_heads=[head("fix/protected", "abc", merged=True)],
    )
    assert result["fix/protected"] == ("keep", "protected")


def test_factory_branch_gc_requires_exact_merge_proof_and_preserves_active_work() -> None:
    """Factory work branches are ephemeral, but never deleted merely by prefix."""
    result = decision_map(
        branches=[
            gc.Branch("main", "main-sha"),
            gc.Branch("factory/merged", "merged-head"),
            gc.Branch("factory/open", "open-head"),
            gc.Branch("factory/unmerged", "unmerged-head"),
            gc.Branch("factory/changed-after-merge", "new-head"),
            gc.Branch("factory/protected", "protected-head", protected=True),
        ],
        open_heads=[head("factory/open", "open-head", merged=False)],
        closed_heads=[
            head("factory/merged", "merged-head", merged=True),
            head("factory/changed-after-merge", "old-head", merged=True),
        ],
    )
    assert result["factory/merged"] == ("delete", "exact_merged_pr_head")
    assert result["factory/open"] == ("keep", "open_pull_request")
    assert result["factory/unmerged"] == ("keep", "no_merge_proof")
    assert result["factory/changed-after-merge"] == ("keep", "no_merge_proof")
    assert result["factory/protected"] == ("keep", "protected")
