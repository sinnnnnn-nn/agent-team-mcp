"""Session registry: refuse resumes that would mix up tools, workspaces or roles."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, Optional

from agent_team_mcp.errors import Rejected
from agent_team_mcp.scope import norm_abs


@dataclass
class SessionRecord:
    session_id: str
    tool: str
    mode: str
    cwd: str
    task_label: str
    created_at: float
    resume_count: int = 0
    busy_job_id: Optional[str] = None


class SessionRegistry:
    def __init__(self, path: Path, rework_limit: int) -> None:
        self.path = path
        self.rework_limit = rework_limit

    def _load(self) -> Dict[str, SessionRecord]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return {k: SessionRecord(**v) for k, v in raw.items()}

    def _save(self, data: Dict[str, SessionRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({k: asdict(v) for k, v in data.items()}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, session_id: str) -> Optional[SessionRecord]:
        return self._load().get(session_id)

    def check_resume(
        self,
        session_id: str,
        *,
        tool: str,
        mode: str,
        cwd: str,
        is_running: Callable[[str], bool] = lambda _job_id: True,
    ) -> SessionRecord:
        rec = self._load().get(session_id)
        if rec is None:
            raise Rejected("unknown_session", {"session_id": session_id})
        if rec.tool != tool:
            raise Rejected("tool_mismatch", {"session_tool": rec.tool, "requested_tool": tool})
        if rec.cwd != norm_abs(Path(cwd), "."):
            raise Rejected("cwd_mismatch", {"session_cwd": rec.cwd, "requested_cwd": cwd})
        if mode == "review" and rec.mode != "review":
            raise Rejected("review_needs_fresh_session", {"session_mode": rec.mode})
        if rec.busy_job_id and is_running(rec.busy_job_id):
            raise Rejected("session_busy", {"job_id": rec.busy_job_id})
        if rec.resume_count >= self.rework_limit:
            raise Rejected("rework_limit", {"resume_count": rec.resume_count, "limit": self.rework_limit})
        return rec

    def mark_busy(self, session_id: str, job_id: str) -> None:
        data = self._load()
        if session_id in data:
            data[session_id].busy_job_id = job_id
            self._save(data)

    def release(self, session_id: str) -> None:
        data = self._load()
        if session_id in data and data[session_id].busy_job_id:
            data[session_id].busy_job_id = None
            self._save(data)

    def record(
        self,
        *,
        session_id: str,
        tool: str,
        mode: str,
        cwd: str,
        task_label: str,
        resumed_from: Optional[str],
    ) -> SessionRecord:
        data = self._load()
        count = 0
        if resumed_from:
            prev = data.get(resumed_from)
            count = (prev.resume_count if prev else 0) + 1
            if prev:
                prev.busy_job_id = None
                prev.resume_count = count
        existing = data.get(session_id)
        rec = SessionRecord(
            session_id=session_id,
            tool=tool,
            mode=existing.mode if (existing and resumed_from) else mode,
            cwd=norm_abs(Path(cwd), "."),
            task_label=task_label or (existing.task_label if existing else ""),
            created_at=existing.created_at if existing else time.time(),
            resume_count=count,
        )
        data[session_id] = rec
        self._save(data)
        return rec
