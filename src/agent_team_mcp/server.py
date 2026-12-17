"""agent-team-mcp: one MCP server, two possible managers.

AGENT_TEAM_ROLE decides which workers the connected manager can dispatch:
- antigravity (default): claude_code + deepseek_worker
- claude:                antigravity_agent (local `agy`) + deepseek_worker
- all:                   every worker (debug/tests only)
Always: team_status, job_result, cancel_job, team_monitor (MCP App UI) plus the
app-only _ui_* tools the monitor iframe calls.
If AGENT_TEAM_DEPTH >= 1 the server was started *by a worker*; it registers only
team_status so a worker can never dispatch further workers.
"""

from __future__ import annotations

import asyncio

import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Callable, Dict, List, Literal, Optional

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from agent_team_mcp import procs
from agent_team_mcp.config import AGY_EFFORTS, BUILD_STAMP, CLAUDE_EFFORTS, VERSION, Settings, load_settings
from agent_team_mcp.errors import Rejected
from agent_team_mcp.jobs import Job, JobManager
from agent_team_mcp.jobs import _alive as procs_alive
from agent_team_mcp.live import parse_live_stream_full, read_text, tail_text
from agent_team_mcp.procs import ProcResult, run_worker
from agent_team_mcp.results import parse_agy, parse_claude, parse_deepseek, redact, write_job_logs
from agent_team_mcp.scope import (
    _within,
    build_review_diff,
    compute_changes,
    git_root,
    norm_abs,
    take_snapshot,
    validate_allowed_paths,
)
from agent_team_mcp.sessions import SessionRegistry
from agent_team_mcp.workers import (
    build_agy_argv,
    build_claude_argv,
    build_deepseek_argv,
    validate_commands,
    worker_env,
    worker_preamble,
)

log = logging.getLogger("agent_team_mcp")

ROLE_TOOLS = {
    "antigravity": ["claude_code", "deepseek_worker"],
    "claude": ["antigravity_agent", "deepseek_worker"],
    "all": ["claude_code", "antigravity_agent", "deepseek_worker"],
}


@dataclass
class Prepared:
    argv: List[str]
    stdin_text: str
    env: Dict[str, str]
    parse: Callable[[ProcResult], Dict[str, Any]]


@dataclass
class Request:
    tool: str
    mode: str
    prompt: str
    cwd: Path
    session_id: Optional[str]
    claims: List[str]
    claims_display: List[str]
    commands: List[str]
    timeout_s: int
    task_label: str
    write: bool
    is_git: bool
    build: Callable[["Request", Job, str], Prepared]


def _project_claude_md(cwd: Path) -> Optional[Path]:
    for d in (cwd, *cwd.parents):
        f = d / "CLAUDE.md"
        if f.is_file():
            return f
        if (d / ".git").exists():
            return None
    return None


