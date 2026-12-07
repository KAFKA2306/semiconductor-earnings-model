from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "src" / "push_earnings_commit_with_retry.sh"


def run_with_fake_git(tmp_path: Path, behavior: str, guard_paths: str = "") -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "git.log"
    state = tmp_path / "state"
    fake_git = bin_dir / "git"
    fake_git.write_text(
        """#!/usr/bin/env bash
set -eu
printf '%s\\n' "$*" >> "$FAKE_GIT_LOG"
case "${FAKE_GIT_BEHAVIOR}:$1" in
  retry:push)
    if [ ! -f "$FAKE_GIT_STATE" ]; then
      touch "$FAKE_GIT_STATE"
      exit 1
    fi
    exit 0
    ;;
  retry:fetch|retry:rebase|retry:diff)
    exit 0
    ;;
  stale:push)
    exit 1
    ;;
  stale:fetch)
    exit 0
    ;;
  stale:diff)
    exit 1
    ;;
  conflict:push)
    exit 1
    ;;
  conflict:fetch)
    exit 0
    ;;
  conflict:rebase)
    if [ "${2:-}" = "--abort" ]; then exit 0; fi
    exit 1
    ;;
  success:push)
    exit 0
    ;;
  *)
    echo "unexpected fake git invocation: $*" >&2
    exit 97
    ;;
esac
""",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "FAKE_GIT_LOG": str(log),
            "FAKE_GIT_STATE": str(state),
            "FAKE_GIT_BEHAVIOR": behavior,
            "PUSH_MAX_ATTEMPTS": "3",
            "PUSH_RETRY_SLEEP_SECONDS": "0",
            "PUSH_GUARD_PATHS": guard_paths,
        }
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    result.git_log = log.read_text(encoding="utf-8").splitlines() if log.exists() else []  # type: ignore[attr-defined]
    return result


def test_rebase_conflict_aborts_and_fails_closed(tmp_path: Path):
    result = run_with_fake_git(tmp_path, "conflict")
    assert result.returncode != 0
    assert result.git_log == [  # type: ignore[attr-defined]
        "push origin HEAD:main",
        "fetch origin main",
        "rebase origin/main",
        "rebase --abort",
    ]
    assert "instead of auto-resolving audited ledger data" in result.stderr


def test_changed_upstream_inputs_fail_closed_before_rebase(tmp_path: Path):
    result = run_with_fake_git(tmp_path, "stale", "data/earnings_ledger/events.ndjson")
    assert result.returncode != 0
    assert result.git_log == [  # type: ignore[attr-defined]
        "push origin HEAD:main",
        "fetch origin main",
        "diff --quiet HEAD^ origin/main -- data/earnings_ledger/events.ndjson",
    ]
    assert "refusing to rebase stale derived data" in result.stderr
