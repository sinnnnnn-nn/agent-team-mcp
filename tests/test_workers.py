"""Worker argv builders: read-only review, command allow-lists, anti-recursion flags."""

from __future__ import annotations

import itertools
import json

import pytest

from agent_team_mcp.errors import Rejected
from agent_team_mcp.workers import (
    build_agy_argv,
    build_claude_argv,
    build_deepseek_argv,
    expand_claude_commands,
    worker_env,
)


def test_claude_review_argv():
    assert build_claude_argv(["claude"], mode="review", session_id=None, allowed_commands=[],
                             trust_project_settings=False, max_turns=40, max_budget_usd=None) == [
        "claude", "-p", "--output-format", "stream-json", "--verbose", "--max-turns", "40",
        "--strict-mcp-config", "--disable-slash-commands", "--setting-sources", "user",
        "--tools", "Read,Grep,Glob", "--permission-mode", "dontAsk"]


def test_claude_model_and_effort():
    a = build_claude_argv(["claude"], mode="review", session_id=None, allowed_commands=[],
                          trust_project_settings=False, max_turns=40, max_budget_usd=None,
                          model="opus", effort="xhigh")
    assert a[a.index("--model") + 1] == "opus" and a[a.index("--effort") + 1] == "xhigh"
    b = build_claude_argv(["claude"], mode="review", session_id=None, allowed_commands=[],
                          trust_project_settings=False, max_turns=40, max_budget_usd=None)
    assert "--effort" not in b and "--model" not in b


def test_agy_stream_json_and_effort():
    a = build_agy_argv(["agy"], mode="review", session_id=None, allowed_commands=[],
                       model="gemini-4-neon-xhigh", print_timeout_s=60, prompt="x", effort="high")
    assert a[a.index("--output-format") + 1] == "stream-json"
    assert a[a.index("--model") + 1] == "gemini-4-neon-xhigh" and a[a.index("--effort") + 1] == "high"
    b = build_agy_argv(["agy"], mode="review", session_id=None, allowed_commands=[], model="",
                       print_timeout_s=60, prompt="x")
    assert "--effort" not in b and "--model" not in b


def test_claude_code_argv():
    a = build_claude_argv(["claude"], mode="code", session_id="s1", allowed_commands=["python -m pytest"],
                          trust_project_settings=False, max_turns=60, max_budget_usd=2.0)
    assert a[a.index("--resume") + 1] == "s1" and a[a.index("--max-budget-usd") + 1] == "2.0"
    assert a[a.index("--permission-mode") + 1] == "acceptEdits"
    rules = a[a.index("--allowedTools") + 1:]
    assert rules == ["PowerShell(python -m pytest)", "PowerShell(python -m pytest *)",
                     "Bash(python -m pytest)", "Bash(python -m pytest *)"]


def test_claude_md_appended_when_untrusted(tmp_path):
    md = tmp_path / "CLAUDE.md"
    a = build_claude_argv(["claude"], mode="review", session_id=None, allowed_commands=[],
                          trust_project_settings=False, max_turns=40, max_budget_usd=None, claude_md_path=md)
    assert a[a.index("--append-system-prompt-file") + 1] == str(md)
    b = build_claude_argv(["claude"], mode="review", session_id=None, allowed_commands=[],
                          trust_project_settings=True, max_turns=40, max_budget_usd=None, claude_md_path=md)
    assert "--append-system-prompt-file" not in b


def test_trust_drops_setting_sources():
    a = build_claude_argv(["claude"], mode="code", session_id=None, allowed_commands=[],
                          trust_project_settings=True, max_turns=60, max_budget_usd=None)
    assert "--setting-sources" not in a


@pytest.mark.parametrize("bad", ["", "*", "npm *", "git commit -m x", "git push", "rm -rf x",
                                 "Remove-Item x", "curl http://x", "pwsh -c x", "pytest; rm x",
                                 "python a.py | tee", "GIT  Reset --hard"])
def test_forbidden(bad):
    with pytest.raises(Rejected) as ei:
        expand_claude_commands([bad])
    assert ei.value.reason == "forbidden_command"


def test_never_bypass():
    for mode, trust, sid, cmds in itertools.product(["code", "review"], [True, False], [None, "s"],
                                                    [[], ["python -m pytest"]]):
        argv = build_claude_argv(["c"], mode=mode, session_id=sid, allowed_commands=cmds,
                                 trust_project_settings=trust, max_turns=1, max_budget_usd=None)
        argv += build_agy_argv(["agy"], mode=mode, session_id=sid, allowed_commands=cmds, model="",
                               print_timeout_s=60, prompt="x")
        assert not any("bypassPermissions" in x or "dangerously-skip-permissions" in x for x in argv)


def test_agy_review_argv():
    a = build_agy_argv(["agy"], mode="review", session_id="conv-1", allowed_commands=["python -m pytest"],
                       model="", print_timeout_s=840, prompt="审查 calc.py")
    assert "--mode" not in a  # plan mode is a soft prompt only; review relies on preamble + snapshots
    assert a[a.index("--conversation") + 1] == "conv-1"
    assert "--settings" not in a  # review never pre-approves commands
    assert "--disable-slash-commands" in a and a[-1] == "--print=审查 calc.py"
    assert a[a.index("--print-timeout") + 1] == "840s"


def test_agy_code_argv_exact_rules():
    a = build_agy_argv(["agy"], mode="code", session_id=None, allowed_commands=["python  -m pytest"],
                       model="m", print_timeout_s=10, prompt="-starts-with-dash", add_dirs=["C:\\logs"])
    assert a[a.index("--mode") + 1] == "accept-edits" and "--disable-slash-commands" in a
    assert json.loads(a[a.index("--settings") + 1]) == {"permissions": {"allow": ["command(python -m pytest)"]}}
    assert a[a.index("--add-dir") + 1] == "C:\\logs"
    assert a[a.index("--print-timeout") + 1] == "30s"
    assert a[-1] == "--print=-starts-with-dash"


def test_deepseek_argv():
    a = build_deepseek_argv(["dsh"], permission_mode="workspace-write", session_id="s",
                            add_dirs=["C:\\x", " "], patch_file="p.yml")
    assert a == ["dsh", "--profile", "headless", "--json", "--permission-mode", "workspace-write",
                 "--approval-policy", "never", "--session-id", "s", "--add-dir", "C:\\x", "--patch", "p.yml"]


def test_env(settings):
    assert worker_env(settings, "claude_code")["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert worker_env(settings, "antigravity_agent")["AGENT_TEAM_DEPTH"] == "1"
    assert worker_env(settings, "deepseek_worker")["ELECTRON_RUN_AS_NODE"] == "1"


def test_preamble_requires_foreground_commands():
    from agent_team_mcp.workers import worker_preamble

    with_cmds = worker_preamble(tool="antigravity_agent", mode="code", allowed_paths=["a.py"],
                                allowed_commands=["python -m pytest"], exact_commands=True)
    assert "前台运行" in with_cmds and "不要放到后台" in with_cmds
    no_cmds = worker_preamble(tool="claude_code", mode="review", allowed_paths=[],
                              allowed_commands=[], exact_commands=False)
    assert "前台运行" not in no_cmds