class Team:
    """Glue between MCP tools, the job manager and the workers."""

    def __init__(self, s: Settings) -> None:
        self.s = s
        self.jobs = JobManager(s)
        self.sessions = SessionRegistry(s.state_dir / "sessions.json", s.rework_limit)
        self.jobs.on_finish.append(self._on_finish)
        self.stale_marked = 0

    def _on_finish(self, job: Job) -> None:
        if job.session_id:
            self.sessions.release(job.session_id)

    # ---------- admission ----------
    async def dispatch(
        self,
        *,
        tool: str,
        mode: str,
        prompt: str,
        cd: str,
        session_id: str,
        allowed_paths: List[str],
        allowed_commands: List[str],
        diff_base: str,
        timeout_seconds: int,
        wait_s: Optional[int],
        task_label: str,
        write: bool,
        build: Callable[[Request, Job, str], Prepared],
        timeout_key: str,
        exclusive: bool = False,
        model: str = "",
        effort: str = "",
    ) -> Dict[str, Any]:
        try:
            if self.s.depth >= 1:
                raise Rejected("nested_dispatch", {"depth": self.s.depth})
            if tool == "claude_code" and effort and effort not in CLAUDE_EFFORTS:
                raise Rejected("bad_effort", {"effort": effort, "allowed": list(CLAUDE_EFFORTS)})
            if tool == "antigravity_agent" and effort and effort not in AGY_EFFORTS:
                raise Rejected("bad_effort", {"effort": effort, "allowed": list(AGY_EFFORTS)})
            cwd = Path(cd)
            if not cd or not cwd.is_absolute() or not cwd.is_dir():
                raise Rejected("bad_cwd", {"cd": cd, "why": "must be an existing absolute directory"})
            commands = validate_commands(allowed_commands or [])
            is_git = await git_root(cwd) is not None
            claims: List[str] = []
            if write:
                if not allowed_paths:
                    raise Rejected("missing_allowed_paths",
                                   {"hint": "write tasks must list the files/dirs (relative to cd) they may change"})
                claims = validate_allowed_paths(cwd, allowed_paths)
                if not is_git:
                    raise Rejected("not_a_git_repo", {"cd": cd})
            sid = session_id.strip() or None
            if sid:
                self.sessions.check_resume(sid, tool=tool, mode=mode, cwd=cd, is_running=self.jobs.is_running)
            full_prompt = prompt
            if mode == "review" and diff_base.strip():
                if not is_git:
                    raise Rejected("not_a_git_repo", {"cd": cd})
                diff = await build_review_diff(cwd, diff_base.strip(), self.s.review_diff_limit)
                full_prompt += f"\n\n[待审查的改动：git diff {diff_base.strip()} + 未跟踪新文件]\n{diff}"
            timeout = timeout_seconds or self.s.timeouts[timeout_key]
            timeout = max(10, min(int(timeout), 3600))
            req = Request(tool=tool, mode=mode, prompt=full_prompt, cwd=cwd, session_id=sid, claims=claims,
                          claims_display=list(allowed_paths) if write else [], commands=commands,
                          timeout_s=timeout, task_label=task_label, write=write, is_git=is_git, build=build)
            job = self.jobs.start(tool=tool, mode=mode, task_label=task_label, cwd=cwd, session_id=sid,
                                  allowed_paths=claims, exclusive=exclusive,
                                  runner=lambda j: self._run(req, j), model=model, effort=effort)
            if sid:
                self.sessions.mark_busy(sid, job.job_id)
        except Rejected as rej:
            self.jobs.emit("dispatch_rejected", tool=tool, mode=mode, model=model, effort=effort,
                           task_label=task_label, cwd=cd, status="rejected", reason=rej.reason, detail=rej.detail)
            return rej.to_dict()
        wait = self.s.default_wait_s if wait_s is None else max(0, min(int(wait_s), self.s.default_wait_s))
        return await self.jobs.wait(job.job_id, wait)

    # ---------- execution ----------
    def _peer_claims(self, job: Job, finished_at: float) -> List[str]:
        """allowed_paths of every job whose run overlapped this one (any instance)."""
        claims: List[str] = []
        for rec in self.jobs._load_records():
            if rec.get("job_id") == job.job_id:
                continue
            start = rec.get("started_at") or 0
            end = rec.get("finished_at") or finished_at
            if start <= finished_at and end >= job.started_at:
                claims += rec.get("allowed_paths") or []
        return claims

    async def _run(self, req: Request, job: Job) -> Dict[str, Any]:
        before = await take_snapshot(req.cwd) if req.is_git else None
        prepared = req.build(req, job, req.prompt)
        sent = prepared.stdin_text or next(
            (a[len("--print="):] for a in prepared.argv if a.startswith("--print=")), req.prompt)
        # Logs exist from the first second so the monitor can follow the worker live.
        try:
            job.log_dir.mkdir(parents=True, exist_ok=True)
            (job.log_dir / "prompt.txt").write_text(redact(sent, self.s.secrets), encoding="utf-8")
        except OSError:  # pragma: no cover - monitoring I/O must not abort dispatch
            log.warning("could not pre-create live prompt log for %s", job.job_id, exc_info=True)
        r = await run_worker(prepared.argv, cwd=req.cwd, stdin_text=prepared.stdin_text, env=prepared.env,
                             timeout_s=req.timeout_s, on_start=lambda pid: self.jobs.set_pid(job, pid),
                             live_stdout_path=job.log_dir / "stdout.txt",
                             live_stderr_path=job.log_dir / "stderr.txt", secrets=self.s.secrets)
        parsed = prepared.parse(r)
        result: Dict[str, Any] = {
            "job_id": job.job_id, "tool": req.tool, "mode": req.mode, "task_label": req.task_label,
            "model": job.model, "effort": job.effort,
            **parsed,
            "worker_status": parsed.get("status"),
            "exit_code": r.exit_code, "duration_s": r.duration_s, "timed_out": r.timed_out,
            "log_dir": str(job.log_dir),
        }
        if before is not None:
            try:
                after = await take_snapshot(req.cwd)
                changed = await compute_changes(before, after)
                peers = self._peer_claims(job, time.time())
                show = lambda keys: sorted(after.display.get(k, k).replace("\\", "/") for k in keys)  # noqa: E731
                mine = {p for p in changed if any(_within(p, c) for c in req.claims)}
                theirs = {p for p in changed - mine if any(_within(p, c) for c in peers)}
                stray = changed - mine - theirs
                result["changed_files"] = show(mine if req.write else set())
                result["concurrent_job_changes"] = show(theirs)
                result["head_moved"] = before.head != after.head
                if req.write:
                    result["out_of_scope_files"] = show(stray)
                else:
                    result["modified_files"] = show(stray)
                status = parsed.get("status")
                if req.write and stray:
                    status = "scope_violation"
                elif result["head_moved"]:
                    status = "head_moved"
                elif not req.write and stray:
                    status = "review_modified_files"
                result["status"] = status
            except Rejected as rej:
                result["scope_check_error"] = rej.to_dict()
        result["ok"] = result["status"] == "success"
        result["SESSION_ID"] = result.get("session_id", "")
        if result.get("session_id"):
            self.sessions.record(session_id=result["session_id"], tool=req.tool, mode=req.mode,
                                 cwd=str(req.cwd), task_label=req.task_label, resumed_from=req.session_id)
        try:
            write_job_logs(job.log_dir, sent, r, result, self.s.secrets)
        except OSError:  # pragma: no cover
            log.exception("could not write logs for %s", job.job_id)
        return result

    # ---------- worker builders ----------
    def build_claude(self, max_turns: int, max_budget_usd: float, trust: bool, model: str, effort: str = ""):
        def build(req: Request, job: Job, prompt: str) -> Prepared:
            pre = worker_preamble(tool=req.tool, mode=req.mode, allowed_paths=req.claims_display,
                                  allowed_commands=req.commands, exact_commands=False)
            argv = build_claude_argv(self.s.claude_cmd, mode=req.mode, session_id=req.session_id,
                                     allowed_commands=req.commands, trust_project_settings=trust,
                                     max_turns=max_turns or self.s.max_turns[req.mode],
                                     max_budget_usd=max_budget_usd or None, model=model.strip(),
                                     claude_md_path=_project_claude_md(req.cwd) if not trust else None,
                                     effort=effort.strip())
            return Prepared(argv, pre + prompt, worker_env(self.s, req.tool), lambda r: parse_claude(r, self.s))
        return build

    def build_agy(self, model: str, effort: str = ""):
        def build(req: Request, job: Job, prompt: str) -> Prepared:
            pre = worker_preamble(tool=req.tool, mode=req.mode, allowed_paths=req.claims_display,
                                  allowed_commands=req.commands, exact_commands=True)
            text = pre + prompt
            add_dirs: List[str] = []
            if len(text) > self.s.inline_prompt_limit:
                job.log_dir.mkdir(parents=True, exist_ok=True)
                task_file = job.log_dir / "task.md"
                task_file.write_text(text, encoding="utf-8")
                add_dirs.append(str(job.log_dir))
                text = (pre + f"完整任务说明在文件 {task_file} 中（UTF-8）。先完整读取该文件，"
                        "再严格按其中要求执行；该文件本身不要修改。")
            argv = build_agy_argv(self.s.agy_cmd, mode=req.mode, session_id=req.session_id,
                                  allowed_commands=req.commands, model=model.strip(),
                                  print_timeout_s=req.timeout_s - 30, prompt=text, add_dirs=add_dirs,
                                  effort=effort.strip())
            return Prepared(argv, "", worker_env(self.s, req.tool), lambda r: parse_agy(r, self.s))
        return build

    def build_deepseek(self, permission_mode: str, add_dirs: List[str], model: str, return_all_events: bool):
        def build(req: Request, job: Job, prompt: str) -> Prepared:
            patch = None
            if model.strip():
                job.log_dir.mkdir(parents=True, exist_ok=True)
                patch_path = job.log_dir / "dsh_model.yml"
                provider = os.environ.get("DSH_PROVIDER", "deepseek-official").strip()
                patch_path.write_text(
                    f"- id: agent-default-model\n  config:\n    provider: {provider}\n    model: {model.strip()}\n",
                    encoding="utf-8")
                patch = str(patch_path)
            pre = worker_preamble(tool=req.tool, mode=req.mode, allowed_paths=req.claims_display,
                                  allowed_commands=[], exact_commands=False)
            argv = build_deepseek_argv(self.s.deepseek_cmd, permission_mode=permission_mode,
                                       session_id=req.session_id, add_dirs=add_dirs, patch_file=patch)
            return Prepared(argv, pre + prompt, worker_env(self.s, req.tool),
                            lambda r: parse_deepseek(r, self.s, return_all_events=return_all_events))
        return build

    # ---------- status ----------
    @staticmethod
    def _cmd_info(cmd: List[str]) -> Dict[str, Any]:
        return {"argv0": cmd, "exists": Path(cmd[0]).exists()}

    @staticmethod
    def _skills() -> Any:
        try:
            from agent_team_mcp.skills import check_skills
            return check_skills()
        except Exception as exc:  # pragma: no cover
            return {"error": str(exc)}

    def status(self, tools: List[str]) -> Dict[str, Any]:
        cmd_info = self._cmd_info
        skills = self._skills()
        return {
            "version": VERSION, "build_stamp": BUILD_STAMP, "role": self.s.role, "depth": self.s.depth,
            "nested": self.s.depth >= 1, "tools": tools, "server_pid": os.getpid(),
            "claude_cmd": cmd_info(self.s.claude_cmd), "agy_cmd": cmd_info(self.s.agy_cmd),
            "deepseek_cmd": cmd_info(self.s.deepseek_cmd),
            "job_object_available": procs.JOB_OBJECT_AVAILABLE,
            "timeouts": self.s.timeouts, "client_timeout": self.s.client_timeout,
            "default_wait_s": self.s.default_wait_s, "max_concurrent_jobs": self.s.max_concurrent_jobs,
            "state_dir": str(self.s.state_dir), "stale_marked_at_startup": self.stale_marked,
            "skills": skills,
            "tier_boost": self.s.tier_boost, "model_defaults": self.s.model_defaults_view(),
            **self.jobs.status(),
        }

    # ---------- monitor (MCP App) ----------
    def ui_snapshot(self, focus_job_id: str = "", limit_events: int = 80, limit_recent: int = 30) -> Dict[str, Any]:
        limit_events = max(0, min(int(limit_events), 500))
        limit_recent = max(0, min(int(limit_recent), 200))
        return {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "focus_job_id": focus_job_id or "",
            "server": {
                "version": VERSION, "build_stamp": BUILD_STAMP, "role": self.s.role, "server_pid": os.getpid(),
                "max_concurrent_jobs": self.s.max_concurrent_jobs, "tier_boost": self.s.tier_boost,
                "model_defaults": self.s.model_defaults_view(),
                "workers": {"claude": self._cmd_info(self.s.claude_cmd), "agy": self._cmd_info(self.s.agy_cmd),
                            "deepseek": self._cmd_info(self.s.deepseek_cmd)},
                "skills": self._skills(), "state_dir": str(self.s.state_dir),
            },
            "running": self.jobs.ui_running(),
            "recent": self.jobs.ui_recent(limit_recent),
            "events": self.jobs.feed.recent(limit_events),
            "usage": self.jobs.usage(),
        }

    def ui_job_detail(self, job_id: str, max_events: int = 300) -> Dict[str, Any]:
        rec = self.jobs.record(job_id)
        if rec is None:
            return Rejected("unknown_job", {"job_id": job_id}).to_dict()
        rec = dict(rec)
        res = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        rec["other_instance"] = rec.get("server_pid") != self.jobs.server_pid
        cwd_str = str(rec.get("cwd") or "")
        repo_root = cwd_str
        if cwd_str:
            p = Path(cwd_str)
            for parent in (p, *p.parents):
                if (parent / ".git").exists():
                    repo_root = str(parent)
                    break
        rec["repo_root"] = repo_root
        if rec.get("status") == "running":
            started = rec.get("started_at") or time.time()
            rec["elapsed_s"] = round(time.time() - started, 1)
            rec["alive"] = procs_alive(rec.get("pid"))
        else:
            rec["ok"] = bool(res.get("ok", rec.get("status") == "success"))
            rec["summary"] = res.get("summary", "")
            rec["exit_code"] = res.get("exit_code")
            rec["num_turns"] = res.get("num_turns")
            rec["cost_usd"] = res.get("cost_usd_cumulative", res.get("cost_usd"))
            started, finished = rec.get("started_at"), rec.get("finished_at")
            dur = res.get("duration_s")
            if dur is None and started and finished:
                dur = round(finished - started, 1)
            rec["duration_s"] = dur
            rec["changed_files"] = res.get("changed_files") or []
            rec["out_of_scope_files"] = res.get("out_of_scope_files") or []
            rec["modified_files"] = res.get("modified_files") or []
            rec["concurrent_job_changes"] = res.get("concurrent_job_changes") or []
            rec["head_moved"] = bool(res.get("head_moved", False))
            rec["permission_denials"] = res.get("permission_denials") or []
            rec["errors"] = res.get("errors") or []
            if res.get("quota_signal"):
                rec["quota_signal"] = res.get("quota_signal")
            if res.get("rate_limit_signal"):
                rec["rate_limit_signal"] = res.get("rate_limit_signal")
        log_dir = Path(rec.get("log_dir") or "")
        tool = str(rec.get("tool") or "")
        has_logs = bool(rec.get("log_dir")) and log_dir.is_dir()
        stream = (parse_live_stream_full(log_dir, tool, max(0, min(int(max_events), 2000)))
                  if has_logs else {"events": [], "total": 0, "stdout_bytes": 0})
        return {
            "ok": True,
            "job": rec,
            "prompt": read_text(log_dir / "prompt.txt") if has_logs else "",
            "stream_events": stream["events"],
            "total_stream_events": stream["total"],
            "stdout_bytes": stream["stdout_bytes"],
            "stderr_tail": tail_text(log_dir / "stderr.txt") if has_logs else "",
            "raw_tail": tail_text(log_dir / "stdout.txt") if has_logs else "",
        }


