"""Live monitoring: a cross-instance MCP event feed and worker stream parsers.

- `EventFeed` appends one JSON line per interesting MCP-level event (dispatch rejected,
  job started/pid/finished/cancelled) to `state_dir/events.jsonl`, shared by every
  agent-team-mcp instance on the machine. Polling (team_status / _ui_snapshot) is never logged.
- `parse_live_stream` turns a job's `stdout.txt` (written live while the worker runs) into a
  uniform list of UI events, for claude `stream-json`, agy `stream-json` and DeepSeek `--json`.
  It tolerates a half-written last line and never raises.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

log = logging.getLogger("agent_team_mcp.live")

BODY_LIMIT = 4000
TITLE_LIMIT = 160
STREAM_READ_LIMIT = 8 * 1024 * 1024  # only the tail of a huge stdout is parsed

KINDS = ("init", "thinking", "tool_use", "tool_result", "text", "rate_limit", "step", "result", "error")


def _redact(text: str, secrets: Iterable[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def _cut(text: Any, limit: int = BODY_LIMIT) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        try:
            text = json.dumps(text, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[+{len(text) - limit}]"


def _iso(t: Optional[float] = None) -> str:
    t = time.time() if t is None else t
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"


# ---------------------------------------------------------------- event feed


class EventFeed:
    """Append-only JSONL log of MCP interactions shared by all instances."""

    MAX_BYTES = 2_000_000
    KEEP_LINES = 500

    def __init__(self, state_dir: Path, secrets: Iterable[str] = ()) -> None:
        self.path = Path(state_dir) / "events.jsonl"
        self.secrets = tuple(secrets)
        self._lock = threading.Lock()

    def append(
        self,
        kind: str,
        *,
        server_pid: int,
        role: str,
        job_id: str = "",
        tool: str = "",
        mode: str = "",
        model: str = "",
        effort: str = "",
        task_label: str = "",
        cwd: str = "",
        status: str = "",
        reason: str = "",
        detail: Any = "",
    ) -> Optional[Dict[str, Any]]:
        """Never raises: monitoring must not break dispatch."""
        now = time.time()
        rec = {
            "ts": _iso(now), "t": round(now, 3), "kind": kind, "server_pid": server_pid, "role": role,
            "job_id": job_id, "tool": tool, "mode": mode, "model": model, "effort": effort,
            "task_label": task_label, "cwd": str(cwd or ""), "status": status, "reason": reason,
            "detail": detail if isinstance(detail, (dict, list, str, int, float, bool)) or detail is None
            else str(detail),
        }
        try:
            line = _redact(json.dumps(rec, ensure_ascii=False, default=str), self.secrets)
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                self._maybe_rotate()
            return json.loads(line)
        except (OSError, ValueError, TypeError):
            log.warning("event feed append failed for %s", kind, exc_info=True)
            return None

    def _maybe_rotate(self) -> None:
        try:
            if self.path.stat().st_size <= self.MAX_BYTES:
                return
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
            keep = [ln for ln in lines[-self.KEEP_LINES:] if ln.strip()]
            tmp = self.path.with_name(f"events.{os.getpid()}.tmp")
            tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:  # another instance may hold the file; rotate next time
            pass

    def recent(self, limit: int = 80) -> List[Dict[str, Any]]:
        """Newest first; skips half-written or corrupt lines."""
        try:
            with open(self.path, "rb") as fh:
                size = fh.seek(0, os.SEEK_END)
                fh.seek(max(0, size - 1_000_000))
                data = fh.read()
        except OSError:
            return []
        out: List[Dict[str, Any]] = []
        for raw in reversed(data.decode("utf-8", errors="replace").splitlines()):
            if len(out) >= max(0, limit):
                break
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out


# ---------------------------------------------------------------- stream parsing


def _read_stream(path: Path) -> Tuple[bytes, int]:
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            start = max(0, size - STREAM_READ_LIMIT)
            fh.seek(start)
            data = fh.read()
    except OSError:
        return b"", 0
    if start > 0:
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else b""
    return data, size


def _objects(data: bytes) -> List[Dict[str, Any]]:
    """NDJSON objects; a pretty-printed single object is accepted too; bad/partial lines skipped."""
    text = data.decode("utf-8", errors="replace")
    out: List[Dict[str, Any]] = []
    bad = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            bad = True
            continue
        if isinstance(obj, dict):
            out.append(obj)
    if not out and bad:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            pass
    return out


class _Builder:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []
        self.turns_hint = 0
        self.num_turns: Optional[int] = None
        self.rate_limit: Optional[Dict[str, Any]] = None
        self._assistant_ids: set = set()

    def add(self, kind: str, title: str, body: Any = "", ts: str = "", **meta: Any) -> Dict[str, Any]:
        ev = {"index": len(self.events), "ts": str(ts or ""), "kind": kind,
              "title": _cut(title, TITLE_LIMIT), "body": _cut(body), "meta": {k: v for k, v in meta.items()
                                                                              if v is not None}}
        self.events.append(ev)
        return ev

    @property
    def turns(self) -> int:
        return self.num_turns if isinstance(self.num_turns, int) else self.turns_hint


def _ts(obj: Dict[str, Any]) -> str:
    v = obj.get("timestamp") or obj.get("ts") or obj.get("time") or ""
    return str(v)


def _tool_preview(name: str, inp: Any) -> str:
    if isinstance(inp, dict):
        for key in ("file_path", "command", "pattern", "path", "url", "query"):
            if inp.get(key):
                return f"{name} {str(inp[key])}"
    return name


def _tool_result_text(content: Any) -> str:
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                parts.append(str(c.get("text", "")) if c.get("type") == "text" else json.dumps(c, ensure_ascii=False))
            else:
                parts.append(str(c))
        return "\n".join(parts)
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)


def _pct(v: Any) -> Optional[float]:
    try:
        val = float(v)
    except (TypeError, ValueError):
        return None
    if 0.0 <= val <= 1.0:
        val *= 100.0
    return round(val, 1)


def _claude(b: _Builder, obj: Dict[str, Any]) -> None:
    typ = obj.get("type")
    ts = _ts(obj)
    if typ == "system":
        if obj.get("subtype") == "init":
            b.add("init", f"Init {obj.get('model', '')}".strip(), ts=ts, model=obj.get("model"),
                  session_id=obj.get("session_id"), cwd=obj.get("cwd"),
                  tools=len(obj.get("tools") or []) if isinstance(obj.get("tools"), list) else None)
        else:
            b.add("step", f"System {obj.get('subtype', '')}".strip(), ts=ts)
    elif typ == "assistant":
        msg = obj.get("message") or {}
        mid = msg.get("id") if isinstance(msg, dict) else None
        if mid and mid not in b._assistant_ids:
            b._assistant_ids.add(mid)
            b.turns_hint = len(b._assistant_ids)
        content = msg.get("content") if isinstance(msg, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            bt = block.get("type")
            if bt == "thinking":
                b.add("thinking", "Thinking", block.get("thinking", ""), ts=ts)
            elif bt == "tool_use":
                name = str(block.get("name", "tool"))
                b.add("tool_use", _tool_preview(name, block.get("input")), block.get("input"), ts=ts,
                      tool=name, tool_use_id=block.get("id"))
            elif bt == "text":
                b.add("text", "Assistant", block.get("text", ""), ts=ts)
    elif typ == "user":
        msg = obj.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                err = bool(block.get("is_error"))
                b.add("tool_result", "Tool error" if err else "Tool result", _tool_result_text(block.get("content")),
                      ts=ts, is_error=err, tool_use_id=block.get("tool_use_id"))
    elif typ == "rate_limit_event":
        info = obj.get("rate_limit_info") or {}
        windows = info.get("unifiedWindows") or {} if isinstance(info, dict) else {}
        five = windows.get("five_hour") or {} if isinstance(windows, dict) else {}
        seven = windows.get("seven_day") or {} if isinstance(windows, dict) else {}
        rl = {
            "five_hour": _pct(five.get("utilization") if isinstance(five, dict) else None),
            "seven_day": _pct(seven.get("utilization") if isinstance(seven, dict) else None),
            "five_hour_resets_at": five.get("resetsAt") if isinstance(five, dict) else None,
            "seven_day_resets_at": seven.get("resetsAt") if isinstance(seven, dict) else None,
            "status": info.get("status") if isinstance(info, dict) else None,
        }
        b.rate_limit = {k: v for k, v in rl.items() if v is not None}
        parts = []
        if rl["five_hour"] is not None:
            parts.append(f"5h {rl['five_hour']}%")
        if rl["seven_day"] is not None:
            parts.append(f"7d {rl['seven_day']}%")
        b.add("rate_limit", "Rate limit " + " · ".join(parts) if parts else "Rate limit", ts=ts, **b.rate_limit)
    elif typ == "result":
        subtype = obj.get("subtype", "")
        if isinstance(obj.get("num_turns"), int):
            b.num_turns = obj["num_turns"]
        b.add("result", f"Result: {subtype}", obj.get("result") or "\n".join(map(str, obj.get("errors") or [])),
              ts=ts, cost_usd=obj.get("total_cost_usd"), num_turns=obj.get("num_turns"),
              duration_ms=obj.get("duration_ms"), is_error=bool(obj.get("is_error", False)),
              session_id=obj.get("session_id"))
    elif typ == "error" or obj.get("error"):
        b.add("error", "Error", obj.get("error") or obj.get("message") or obj, ts=ts)


def _agy_kind(step_type: str) -> str:
    st = step_type.lower()
    if "think" in st or "plan" in st:
        return "thinking"
    if "tool" in st or "command" in st or "action" in st:
        return "tool_use"
    if "response" in st or "message" in st or "text" in st:
        return "text"
    if "error" in st:
        return "error"
    return "step"


def _agy_result(b: _Builder, res: Dict[str, Any], ts: str) -> None:
    status = str(res.get("status", ""))
    if isinstance(res.get("num_turns"), int):
        b.num_turns = res["num_turns"]
    denied = res.get("denied_actions") or []
    b.add("result", f"Result: {status}", res.get("response", ""), ts=ts, num_turns=res.get("num_turns"),
          conversation_id=res.get("conversation_id"), usage=res.get("usage"),
          denied=len(denied) if isinstance(denied, list) else None,
          is_error=status.upper() not in ("SUCCESS", ""))


def _agy(b: _Builder, obj: Dict[str, Any], steps: Dict[Any, Dict[str, Any]]) -> None:
    event = obj.get("event")
    ts = _ts(obj)
    if event == "init":
        init = obj.get("init") if isinstance(obj.get("init"), dict) else obj
        b.add("init", f"Init {init.get('model', '')}".strip(), ts=ts, model=init.get("model"),
              conversation_id=init.get("conversation_id"))
    elif event == "step_update":
        step = obj.get("step") if isinstance(obj.get("step"), dict) else obj.get("step_update")
        data = step if isinstance(step, dict) else obj
        step_type = str(data.get("step_type") or data.get("type") or "step")
        state = str(data.get("state") or data.get("status") or "")
        delta = data.get("text_delta") or data.get("delta") or ""
        text = data.get("text") or ""
        key = data.get("step_index", data.get("index", data.get("id", data.get("step_id"))))
        tool = data.get("tool_name") or data.get("display_name") or data.get("name") or ""
        kind = _agy_kind(step_type)
        title = f"{step_type}{(' ' + str(tool)) if tool else ''}{(' [' + state + ']') if state else ''}"
        prev = steps.get(key) if key is not None else None
        if prev is None and key is None and b.events:
            last = b.events[-1]
            if last["meta"].get("step_type") == step_type and last["meta"].get("step_key") is None \
                    and last["kind"] == kind and delta:
                prev = last
        if prev is not None and prev["kind"] == kind:
            body = prev["meta"].pop("_full", prev["body"]) + str(delta)
            if text and not delta:
                body = str(text)
            prev["meta"]["_full"] = body[-BODY_LIMIT * 4:]
            prev["body"] = _cut(body if len(body) <= BODY_LIMIT else "…" + body[-BODY_LIMIT:])
            prev["title"] = _cut(title, TITLE_LIMIT)
            prev["meta"]["state"] = state
            if ts:
                prev["ts"] = ts
            return
        body = str(text or delta)
        detail = data.get("args") or data.get("input") or data.get("arguments")
        if detail and not body:
            body = _cut(detail)
        ev = b.add(kind, title, body, ts=ts, step_type=step_type, state=state, step_key=key)
        ev["meta"]["_full"] = body
        if key is not None:
            steps[key] = ev
        b.turns_hint += 1 if kind == "text" and not prev else 0
    elif event == "result":
        res = obj.get("result") if isinstance(obj.get("result"), dict) else obj
        _agy_result(b, res, ts)
    elif event == "error" or obj.get("error"):
        b.add("error", "Error", obj.get("error") or obj.get("message") or obj, ts=ts)
    elif event:
        b.add("step", str(event), "", ts=ts)
    elif any(k in obj for k in ("conversation_id", "response", "status")):
        _agy_result(b, obj, ts)  # plain `--output-format json` single object


def _deepseek(b: _Builder, obj: Dict[str, Any]) -> None:
    typ = obj.get("type")
    ts = _ts(obj)
    if typ == "session":
        b.add("init", "Init session", "", ts=ts, session_id=obj.get("sessionId"), cwd=obj.get("cwd"))
    elif typ == "text":
        if obj.get("text"):
            b.add("text", "Assistant", obj.get("text"), ts=ts)
    elif typ == "thinking":
        if obj.get("text"):
            b.add("thinking", "Thinking", obj.get("text"), ts=ts)
    elif typ in ("tool_call", "tool_use"):
        name = str(obj.get("name") or obj.get("tool") or "tool")
        b.add("tool_use", _tool_preview(name, obj.get("input") or obj.get("args")), obj.get("input") or obj.get("args"),
              ts=ts, tool=name)
    elif typ == "tool_result":
        b.add("tool_result", "Tool error" if obj.get("isError") or obj.get("is_error") else "Tool result",
              obj.get("output") or obj.get("content") or obj.get("result"), ts=ts)
    elif typ == "error":
        b.add("error", "Error", obj.get("error") or obj.get("message") or obj, ts=ts)
    elif typ == "final":
        reason = obj.get("reason") if isinstance(obj.get("reason"), dict) else {}
        kind = str(reason.get("kind", ""))
        b.add("result", f"Result: {kind}", obj.get("text", "") or reason.get("error") or "", ts=ts,
              session_id=obj.get("sessionId"), is_error=kind != "completed")
    elif typ == "status":
        phase = str(obj.get("phase", ""))
        if phase == "turn_start":
            b.turns_hint += 1
        if phase in ("turn_start", "turn_end"):
            b.add("step", f"{phase} {obj.get('turn', '')}".strip(), "", ts=ts, phase=phase,
                  usage=obj.get("usage"))


def _family(tool: str, obj: Dict[str, Any]) -> str:
    if tool == "claude_code":
        return "claude"
    if tool == "antigravity_agent":
        return "agy"
    if tool == "deepseek_worker":
        return "deepseek"
    if "event" in obj:
        return "agy"
    if obj.get("type") in ("session", "final", "status") or "sessionId" in obj:
        return "deepseek"
    return "claude"


_PARSE_CACHE: Dict[Tuple[str, str], Tuple[int, int, Tuple[List[Dict[str, Any]], int, int, Optional[Dict[str, Any]]]]] = {}
_PARSE_CACHE_LOCK = threading.Lock()
_PARSE_CACHE_MAX = 64


def _parse(log_dir: Path, tool: str) -> Tuple[_Builder, int]:
    stdout_path = Path(log_dir) / "stdout.txt"
    cache_key = (str(stdout_path), tool)
    try:
        st = stdout_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return _Builder(), 0
    with _PARSE_CACHE_LOCK:
        cached = _PARSE_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
            events, size, turns, rate_limit = cached[2]
            b = _Builder()
            b.events = list(events)
            b.num_turns = turns
            b.rate_limit = rate_limit
            return b, size
    b = _Builder()
    data, size = _read_stream(stdout_path)
    steps: Dict[Any, Dict[str, Any]] = {}
    for obj in _objects(data):
        try:
            fam = _family(tool, obj)
            if fam == "claude":
                _claude(b, obj)
            elif fam == "agy":
                _agy(b, obj, steps)
            else:
                _deepseek(b, obj)
        except Exception:  # pragma: no cover - never let one odd line break the monitor
            log.debug("could not parse stream line", exc_info=True)
    for ev in b.events:
        ev["meta"].pop("_full", None)
        ev["meta"].pop("step_key", None)
    with _PARSE_CACHE_LOCK:
        if len(_PARSE_CACHE) >= _PARSE_CACHE_MAX:
            _PARSE_CACHE.pop(next(iter(_PARSE_CACHE)), None)
        _PARSE_CACHE[cache_key] = (sig[0], sig[1], (list(b.events), size, b.turns, b.rate_limit))
    return b, size


def parse_live_stream(log_dir: Path, tool: str, max_events: int = 300) -> List[Dict[str, Any]]:
    """The last `max_events` UI events of a job's stdout (works while it is still running)."""
    try:
        b, _ = _parse(log_dir, tool)
    except Exception:  # pragma: no cover
        return []
    return b.events[-max(0, int(max_events)):] if max_events else []


