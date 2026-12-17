"""Command-line builders for the three headless workers.

Every worker is launched so it cannot become a manager itself:
- AGENT_TEAM_DEPTH is incremented; a nested agent-team-mcp exposes no dispatch tools;
- claude: --strict-mcp-config (no MCP servers) and --disable-slash-commands (no skills);
- agy:    print mode auto-denies MCP calls; --disable-slash-commands (no skills); worker preamble;
- never --dangerously-skip-permissions / bypassPermissions.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, List, Literal, Optional

from agent_team_mcp.config import FORBIDDEN_FIRST_WORDS, FORBIDDEN_GIT_SUBCOMMANDS, Settings
from agent_team_mcp.errors import Rejected

Mode = Literal["code", "review"]
BANNED_ARGS = ("bypassPermissions", "--dangerously-skip-permissions")


def validate_commands(cmds: Iterable[str]) -> List[str]:
    out: List[str] = []
    for raw in cmds:
        cmd = " ".join((raw or "").split())
        words = cmd.lower().split()
        why = None
        if not cmd or "*" in cmd:
            why = "empty or wildcard"
        elif words[0] in FORBIDDEN_FIRST_WORDS:
            why = f"'{words[0]}' is never pre-approved"
        elif words[0] == "git" and len(words) > 1 and words[1] in FORBIDDEN_GIT_SUBCOMMANDS:
            why = f"'git {words[1]}' is never pre-approved"
        elif any(ch in cmd for ch in ";|&><`"):
            why = "shell operators are not allowed"
        if why:
            raise Rejected("forbidden_command", {"command": raw, "why": why})
        out.append(cmd)
    return out


def expand_claude_commands(cmds: Iterable[str]) -> List[str]:
    """Claude on Windows runs commands through PowerShell *or* Bash; allow both spellings."""
    rules: List[str] = []
    for c in validate_commands(cmds):
        rules += [f"PowerShell({c})", f"PowerShell({c} *)", f"Bash({c})", f"Bash({c} *)"]
    return rules


def _assert_safe(argv: List[str]) -> List[str]:
    for a in argv:
        if any(b in a for b in BANNED_ARGS):
            raise AssertionError(f"banned argument in worker argv: {a}")
    return argv


def build_claude_argv(
    base: List[str],
    *,
    mode: Mode,
    session_id: Optional[str],
    allowed_commands: List[str],
    trust_project_settings: bool,
    max_turns: int,
    max_budget_usd: Optional[float],
    model: str = "",
    claude_md_path: Optional[Path] = None,
    effort: str = "",
) -> List[str]:
    # stream-json (+ --verbose, required by the CLI) lets the monitor show progress while the job runs.
    argv = list(base) + ["-p", "--output-format", "stream-json", "--verbose"]
    if session_id:
        argv += ["--resume", session_id]
    argv += ["--max-turns", str(max_turns)]
    if max_budget_usd:
        argv += ["--max-budget-usd", str(max_budget_usd)]
    argv += ["--strict-mcp-config", "--disable-slash-commands"]
    if not trust_project_settings:
        argv += ["--setting-sources", "user"]
        if claude_md_path is not None:
            # --setting-sources user also drops the project CLAUDE.md (verified); re-add it as text only.
            argv += ["--append-system-prompt-file", str(claude_md_path)]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    if mode == "review":
        argv += ["--tools", "Read,Grep,Glob", "--permission-mode", "dontAsk"]
    else:
        argv += ["--permission-mode", "acceptEdits"]
        if allowed_commands:
            argv += ["--allowedTools", *expand_claude_commands(allowed_commands)]
    return _assert_safe(argv)


def build_agy_argv(
    base: List[str],
    *,
    mode: Mode,
    session_id: Optional[str],
    allowed_commands: List[str],
    model: str,
    print_timeout_s: int,
    prompt: str,
    add_dirs: Iterable[str] = (),
    effort: str = "",
) -> List[str]:
    # agy 1.5.29 facts (verified): `--mode plan` is only the "/plan" prompt (no hard read-only) and is
    # ignored with --disable-slash-commands; the default mode still edits files silently; commands and
    # MCP calls are auto-denied in print mode unless allow-listed. So review = default mode + read-only
    # preamble + before/after snapshot (review_modified_files); skills stay disabled in both modes.
    argv = list(base) + ["--output-format", "stream-json", "--disable-slash-commands"]
    if mode == "code":
        argv += ["--mode", "accept-edits"]
    argv += ["--print-timeout", f"{max(30, int(print_timeout_s))}s"]
    if session_id:
        argv += ["--conversation", session_id]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    cmds = validate_commands(allowed_commands) if mode == "code" else []
    if cmds:
        # agy allow-rules match the exact command string only (verified on agy 1.5.29).
        argv += ["--settings", json.dumps({"permissions": {"allow": [f"command({c})" for c in cmds]}},
                                          ensure_ascii=False)]
    for d in add_dirs:
        argv += ["--add-dir", d]
    argv.append(f"--print={prompt}")
    return _assert_safe(argv)


def build_deepseek_argv(
    base: List[str],
    *,
    permission_mode: str,
    session_id: Optional[str],
    add_dirs: Iterable[str] = (),
    patch_file: Optional[str] = None,
) -> List[str]:
    argv = list(base) + [
        "--profile", "headless", "--json",
        "--permission-mode", permission_mode,
        "--approval-policy", "never",
    ]
    if session_id:
        argv += ["--session-id", session_id]
    for d in add_dirs:
        if d.strip():
            argv += ["--add-dir", d.strip()]
    if patch_file:
        argv += ["--patch", patch_file]
    return _assert_safe(argv)


def worker_env(s: Settings, tool: str) -> Dict[str, str]:
    env = {"AGENT_TEAM_DEPTH": str(s.depth + 1)}
    if tool == "claude_code":
        env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
    elif tool == "deepseek_worker":
        env.update(s.deepseek_env)
    return env


def worker_preamble(
    *, tool: str, mode: str, allowed_paths: List[str], allowed_commands: List[str], exact_commands: bool
) -> str:
    lines = [
        "[agent-team] 你是被总经理通过 agent-team MCP 调度的无头员工（"
        f"{tool}，mode={mode}）。",
        "- 不要调用 agent-team 的任何工具，也不要再把任务派给其他 agent；自己完成本任务。",
        "- 不要 git commit / push / reset / checkout，不要删除文件。",
    ]
    if mode == "review":
        lines.append("- 这是只读审查：不要修改任何文件，直接在最终回复里给出结论，不需要等待批准。")
    if exact_commands:
        lines.append("- 终端命令默认会被自动拒绝，一旦被拒本次任务就会直接中断、什么也交不出："
                     "看文件、列目录、搜索请只用文件读取/列目录/搜索类工具，不要用 Get-ChildItem、cat、git status/diff 等命令"
                     + ("；需要的改动内容已经附在任务里。" if mode == "review" else "。"))
    elif allowed_paths:
        lines.append("- 只允许修改这些路径（相对 cwd）：" + "、".join(allowed_paths) + "。其他文件一律不要动。")
    if allowed_commands:
        how = "必须逐字使用下列命令，不要加参数或改写" if exact_commands else "可以运行这些命令（可带参数）"
        lines.append(f"- {how}：" + "；".join(allowed_commands))
        lines.append("- 命令一律在前台运行，等它跑完、拿到退出码和输出再继续；不要放到后台运行，"
                     "也不要在命令还没结束时就交最终回复。最终回复里要贴出命令的真实结果（例如 pytest 的最后一行）。")
    lines.append("- 最终回复写清：改了哪些文件、运行了什么命令及结果、还有什么没做完。")
    return "\n".join(lines) + "\n\n[任务]\n"
