"""Mechanical release checks, so no model ever has to review them by hand."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from agent_team_mcp.config import VERSION
from agent_team_mcp.skills import check_skills, default_targets

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_version_is_consistent_everywhere():
    pyproject = re.search(r'^version\s*=\s*"([^"]+)"', _read("pyproject.toml"), re.M).group(1)
    ui_pkg = json.loads(_read("ui/package.json"))["version"]
    main_ts = re.search(r"name:\s*'Agent Team Monitor',\s*version:\s*'([^']+)'", _read("ui/src/main.ts")).group(1)
    assert pyproject == VERSION == ui_pkg == main_ts, (pyproject, VERSION, ui_pkg, main_ts)


def test_built_monitor_matches_current_version():
    # Catches "changed ui/src but forgot to rebuild ui_dist/monitor.html".
    assert VERSION in _read("src/agent_team_mcp/ui_dist/monitor.html")


def test_package_lock_has_no_local_or_extraneous_entries():
    lock = _read("ui/package-lock.json")
    for bad in ('"extraneous": true', '"file:', '"../', "_history/brain"):
        assert bad not in lock, f"ui/package-lock.json contains {bad!r}; reinstall from a clean ui/ dir"


def test_installed_skills_are_in_sync():
    report = check_skills(default_targets())
    installed = {k: v for k, v in report.items() if v.get("installed")}
    if not installed:
        pytest.skip("no SKILL.md installed on this machine")
    stale = [k for k, v in installed.items() if not v.get("in_sync")]
    assert not stale, f"run `agent-team-mcp sync-skills`; stale: {stale}"
