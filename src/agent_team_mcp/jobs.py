"""Job manager: admission control, background execution, persistence, cleanup.

Jobs run as asyncio tasks independent of the MCP request that started them, so a
client-side timeout never kills the work. Records live in
`state_dir/jobs/<job_id>.json`; admission checks also read records written by
other live agent-team-mcp instances (e.g. one started by Antigravity and one by
Claude Code), so path conflicts and exclusive workers are enforced machine-wide.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

import psutil

from agent_team_mcp.agy_quota import get_agy_quota
from agent_team_mcp.config import Settings
from agent_team_mcp.errors import Rejected
from agent_team_mcp.live import EventFeed, summarize_live_stream
from agent_team_mcp.scope import overlaps
from agent_team_mcp.usage import compute_usage

log = logging.getLogger("agent_team_mcp.jobs")

TERMINAL = {"success", "failed", "timeout", "bad_output", "cancelled", "error", "permission_denied",
            "scope_violation", "head_moved", "review_modified_files", "aborted_by_restart",
            "quota_exhausted", "rate_limited"}


def _proc_identity(pid: int) -> Optional[float]:
    try:
        return psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def _alive(pid: Optional[int], created: Optional[float] = None) -> bool:
    if not pid:
        return False
    ident = _proc_identity(pid)
    if ident is None:
        return False
    return created is None or abs(ident - created) < 1.0


@dataclass
class Job:
    job_id: str
    tool: str
    mode: str
    task_label: str
    cwd: Path
    session_id: Optional[str]
    allowed_paths: List[str]
    exclusive: bool
    started_at: float
    log_dir: Path
    pid: Optional[int] = None
    status: str = "running"
    result: Optional[Dict[str, Any]] = None
    finished_at: Optional[float] = None
    concurrent_ids: Set[str] = field(default_factory=set)
    task: Optional[asyncio.Task] = None
    model: str = ""
    effort: str = ""


class JobManager:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.jobs: Dict[str, Job] = {}
        self.jobs_dir = settings.state_dir / "jobs"
        self.locks_dir = settings.state_dir / "locks"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        self.server_pid = os.getpid()
        self.server_created = _proc_identity(self.server_pid)
        self.on_finish: List[Callable[[Job], None]] = []
        self.feed = EventFeed(settings.state_dir, settings.secrets)

    def emit(self, kind: str, job: Optional[Job] = None, **extra: Any) -> None:
        """Write one MCP interaction event to the shared feed (never raises)."""
        fields: Dict[str, Any] = {}
        if job is not None:
            fields = {"job_id": job.job_id, "tool": job.tool, "mode": job.mode, "model": job.model,
                      "effort": job.effort, "task_label": job.task_label, "cwd": str(job.cwd)}
        fields.update(extra)
        self.feed.append(kind, server_pid=self.server_pid, role=self.s.role, **fields)

    # ---------- persistence ----------
    def _record(self, job: Job) -> Dict[str, Any]:
        return {
            "job_id": job.job_id, "tool": job.tool, "mode": job.mode, "task_label": job.task_label,
            "cwd": str(job.cwd), "session_id": job.session_id, "allowed_paths": job.allowed_paths,
            "exclusive": job.exclusive, "started_at": job.started_at, "finished_at": job.finished_at,
            "pid": job.pid, "status": job.status, "result": job.result, "log_dir": str(job.log_dir),
            "concurrent_ids": sorted(job.concurrent_ids), "model": job.model, "effort": job.effort,
            "server_pid": self.server_pid, "server_created": self.server_created,
        }

    def _persist(self, job: Job) -> None:
        path = self.jobs_dir / f"{job.job_id}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._record(job), ensure_ascii=False, default=str), encoding="utf-8")
        os.replace(tmp, path)

    def _load_records(self) -> List[Dict[str, Any]]:
        out = []
        for p in self.jobs_dir.glob("*.json"):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def _foreign_running(self, records: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        recs = self._load_records() if records is None else records
        return [
            r for r in recs
            if isinstance(r, dict)
            and r.get("status") == "running"
            and r.get("server_pid") != self.server_pid
            and _alive(r.get("server_pid"), r.get("server_created"))
        ]

    # ---------- exclusive worker lock ----------
    def _lock_path(self, tool: str) -> Path:
        return self.locks_dir / f"{tool}.lock"

    def _acquire(self, tool: str, job_id: str) -> None:
        path = self._lock_path(tool)
        for _ in range(2):
            try:
                fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    holder = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    holder = {}
                holder_job = holder.get("job_id")
                own = self.jobs.get(holder_job) if holder_job else None
                still = (own is not None and own.status == "running") or (
                    own is None and holder.get("server_pid") != self.server_pid
                    and _alive(holder.get("server_pid"), holder.get("server_created")))
                if still:
                    raise Rejected("worker_busy", {"tool": tool, "job_id": holder_job,
                                                   "hint": "this worker runs one job at a time; poll job_result"})
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"job_id": job_id, "server_pid": self.server_pid,
                           "server_created": self.server_created}, fh)
            return
        raise Rejected("worker_busy", {"tool": tool})

    def _release(self, job: Job) -> None:
        if not job.exclusive:
            return
        path = self._lock_path(job.tool)
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("job_id") == job.job_id:
                path.unlink()
        except (OSError, json.JSONDecodeError):
            pass

    # ---------- lifecycle ----------
    def running(self) -> List[Job]:
        return [j for j in self.jobs.values() if j.status == "running"]

    def is_running(self, job_id: str) -> bool:
        j = self.jobs.get(job_id)
        if j is not None:
            return j.status == "running"
        rec = self._read(job_id)
        return bool(rec and rec.get("status") == "running"
                    and _alive(rec.get("server_pid"), rec.get("server_created")))

    def start(
        self,
        *,
        tool: str,
        mode: str,
        task_label: str,
        cwd: Path,
        session_id: Optional[str],
        allowed_paths: List[str],
        runner: Callable[[Job], Awaitable[Dict[str, Any]]],
        exclusive: bool = False,
        model: str = "",
        effort: str = "",
    ) -> Job:
        """Synchronous admission + registration (no await between check and register)."""
        own = self.running()
        foreign = self._foreign_running()
        total = len(own) + len(foreign)
        if total >= self.s.max_concurrent_jobs:
            raise Rejected("capacity", {
                "running": [j.job_id for j in own] + [r["job_id"] for r in foreign],
                "limit": self.s.max_concurrent_jobs})
        others = [(j.job_id, j.allowed_paths) for j in own] + [(r["job_id"], r.get("allowed_paths") or []) for r in foreign]
        for other_id, paths in others:
            for a in allowed_paths:
                for b in paths:
                    if overlaps(a, b):
                        raise Rejected("path_conflict", {"job_id": other_id, "path": a, "held": b})
        job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        if exclusive:
            self._acquire(tool, job_id)
        job = Job(
            job_id=job_id, tool=tool, mode=mode, task_label=task_label, cwd=cwd, session_id=session_id,
            allowed_paths=list(allowed_paths), exclusive=exclusive, started_at=time.time(),
            log_dir=self.s.state_dir / "logs" / time.strftime("%Y%m%d") / job_id,
            model=model, effort=effort,
        )
        peers = {j.job_id for j in own} | {r["job_id"] for r in foreign}
        job.concurrent_ids |= peers
        for j in own:
            j.concurrent_ids.add(job_id)
        self.jobs[job_id] = job
        self._persist(job)
        self.emit("job_started", job, status="running",
                  detail={"allowed_paths": job.allowed_paths, "session_id": session_id or "",
                          "exclusive": exclusive, "log_dir": str(job.log_dir)})
        job.task = asyncio.create_task(self._run(job, runner), name=f"job-{job_id}")
        # A task cancelled before its first step never runs _run's handlers; finalize it here.
        job.task.add_done_callback(lambda _t, job=job: self._finalize(
            job, {"ok": False, "status": "cancelled", "summary": "cancelled before start"}))
        return job

    def set_pid(self, job: Job, pid: int) -> None:
        job.pid = pid
        self._persist(job)
        self.emit("job_pid", job, status="running", detail={"pid": pid})

    async def _run(self, job: Job, runner: Callable[[Job], Awaitable[Dict[str, Any]]]) -> None:
        try:
            result = await runner(job)
        except asyncio.CancelledError:
            result = {"ok": False, "status": "cancelled", "summary": "cancelled by cancel_job or server shutdown"}
        except Rejected as rej:
            result = rej.to_dict()
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("job %s crashed", job.job_id)
            result = {"ok": False, "status": "error", "summary": f"{type(exc).__name__}: {exc}"}
        self._finalize(job, result)

    def _finalize(self, job: Job, result: Dict[str, Any]) -> None:
        if job.finished_at is not None:
            return
        result.setdefault("job_id", job.job_id)
        job.result = result
        job.status = str(result.get("status", "error"))
        if job.status == "running":  # never leave a finished job looking alive
            job.status = "error"
        job.finished_at = time.time()
        self._release(job)
        try:
            self._persist(job)
        except OSError:  # pragma: no cover
            log.exception("persist failed for %s", job.job_id)
        self.emit("job_cancelled" if job.status == "cancelled" else "job_finished", job, status=job.status,
                  reason=str(result.get("reason", "") or ""),
                  detail={"ok": bool(result.get("ok")), "exit_code": result.get("exit_code"),
                          "duration_s": result.get("duration_s"),
                          "summary": str(result.get("summary", "") or "")[:300]})
        for cb in self.on_finish:
            try:
                cb(job)
            except Exception:  # pragma: no cover
                log.exception("on_finish callback failed")

    def _read(self, job_id: str) -> Optional[Dict[str, Any]]:
        try:
            return json.loads((self.jobs_dir / f"{job_id}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _running_view(self, job: Job) -> Dict[str, Any]:
        return {
            "job_id": job.job_id, "status": "running", "tool": job.tool, "mode": job.mode,
            "task_label": job.task_label, "pid": job.pid, "alive": _alive(job.pid),
            "elapsed_s": round(time.time() - job.started_at, 1),
            "hint": "still running; call job_result(job_id, wait_s=...) later",
        }

    def result(self, job_id: str) -> Dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is not None:
            return job.result if job.status != "running" and job.result else self._running_view(job)
        rec = self._read(job_id)
        if rec is None:
            raise Rejected("unknown_job", {"job_id": job_id})
        if rec.get("status") == "running":
            return {"job_id": job_id, "status": "running", "owned_by_server_pid": rec.get("server_pid"),
                    "pid": rec.get("pid"), "alive": _alive(rec.get("pid"))}
        return rec.get("result") or {"job_id": job_id, "status": rec.get("status")}

    async def wait(self, job_id: str, wait_s: float) -> Dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is None or job.task is None:
            return self.result(job_id)
        if not job.task.done() and wait_s > 0:
            # asyncio.wait never cancels the job, even if this waiter is cancelled.
            await asyncio.wait({job.task}, timeout=wait_s)
        return self.result(job_id)

    async def cancel(self, job_id: str) -> Dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is None:
            rec = self._read(job_id)
            if rec is None:
                raise Rejected("unknown_job", {"job_id": job_id})
            if rec.get("status") == "running":
                raise Rejected("not_owned", {"job_id": job_id, "server_pid": rec.get("server_pid"),
                                             "hint": "cancel it from the manager that started it"})
            return rec.get("result") or {"job_id": job_id, "status": rec.get("status")}
        if job.task is not None and not job.task.done():
            job.task.cancel()
            await asyncio.wait({job.task}, timeout=20)
        return self.result(job_id)

    def _running_rows(self, *, live: bool = False, records: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        """Running jobs of this instance and of every other live instance."""
        now = time.time()
        rows: List[Dict[str, Any]] = []
        own_records = [self._record(j) for j in self.running()]
        for r in own_records:
            r["other_instance"] = False
        for r in self._foreign_running(records):
            r = dict(r)
            r["other_instance"] = True
            own_records.append(r)
        for r in own_records:
            row = {
                "job_id": r["job_id"], "tool": r.get("tool"), "mode": r.get("mode"),
                "task_label": r.get("task_label"), "model": r.get("model", ""), "effort": r.get("effort", ""),
                "pid": r.get("pid"), "alive": _alive(r.get("pid")), "cwd": r.get("cwd"),
                "elapsed_s": round(now - (r.get("started_at") or now), 1), "session_id": r.get("session_id"),
                "allowed_paths": r.get("allowed_paths"), "server_pid": r.get("server_pid"),
            }
            if r["other_instance"]:
                row["other_instance"] = True
            if live:
                row["other_instance"] = bool(r["other_instance"])
                row["started_at"] = r.get("started_at")
                row["log_dir"] = r.get("log_dir")
                row["live_summary"] = summarize_live_stream(r.get("log_dir"), str(r.get("tool") or ""))
            rows.append(row)
        return rows

    def _done_records(self, records: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        recs = self._load_records() if records is None else records
        done = [r for r in recs if isinstance(r, dict) and r.get("status") != "running" and r.get("job_id")]
        done.sort(key=lambda r: r.get("finished_at") or r.get("started_at") or 0, reverse=True)
        return done

    def usage(self, *, now: Optional[float] = None, records: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Cross-instance 5h/7d usage ledger from state_dir/jobs/*.json."""
        recs = self._load_records() if records is None else records
        data = compute_usage(recs, now=now, is_alive=_alive)
        data["agy_quota"] = get_agy_quota(self.s, now=now)
        return data

    def status(self, recent: int = 20) -> Dict[str, Any]:
        records = self._load_records()
        recent_rows = []
        for r in self._done_records(records)[:recent]:
            res = r.get("result") or {}
            recent_rows.append({
                "job_id": r["job_id"], "tool": r.get("tool"), "mode": r.get("mode"), "status": r.get("status"),
                "model": r.get("model", ""), "effort": r.get("effort", ""),
                "exit_code": res.get("exit_code"), "duration_s": res.get("duration_s"), "log_dir": r.get("log_dir"),
            })
        return {
            "running": self._running_rows(records=records),
            "recent": recent_rows,
            "usage": self.usage(records=records),
        }

    # ---------- monitor views ----------
    def ui_running(self) -> List[Dict[str, Any]]:
        return self._running_rows(live=True)

    def ui_recent(self, limit: int = 30) -> List[Dict[str, Any]]:
        rows = []
        for r in self._done_records()[:max(0, limit)]:
            res = r.get("result") or {}
            started, finished = r.get("started_at"), r.get("finished_at")
            duration = res.get("duration_s")
            if duration is None and started and finished:
                duration = round(finished - started, 1)
            cost = res.get("cost_usd_cumulative", res.get("cost_usd"))
            rows.append({
                "job_id": r["job_id"], "tool": r.get("tool"), "mode": r.get("mode"),
                "task_label": r.get("task_label"), "model": r.get("model", ""), "effort": r.get("effort", ""),
                "status": r.get("status"), "ok": bool(res.get("ok", r.get("status") == "success")),
                "cwd": r.get("cwd"), "started_at": started, "finished_at": finished, "duration_s": duration,
                "exit_code": res.get("exit_code"), "cost_usd": cost, "num_turns": res.get("num_turns"),
                "changed_count": len(res.get("changed_files") or []),
                "out_of_scope_count": len(res.get("out_of_scope_files") or []),
                "denials_count": len(res.get("permission_denials") or []),
                "summary_preview": str(res.get("summary", "") or "")[:240],
                "log_dir": r.get("log_dir"),
            })
        return rows

    def record(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Persisted-style record of a job (own in-memory jobs are fresher than disk)."""
        job = self.jobs.get(job_id)
        if job is not None:
            return self._record(job)
        if not job_id or any(ch in job_id for ch in "/\\:") or ".." in job_id:
            return None
        return self._read(job_id)

    def mark_stale_on_startup(self) -> int:
        n = 0
        for r in self._load_records():
            if r.get("status") != "running":
                continue
            if r.get("server_pid") == self.server_pid:
                continue
            if _alive(r.get("server_pid"), r.get("server_created")):
                continue
            r["status"] = "aborted_by_restart"
            r["result"] = {"ok": False, "status": "aborted_by_restart", "job_id": r["job_id"],
                           "summary": "the MCP server that ran this job exited before it finished"}
            r["finished_at"] = time.time()
            path = self.jobs_dir / f"{r['job_id']}.json"
            path.write_text(json.dumps(r, ensure_ascii=False, default=str), encoding="utf-8")
            n += 1
        for lock in self.locks_dir.glob("*.lock"):
            try:
                holder = json.loads(lock.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                holder = {}
            if not _alive(holder.get("server_pid"), holder.get("server_created")):
                try:
                    lock.unlink()
                except OSError:
                    pass
        return n

    def prune_logs(self) -> int:
        cutoff = time.time() - self.s.log_retention_days * 86400
        removed = 0
        logs = self.s.state_dir / "logs"
        if logs.is_dir():
            for day in logs.iterdir():
                try:
                    if day.is_dir() and day.stat().st_mtime < cutoff:
                        shutil.rmtree(day, ignore_errors=True)
                        removed += 1
                except OSError:
                    continue
        for p in self.jobs_dir.glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                continue
        return removed

    async def shutdown(self) -> None:
        tasks = [j.task for j in self.running() if j.task is not None and not j.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=20)