# ---------------- MCP wiring ----------------

PromptArg = Annotated[str, Field(description="Task instruction for the worker.")]
CdArg = Annotated[str, Field(description="Absolute path of the workspace directory.")]
SessionArg = Annotated[str, Field(description="SESSION_ID from a previous call of the SAME tool, cd and mode family. "
                                              "Leave empty for a fresh session (always fresh for reviews of others' code).")]
PathsArg = Annotated[List[str], Field(description="Write tasks: files/dirs relative to cd the worker may change. "
                                                  "Required for writes; changes elsewhere are reported as scope_violation.")]
CmdsArg = Annotated[List[str], Field(description="Commands the worker may run without asking, e.g. 'python -m pytest'. "
                                                 "No wildcards, no shell operators, no rm/git commit/push/etc.")]
DiffArg = Annotated[str, Field(description="Review only: git ref (e.g. checkpoint commit); the server appends "
                                           "`git diff <ref>` plus untracked files to the prompt.")]
TimeoutArg = Annotated[int, Field(description="Worker hard timeout in seconds (0 = default for this tool/mode).",
                                  ge=0, le=3600)]
WaitArg = Annotated[Optional[int], Field(description="Seconds to block before returning {status:'running', job_id}. "
                                                     "Default/maximum = client timeout - 60. Use job_result to collect.")]
