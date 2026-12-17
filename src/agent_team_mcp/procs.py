"""Run a worker CLI as an asyncio subprocess inside a Windows Job Object.

Guarantees:
- stdin/stdout/stderr are always pipes (the MCP server's own stdio is never inherited);
- on timeout, cancellation or normal exit the whole process tree is terminated,
  including detached grandchildren (Job Object), with `taskkill /T` as fallback;
- if the server itself dies, KILL_ON_JOB_CLOSE takes the workers down with it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("agent_team_mcp.procs")

try:  # pragma: no cover - import guard
    import win32api
    import win32con
    import win32job

    JOB_OBJECT_AVAILABLE = sys.platform == "win32"
except ImportError:  # pragma: no cover
    JOB_OBJECT_AVAILABLE = False

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class ProcResult:
    pid: int
    exit_code: Optional[int]
    stdout: bytes
    stderr: bytes
    timed_out: bool
    duration_s: float
    job_object: bool


def _create_job_for(pid: int) -> Any:
    """Create a kill-on-close Job Object and assign the process to it. Returns handle or None."""
    if not JOB_OBJECT_AVAILABLE:
        return None
    try:
        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            win32api.CloseHandle(handle)
        return job
    except Exception as exc:  # pragma: no cover - depends on OS state
        log.warning("Job Object unavailable for pid %s: %s", pid, exc)
        return None


def kill_tree(pid: int, job_handle: Any) -> None:
    """Terminate everything in the job; fall back to taskkill /T for the pid tree."""
    if job_handle is not None:
        try:
            win32job.TerminateJobObject(job_handle, 1)
        except Exception as exc:  # pragma: no cover
            log.warning("TerminateJobObject failed: %s", exc)
        try:
            win32api.CloseHandle(job_handle)
        except Exception:  # pragma: no cover
            pass
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
    else:  # pragma: no cover
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class LiveTee:
    """Append worker output to a file as it arrives, with secrets masked.

    Secrets never contain a newline, so everything up to the last newline is safe to
    redact and write at once. An unterminated tail is held back (bounded) only when it
    gets long, keeping just enough bytes that a secret split across chunks is still
    masked. Memory use is bounded by `HOLD_LIMIT` + the longest secret.
    """

    HOLD_LIMIT = 64 * 1024

    def __init__(self, path: Path, secrets: Tuple[str, ...] = ()) -> None:
        self.secrets = tuple(s.encode("utf-8") for s in secrets if s)
        self.keep = max((len(s) for s in self.secrets), default=1) - 1
        self.pending = bytearray()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fh: Optional[BinaryIO] = open(path, "wb")

    def _redact(self, data: bytes) -> bytes:
        for s in self.secrets:
            data = data.replace(s, b"***")
        return data

    def _emit(self, data: bytes) -> None:
        if self.fh is None or not data:
            return
        try:
            self.fh.write(self._redact(data))
            self.fh.flush()
        except (OSError, ValueError):  # pragma: no cover - disk full / closed
            self.close()

    def write(self, chunk: bytes) -> None:
        if not self.secrets:
            self._emit(chunk)
            return
        self.pending.extend(chunk)
        cut = self.pending.rfind(b"\n") + 1
        if cut > 0:
            self._emit(bytes(self.pending[:cut]))
            del self.pending[:cut]
        elif len(self.pending) > self.HOLD_LIMIT:
            # Redact the entire pending buffer before splitting so a complete secret
            # straddling `len(pending) - keep` can never be emitted in plaintext.
            redacted = self._redact(bytes(self.pending))
            if len(redacted) > self.keep:
                emit_len = len(redacted) - self.keep
                if self.fh is not None and emit_len > 0:
                    try:
                        self.fh.write(redacted[:emit_len])
                        self.fh.flush()
                    except (OSError, ValueError):  # pragma: no cover - disk full / closed
                        self.close()
                self.pending = bytearray(redacted[emit_len:])
            else:
                self.pending = bytearray(redacted)

    def close(self) -> None:
        fh, self.fh = self.fh, None
        if fh is None:
            return
        try:
            if self.pending:
                fh.write(self._redact(bytes(self.pending)))
                self.pending.clear()
            fh.close()
        except (OSError, ValueError):  # pragma: no cover
            pass


async def _drain(stream: Optional[asyncio.StreamReader], sink: bytearray, tee: Optional[LiveTee] = None) -> None:
    if stream is None:
        return
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        sink.extend(chunk)
        if tee is not None:
            tee.write(chunk)


async def run_worker(
    argv: List[str],
    *,
    cwd: Path,
    stdin_text: str,
    env: Optional[Dict[str, str]],
    timeout_s: float,
    on_start: Optional[Callable[[int], None]] = None,
    live_stdout_path: Optional[Path] = None,
    live_stderr_path: Optional[Path] = None,
    secrets: Tuple[str, ...] = (),
) -> ProcResult:
    """Run argv with `env` merged over os.environ. Re-raises CancelledError after cleanup.

    With live_*_path set, output is also streamed (redacted) to those files while the worker runs.
    """
    tees: List[LiveTee] = []
    try:
        out_tee = None
        err_tee = None
        if live_stdout_path is not None:
            try:
                out_tee = LiveTee(live_stdout_path, secrets)
                tees.append(out_tee)
            except OSError:  # pragma: no cover - monitoring must never break worker dispatch
                log.warning("could not open live stdout log %s", live_stdout_path, exc_info=True)
        if live_stderr_path is not None:
            try:
                err_tee = LiveTee(live_stderr_path, secrets)
                tees.append(err_tee)
            except OSError:  # pragma: no cover - monitoring must never break worker dispatch
                log.warning("could not open live stderr log %s", live_stderr_path, exc_info=True)
        return await _run_worker(argv, cwd=cwd, stdin_text=stdin_text, env=env, timeout_s=timeout_s,
                                 on_start=on_start, out_tee=out_tee, err_tee=err_tee)
    finally:
        for t in tees:
            t.close()


async def _run_worker(
    argv: List[str],
    *,
    cwd: Path,
    stdin_text: str,
    env: Optional[Dict[str, str]],
    timeout_s: float,
    on_start: Optional[Callable[[int], None]],
    out_tee: Optional[LiveTee],
    err_tee: Optional[LiveTee],
) -> ProcResult:
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=full_env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
    )
    job = _create_job_for(proc.pid)
    if on_start is not None:
        on_start(proc.pid)

    out_buf, err_buf = bytearray(), bytearray()
    readers = [
        asyncio.create_task(_drain(proc.stdout, out_buf, out_tee)),
        asyncio.create_task(_drain(proc.stderr, err_buf, err_tee)),
    ]
    timed_out = False
    try:
        if proc.stdin is not None:
            try:
                if stdin_text:
                    proc.stdin.write(stdin_text.encode("utf-8"))
                    await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
        try:
            await asyncio.wait_for(proc.wait(), timeout_s)
        except asyncio.TimeoutError:
            timed_out = True
    except asyncio.CancelledError:
        kill_tree(proc.pid, job)
        job = None
        for r in readers:
            r.cancel()
        raise
    finally:
        if job is not None or proc.returncode is None:
            # Normal exit still sweeps leftover grandchildren; timeout kills the live tree.
            kill_tree(proc.pid, job)
            job_used = job is not None
            job = None
        else:
            job_used = False

    try:
        await asyncio.wait_for(proc.wait(), 10)
    except asyncio.TimeoutError:  # pragma: no cover
        pass
    try:
        await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), 10)
    except asyncio.TimeoutError:  # pragma: no cover
        for r in readers:
            r.cancel()

    return ProcResult(
        pid=proc.pid,
        exit_code=None if timed_out else proc.returncode,
        stdout=bytes(out_buf),
        stderr=bytes(err_buf),
        timed_out=timed_out,
        duration_s=round(time.monotonic() - started, 3),
        job_object=job_used,
    )