def parse_live_stream_full(log_dir: Path, tool: str, max_events: int = 300) -> Dict[str, Any]:
    """Events plus counters, for the job detail view."""
    try:
        b, size = _parse(log_dir, tool)
    except Exception:  # pragma: no cover
        return {"events": [], "total": 0, "stdout_bytes": 0}
    events = b.events[-max(0, int(max_events)):] if max_events else []
    return {"events": events, "total": len(b.events), "stdout_bytes": size}


def empty_summary() -> Dict[str, Any]:
    return {"event_count": 0, "stdout_bytes": 0, "last_kind": "", "last_title": "", "last_ts": "",
            "turns": 0, "rate_limit": None}


def summarize_live_stream(log_dir: Any, tool: str) -> Dict[str, Any]:
    """Light progress summary for the running-jobs table; never raises."""
    try:
        if not log_dir or not (Path(log_dir) / "stdout.txt").is_file():
            return empty_summary()
        b, size = _parse(Path(log_dir), tool)
        last = b.events[-1] if b.events else None
        return {
            "event_count": len(b.events), "stdout_bytes": size,
            "last_kind": last["kind"] if last else "", "last_title": last["title"] if last else "",
            "last_ts": last["ts"] if last else "", "turns": b.turns, "rate_limit": b.rate_limit,
        }
    except Exception:  # pragma: no cover
        return empty_summary()


def tail_text(path: Path, limit: int = 4000) -> str:
    """Last `limit` characters of a UTF-8 text file ('' if missing)."""
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - limit * 4))
            data = fh.read()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    return text[-limit:]


def read_text(path: Path, limit: int = 20000) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text if len(text) <= limit else text[:limit] + f"\n…[+{len(text) - limit} chars]"