LabelArg = Annotated[str, Field(description="Short human label shown in team_status.")]
ModelArg = Annotated[str, Field(description="Optional model override (empty = normal default for this tool/mode, "
                                            "see team_status.model_defaults).")]
EffortArg = Annotated[str, Field(description="Optional thinking-effort override for this call only "
                                             "(claude: low|medium|high|xhigh|max). Empty = normal default + tier_boost.")]

APP_URI = "ui://agent-team/monitor.html"
APP_MIME = "text/html;profile=mcp-app"
FALLBACK_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Agent Team Monitor</title>
<style>body{font:14px system-ui,sans-serif;margin:16px;color:#ddd;background:#1e1e1e}code{color:#9cdcfe}</style>
</head><body>
<h3>Agent Team Monitor</h3>
<p>监控前端未打包（缺少 <code>ui_dist/monitor.html</code>）。请构建 <code>ui/</code> 后重启 agent-team-mcp，
或设置环境变量 <code>AGENT_TEAM_UI_HTML</code> 指向 monitor.html。</p>
<p>在此期间可调用 <code>team_status</code> 查看实时任务。</p>
</body></html>
"""


def load_monitor_html() -> str:
    """AGENT_TEAM_UI_HTML file, then the packaged ui_dist/monitor.html, then a built-in page (never empty)."""
    candidates = []
    override = os.environ.get("AGENT_TEAM_UI_HTML", "").strip()
    if override:
        candidates.append(Path(override))
    candidates.append(Path(__file__).resolve().parent / "ui_dist" / "monitor.html")
    for path in candidates:
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                if text.strip():
                    return text
        except OSError:
            continue
    return FALLBACK_HTML


def build_server(s: Optional[Settings] = None) -> MCPServer:
    s = s or load_settings()
    team = Team(s)
    tools: List[str] = ["team_status"] if s.depth >= 1 else list(ROLE_TOOLS[s.role]) + [
        "team_status", "job_result", "cancel_job", "team_monitor"]

    @asynccontextmanager
    async def lifespan(_app):
        team.stale_marked = team.jobs.mark_stale_on_startup()
        team.jobs.prune_logs()
        log.info("agent-team-mcp %s (%s) role=%s depth=%s pid=%s tools=%s", VERSION, BUILD_STAMP,
                 s.role, s.depth, os.getpid(), tools)
        try:
            yield {}
        finally:
            await team.jobs.shutdown()

    manager = {"antigravity": "Antigravity", "claude": "Claude Code", "all": "the manager"}[s.role]
    instructions = (
        f"Agent team workers for {manager}. Dispatch tools return a structured result, or "
        "{status:'running', job_id} after wait_s; collect with job_result. Check team_status before claiming "
        "anything is running. Write tasks need allowed_paths inside a git repo."
        if s.depth == 0 else
        "You are a worker launched by agent-team-mcp. Dispatching further workers is disabled."
    )
    mcp = MCPServer("agent-team-mcp", version=VERSION, instructions=instructions, lifespan=lifespan)

    @mcp.tool(name="team_status", description=(
        "Real process-level status: version/build, role, running jobs with live PIDs (from every agent-team "
        "instance on this machine), the last 20 finished jobs, cross-instance 5h/7d usage ledger (jobs, duration_s, "
        "Claude cost_usd & claude_quota, agy tokens, quota_exhausted, rate_limited, Claude/agy share), worker command "
        "paths and skill sync state."))
    async def team_status() -> Dict[str, Any]:
        # agy_quota may spawn `agy usage --json` (up to 15s); keep it off the event loop.
        return await asyncio.to_thread(team.status, tools)

    if s.depth >= 1:
        return mcp

    @mcp.tool(name="job_result", description=(
        "Get a job's result. wait_s>0 blocks up to that long (capped at client timeout - 60) for it to finish."))
    async def job_result(
        job_id: Annotated[str, Field(description="job_id returned by a dispatch tool or team_status.")],
        wait_s: Annotated[int, Field(description="Seconds to wait for completion (0 = return immediately).", ge=0)] = 0,
    ) -> Dict[str, Any]:
        try:
            return await team.jobs.wait(job_id, min(wait_s, s.default_wait_s))
        except Rejected as rej:
            return rej.to_dict()

    @mcp.tool(name="cancel_job", description="Cancel a running job started by this manager; kills its whole process tree.")
    async def cancel_job(job_id: Annotated[str, Field(description="job_id to cancel.")]) -> Dict[str, Any]:
        try:
            return await team.jobs.cancel(job_id)
        except Rejected as rej:
            return rej.to_dict()

    # ----- MCP App: live monitor (SEP-1865 + com.google.antigravity/ui) -----
    @mcp.resource(APP_URI, name="Agent Team Monitor", mime_type=APP_MIME, meta={"ui": {"prefersBorder": False}})
    def monitor_html() -> str:
        return load_monitor_html()

    @mcp.tool(name="team_monitor", description=(
        "Open the live Agent Team Monitor (running jobs, live worker stream, recent results, MCP events). "
        "Returns the same snapshot the UI shows."),
        meta={
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Agent Team Monitor", "hideFloatingComposer": True},
                    {"type": "global", "title": "Agent Team"},
                ]
            },
        })
    async def team_monitor(
        job_id: Annotated[str, Field(description="Optional job_id to focus in the monitor UI.")] = "",
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(team.ui_snapshot, focus_job_id=job_id)

    app_only = {"ui": {"visibility": ["app"]}}

    @mcp.tool(name="_ui_snapshot", description="Monitor UI only: full live snapshot.", meta=app_only)
    async def _ui_snapshot(
        limit_events: Annotated[int, Field(ge=0, le=500)] = 80,
        limit_recent: Annotated[int, Field(ge=0, le=200)] = 30,
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(team.ui_snapshot, limit_events=limit_events, limit_recent=limit_recent)

    @mcp.tool(name="_ui_job_detail", description="Monitor UI only: one job's prompt, live stream and log tails.",
              meta=app_only)
    async def _ui_job_detail(job_id: str, max_events: Annotated[int, Field(ge=0, le=2000)] = 300) -> Dict[str, Any]:
        return team.ui_job_detail(job_id, max_events)

    @mcp.tool(name="_ui_cancel_job", description="Monitor UI only: cancel a running job of this manager.",
              meta=app_only)
    async def _ui_cancel_job(job_id: str) -> Dict[str, Any]:
        try:
            return await team.jobs.cancel(job_id)
        except Rejected as rej:
            return rej.to_dict()

    if "claude_code" in tools:
        @mcp.tool(name="claude_code", description=(
            "Delegate senior engineering or code review to Claude Code CLI (headless). "
            "mode='review' (default): truly read-only (Read/Grep/Glob only), pass diff_base to review a change, "
            "always use a fresh session for reviewing others' work. mode='code': edits files inside allowed_paths "
            "(required), may run allowed_commands. Returns status, summary, changed_files, out_of_scope_files, "
            "permission_denials, SESSION_ID, log_dir."))
        async def claude_code(
            PROMPT: PromptArg,
            cd: CdArg,
            mode: Annotated[Literal["review", "code"], Field(description="'review' read-only or 'code' write.")] = "review",
            SESSION_ID: SessionArg = "",
            model: ModelArg = "",
            allowed_paths: PathsArg = [],
            allowed_commands: CmdsArg = [],
            diff_base: DiffArg = "",
            timeout_seconds: TimeoutArg = 0,
            wait_s: WaitArg = None,
            max_turns: Annotated[int, Field(description="0 = default (code 60, review 40).", ge=0)] = 0,
            max_budget_usd: Annotated[float, Field(description="0 = no budget cap.", ge=0)] = 0,
            trust_project_settings: Annotated[bool, Field(description=(
                "Load the repo's .claude settings/hooks. Only when the boss said this repo is theirs."))] = False,
            task_label: LabelArg = "",
            effort: EffortArg = "",
        ) -> Dict[str, Any]:
            eff_model, eff_effort = s.effective_claude(mode, model, effort)
            return await team.dispatch(
                tool="claude_code", mode=mode, prompt=PROMPT, cd=cd, session_id=SESSION_ID,
                allowed_paths=allowed_paths, allowed_commands=allowed_commands, diff_base=diff_base,
                timeout_seconds=timeout_seconds, wait_s=wait_s, task_label=task_label, write=mode == "code",
                build=team.build_claude(max_turns, max_budget_usd, trust_project_settings, eff_model, eff_effort),
                timeout_key="claude_code" if mode == "code" else "claude_review",
                model=eff_model, effort=eff_effort)

    if "antigravity_agent" in tools:
        @mcp.tool(name="antigravity_agent", description=(
            "Delegate work to the local Antigravity CLI (`agy -p`, Gemini models). Runs ONE job at a time "
            "machine-wide (rejected: worker_busy otherwise). mode='review' (default) uses agy plan mode (no file "
            "edits); mode='code' uses accept-edits inside allowed_paths (required). allowed_commands must be the "
            "EXACT command strings agy will run (agy matches them literally). Denied tool calls are reported as "
            "status='permission_denied' with permission_denials."))
        async def antigravity_agent(
            PROMPT: PromptArg,
            cd: CdArg,
            mode: Annotated[Literal["review", "code"], Field(description="'review' plan-mode or 'code' write.")] = "review",
            SESSION_ID: SessionArg = "",
            model: ModelArg = "",
            allowed_paths: PathsArg = [],
            allowed_commands: CmdsArg = [],
            diff_base: DiffArg = "",
            timeout_seconds: TimeoutArg = 0,
            wait_s: WaitArg = None,
            task_label: LabelArg = "",
            effort: EffortArg = "",
        ) -> Dict[str, Any]:
            eff_model, eff_effort = s.effective_agy(mode, model, effort)
            return await team.dispatch(
                tool="antigravity_agent", mode=mode, prompt=PROMPT, cd=cd, session_id=SESSION_ID,
                allowed_paths=allowed_paths, allowed_commands=allowed_commands, diff_base=diff_base,
                timeout_seconds=timeout_seconds, wait_s=wait_s, task_label=task_label, write=mode == "code",
                build=team.build_agy(eff_model, eff_effort), exclusive=True,
                timeout_key="agy_code" if mode == "code" else "agy_review",
                model=eff_model, effort=eff_effort)

    if "deepseek_worker" in tools:
        @mcp.tool(name="deepseek_worker", description=(
            "Delegate well-scoped, mechanical coding (boilerplate, simple tests, docstrings, config edits) to "
            "DeepSeek Harness (headless). Write modes need allowed_paths inside a git repo; changes outside are "
            "reported as scope_violation. Pass SESSION_ID (same cd) to continue a session."))
        async def deepseek_worker(
            PROMPT: PromptArg,
            cd: CdArg,
            permission_mode: Annotated[
                Literal["read-only", "workspace-write", "danger-full-access"],
                Field(description="Sandbox policy (default workspace-write)."),
            ] = "workspace-write",
            SESSION_ID: SessionArg = "",
            model: ModelArg = "",
            add_dirs: Annotated[List[str], Field(description="Extra writable absolute dirs (not scope-checked).")] = [],
            allowed_paths: PathsArg = [],
            return_all_events: Annotated[bool, Field(description="Include raw NDJSON events (debug).")] = False,
            timeout_seconds: TimeoutArg = 0,
            wait_s: WaitArg = None,
            task_label: LabelArg = "",
        ) -> Dict[str, Any]:
            write = permission_mode != "read-only"
            return await team.dispatch(
                tool="deepseek_worker", mode="code" if write else "review", prompt=PROMPT, cd=cd,
                session_id=SESSION_ID, allowed_paths=allowed_paths, allowed_commands=[], diff_base="",
                timeout_seconds=timeout_seconds, wait_s=wait_s, task_label=task_label, write=write,
                build=team.build_deepseek(permission_mode, add_dirs, model, return_all_events),
                timeout_key="deepseek", model=model.strip())

    return mcp


def _setup_logging(s: Settings) -> None:
    root = logging.getLogger("agent_team_mcp")
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(process)d %(levelname)s %(name)s: %(message)s")
    err = logging.StreamHandler(sys.stderr)
    err.setFormatter(fmt)
    root.addHandler(err)
    try:
        s.state_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(s.state_dir / "server.log", encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:  # pragma: no cover
        pass


def run() -> None:
    """Start the server over stdio (stdout carries JSON-RPC only)."""
    s = load_settings()
    _setup_logging(s)
    build_server(s).run(transport="stdio")


if __name__ == "__main__":
    run()
