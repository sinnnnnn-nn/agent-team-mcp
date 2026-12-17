"""Shared fixtures for agent-team-mcp tests."""

from __future__ import annotations

import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

TESTS_DIR = Path(__file__).resolve().parent
FAKE_PATH = str(TESTS_DIR / "fake_worker.py")
FAKE = [sys.executable, FAKE_PATH]
FIX = TESTS_DIR / "fixtures"


def wait_gone(pid: int, timeout: float = 5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid):
            return True
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.1)
    return not psutil.pid_exists(pid)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "仓库 repo"
    repo.mkdir()
    for rel, text in {
        "src/a.py": "a = 1\n",
        "src/b.py": "b = 1\n",
        "素材/测试.txt": "素材\n",
        "docs/readme.md": "# readme\n",
        ".gitignore": "__pycache__/\n",
    }.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo


@pytest.fixture
def settings(tmp_path: Path):
    from agent_team_mcp.config import load_settings

    s = load_settings({"LOCALAPPDATA": str(tmp_path / "local"), "USERPROFILE": str(tmp_path)})
    return replace(
        s,
        claude_cmd=list(FAKE),
        agy_cmd=list(FAKE),
        deepseek_cmd=list(FAKE),
        secrets=("sk-ABCDEF1234567890",),
    )
