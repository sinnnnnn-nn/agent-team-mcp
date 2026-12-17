"""Turn raw worker output into small, structured, redacted results."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from agent_team_mcp.config import Settings
from agent_team_mcp.procs import ProcResult


def truncate_middle(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = f"\n…[已截断 {len(text) - limit} 字符，完整内容见 log_dir]…\n"
    keep = max(0, limit - len(marker))
    head = keep // 2
    tail = keep - head
    return text[:head] + marker + (text[-tail:] if tail else "")


def redact(text: str, secrets: Iterable[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _summary(text: str, s: Settings) -> str:
    return truncate_middle(redact(text or "", s.secrets), s.summary_limit)


def _last_json_object(text: str, keys: Iterable[str]) -> Optional[Dict[str, Any]]:
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    keys = tuple(keys)
    for line in reversed([ln.strip() for ln in text.splitlines() if ln.strip()]):
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and any(k in obj for k in keys):
                return obj
    return None


def _json_lines(text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


# Claude stream-json message types that are progress, never the final payload.
_CLAUDE_STREAM_TYPES = {"system", "assistant", "user", "rate_limit_event", "stream_event"}
_CLAUDE_NON_QUOTA_SUBTYPES = frozenset({"error_max_turns", "error_max_budget_usd"})
_AGY_SHORT_RESPONSE_LIMIT = 500


def _stderr_tail_lines(text: str, max_lines: int = 20) -> str:
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return "\n".join(lines[-max_lines:])


def _match_pattern(text: str, patterns: Iterable[str]) -> Optional[str]:
    if not text:
        return None
    low = text.lower()
    for raw in patterns:
        pat = (raw or "").strip().lower()
        if pat and pat in low:
            return pat
    return None


def _finite_nonneg(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) and val >= 0.0 else None


def _finite_pos(value: Any) -> Optional[float]:
    val = _finite_nonneg(value)
    return val if val is not None and val > 0.0 else None


def _normalize_rate_limit_window(win: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(win, dict):
        return None
    util = _finite_nonneg(win.get("utilization"))
    if util is not None:
        util = round(util / 100.0, 4) if util > 2.0 else round(util, 4)
    ra = _finite_pos(win.get("resetsAt"))
    resets_at: Optional[Any] = None
    if ra is not None:
        if ra > 1e12:
            ra /= 1000.0
        resets_at = int(ra) if ra.is_integer() else round(ra, 3)
    raw_status = win.get("status")
    status = str(raw_status).strip() if isinstance(raw_status, str) and raw_status.strip() else None
    if util is None and resets_at is None and status is None:
        return None
    return {"utilization": util, "resetsAt": resets_at, "status": status}


def extract_claude_rate_limit(objs: Iterable[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Extract the last rate_limit_event's five_hour/seven_day windows from Claude stream-json."""
    last_rl: Optional[Dict[str, Any]] = None
    for obj in objs:
        if isinstance(obj, dict) and obj.get("type") == "rate_limit_event":
            last_rl = obj
    if last_rl is None:
        return None
    info = last_rl.get("rate_limit_info")
    if not isinstance(info, dict):
        return None

    out: Dict[str, Any] = {}
    windows = info.get("unifiedWindows")
    if isinstance(windows, dict):
        for key in ("five_hour", "seven_day"):
            norm = _normalize_rate_limit_window(windows.get(key))
            if norm is not None:
                out[key] = norm

    if not out:
        rl_type = str(info.get("rateLimitType") or "").strip()
        if rl_type in ("five_hour", "seven_day"):
            norm = _normalize_rate_limit_window(info)
            if norm is not None:
                out[rl_type] = norm

    if not out:
        return None

    written_at = last_rl.get("written_at") or last_rl.get("timestamp")
    if isinstance(written_at, str) and written_at.strip():
        out["written_at"] = written_at.strip()
    return out


def _agy_usage(objs: List[Dict[str, Any]], payload: Dict[str, Any]) -> Any:
    if payload.get("usage") is not None:
        return payload.get("usage")
    for obj in reversed(objs):
        if obj.get("event") == "result" and obj.get("usage") is not None:
            return obj.get("usage")
    return None


def _claude_payload(text: str, objs: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """Final result object from `--output-format json` (one object) or `stream-json` (NDJSON)."""
    objs = _json_lines(text) if objs is None else objs
    for obj in reversed(objs):
        if obj.get("type") == "result":
            return obj
    single = _last_json_object(text, ())
    if single is not None and single.get("type") not in _CLAUDE_STREAM_TYPES and len(objs) <= 1:
        return single
    for obj in reversed(objs):
        if obj.get("type") in _CLAUDE_STREAM_TYPES:
            continue
        if any(k in obj for k in ("result", "session_id", "is_error", "subtype")):
            return obj
    return None


def _agy_payload(text: str, objs: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """Final result from agy `json` (one object) or `stream-json` (last line {"event":"result","result":{...}})."""
    objs = _json_lines(text) if objs is None else objs
    for obj in reversed(objs):
        if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            return obj["result"]
    for obj in reversed(objs):
        if "event" in obj:
            continue
        if any(k in obj for k in ("conversation_id", "status", "response")):
            return obj
    single = _last_json_object(text, ())
    if single is not None and "event" not in single:
        return single
    return None


def _claude_text_match(
    objs: List[Dict[str, Any]],
    payload: Optional[Dict[str, Any]],
    stdout_text: str,
    stderr_recent: str,
    patterns: Iterable[str],
) -> Optional[str]:
    if payload is not None:
        err_text = "\n".join(str(e) for e in (payload.get("errors") or []))
        hit = _match_pattern(err_text, patterns)
        if hit:
            return f"errors:{hit}"
        subtype = str(payload.get("subtype", ""))
        if bool(payload.get("is_error", False)) and subtype not in _CLAUDE_NON_QUOTA_SUBTYPES:
            hit = _match_pattern(str(payload.get("result") or ""), patterns)
            if hit:
                return f"result:{hit}"

    hit = _match_pattern(stderr_recent, patterns)
    if hit:
        return f"stderr:{hit}"

    if payload is None and not objs:
        hit = _match_pattern(stdout_text, patterns)
        if hit:
            return f"stdout:{hit}"
    return None


def _claude_classify_limit(
    objs: List[Dict[str, Any]],
    payload: Optional[Dict[str, Any]],
    stdout_text: str,
    stderr_text: str,
    s: Settings,
) -> Tuple[Optional[str], Optional[str]]:
    """Classify a failed Claude run as ('quota_exhausted'|'rate_limited', signal) or (None, None).

    Explicit quota exhaustion always takes precedence over transient rate limiting (e.g. a 429
    response that also says "You've hit your limit" or has a rejected rate_limit_event).
    """
    stderr_recent = _stderr_tail_lines(stderr_text)
    statuses = {st.strip().lower() for st in s.claude_rate_limit_statuses if st and st.strip()}
    if statuses:
        last_rl = None
        for obj in reversed(objs):
            if obj.get("type") == "rate_limit_event":
                last_rl = obj
                break
        if last_rl is not None:
            info = last_rl.get("rate_limit_info")
            if isinstance(info, dict):
                # Do NOT inspect overageStatus: real local logs emit overageStatus="rejected"
                # even on normal status="allowed" runs when org overage is disabled.
                info_status = str(info.get("status") or "").strip().lower()
                if info_status in statuses:
                    return "quota_exhausted", f"rate_limit_event:{info_status}"
                if info_status not in ("allowed", "allowed_warning") and not bool(info.get("isUsingOverage")):
                    windows = info.get("unifiedWindows")
                    if isinstance(windows, dict):
                        for win_name, win_obj in windows.items():
                            if not isinstance(win_obj, dict):
                                continue
                            w_status = str(win_obj.get("status") or "").strip().lower()
                            if w_status in statuses:
                                return "quota_exhausted", f"rate_limit_event:{win_name}:{w_status}"

    api_error_codes = {c.strip().lower() for c in s.claude_quota_api_errors if c and c.strip()}
    if api_error_codes:
        if payload is not None:
            api_err = str(payload.get("api_error") or "").strip().lower()
            if api_err in api_error_codes:
                return "quota_exhausted", f"api_error:{api_err}"
        for obj in reversed(objs):
            if obj.get("is_api_error_message"):
                api_err = str(obj.get("api_error") or "").strip().lower()
                if api_err in api_error_codes:
                    return "quota_exhausted", f"api_error:{api_err}"
                break

    quota_hit = _claude_text_match(objs, payload, stdout_text, stderr_recent, s.claude_quota_patterns)
    if quota_hit:
        return "quota_exhausted", quota_hit

    if payload is not None:
        api_status = payload.get("api_error_status")
        if api_status == 429 or (isinstance(api_status, str) and api_status.strip() == "429"):
            return "rate_limited", "api_error_status:429"
        api_err_type = str(payload.get("api_error_type") or "").strip().lower()
        if api_err_type == "rate_limit_error":
            return "rate_limited", "api_error_type:rate_limit_error"

    rl_hit = _claude_text_match(objs, payload, stdout_text, stderr_recent, s.claude_rate_limit_patterns)
    if rl_hit:
        return "rate_limited", rl_hit

    return None, None


def _agy_text_match(
    objs: List[Dict[str, Any]],
    payload: Optional[Dict[str, Any]],
    stdout_text: str,
    stderr_recent: str,
    ok: bool,
    patterns: Iterable[str],
) -> Optional[str]:
    if ok:
        if payload is not None and not str(payload.get("response") or "").strip():
            hit = _match_pattern(stderr_recent, patterns)
            if hit:
                return f"stderr:{hit}"
        return None

    hit = _match_pattern(stderr_recent, patterns)
    if hit:
        return f"stderr:{hit}"

    if payload is None:
        if objs:
            for obj in objs:
                if obj.get("event") == "error" or obj.get("error"):
                    err_val = obj.get("error") or obj.get("message") or ""
                    err_str = err_val if isinstance(err_val, str) else json.dumps(err_val, ensure_ascii=False, default=str)
                    hit = _match_pattern(err_str, patterns)
                    if hit:
                        return f"stream_error:{hit}"
        else:
            hit = _match_pattern(stdout_text, patterns)
            if hit:
                return f"stdout:{hit}"
        return None

    err_val = payload.get("error")
    if err_val:
        err_str = err_val if isinstance(err_val, str) else json.dumps(err_val, ensure_ascii=False, default=str)
        hit = _match_pattern(err_str, patterns)
        if hit:
            return f"error:{hit}"

    response_text = str(payload.get("response") or "").strip()
    if response_text and len(response_text) <= _AGY_SHORT_RESPONSE_LIMIT:
        hit = _match_pattern(response_text, patterns)
        if hit:
            return f"response:{hit}"
    return None


def _agy_has_429_code(payload: Optional[Dict[str, Any]]) -> bool:
    if payload is None:
        return False
    for key in ("status_code", "http_status", "code"):
        val = payload.get(key)
        if val == 429 or (isinstance(val, str) and val.strip() == "429"):
            return True
    err_val = payload.get("error")
    if isinstance(err_val, dict):
        for key in ("code", "status_code", "http_status"):
            val = err_val.get(key)
            if val == 429 or (isinstance(val, str) and val.strip() == "429"):
                return True
    return False


def _agy_classify_limit(
    objs: List[Dict[str, Any]],
    payload: Optional[Dict[str, Any]],
    stdout_text: str,
    stderr_text: str,
    ok: bool,
    s: Settings,
) -> Tuple[Optional[str], Optional[str]]:
    """Classify an agy run as ('quota_exhausted'|'rate_limited', signal) or (None, None).

    Explicit quota exhaustion always takes precedence over transient rate limiting.
    """
    stderr_recent = _stderr_tail_lines(stderr_text)
    quota_hit = _agy_text_match(objs, payload, stdout_text, stderr_recent, ok, s.agy_quota_patterns)
    if quota_hit:
        return "quota_exhausted", quota_hit

    if not ok and _agy_has_429_code(payload):
        return "rate_limited", "status_code:429"

    rl_hit = _agy_text_match(objs, payload, stdout_text, stderr_recent, ok, s.agy_rate_limit_patterns)
    if rl_hit:
        return "rate_limited", rl_hit

    return None, None


def _base(status: str, ok: bool = False, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ok": ok,
        "status": status,
        "session_id": "",
        "summary": "",
        "errors": [],
        "permission_denials": [],
    }
    out.update(extra)
    return out


def _stderr_tail(r: ProcResult, s: Settings) -> str:
    return truncate_middle(redact(_decode(r.stderr).strip(), s.secrets), 1500)


def parse_claude(r: ProcResult, s: Settings) -> Dict[str, Any]:
    stdout_text = _decode(r.stdout)
    objs = _json_lines(stdout_text)
    rate_limit = extract_claude_rate_limit(objs)
    rl_extra: Dict[str, Any] = {"rate_limit": rate_limit} if rate_limit is not None else {}
    if r.timed_out:
        return _base("timeout", summary=_stderr_tail(r, s), **rl_extra)
    stderr_text = redact(_decode(r.stderr).strip(), s.secrets)
    payload = _claude_payload(stdout_text, objs=objs)
    if payload is None:
        tail = _stderr_tail(r, s) or truncate_middle(redact(stdout_text, s.secrets), 1500)
        limit_status, signal = _claude_classify_limit(objs, None, stdout_text, stderr_text, s)
        if limit_status and signal:
            sig_key = "quota_signal" if limit_status == "quota_exhausted" else "rate_limit_signal"
            return _base(
                limit_status,
                summary=tail or f"Claude {limit_status} ({signal})",
                **{sig_key: signal, **rl_extra},
            )
        return _base("bad_output", summary=tail, **rl_extra)

    subtype = str(payload.get("subtype", ""))
    is_error = bool(payload.get("is_error", False))
    errors = [str(e) for e in (payload.get("errors") or [])]
    denials = [
        {
            "tool_name": str(d.get("tool_name", "")),
            "input_preview": json.dumps(d.get("tool_input", ""), ensure_ascii=False)[:200],
        }
        for d in (payload.get("permission_denials") or [])
        if isinstance(d, dict)
    ]
    text = payload.get("result")
    if text is None:
        text = "\n".join(errors)
    ok = r.exit_code == 0 and subtype == "success" and not is_error
    status = "success" if ok else "failed"
    extra: Dict[str, Any] = {}
    if rate_limit is not None:
        extra["rate_limit"] = rate_limit
    if ok and denials:
        # The turn finished but something it tried was refused; the manager must look.
        status, ok = "permission_denied", False
    elif not ok:
        limit_status, signal = _claude_classify_limit(objs, payload, stdout_text, stderr_text, s)
        if limit_status and signal:
            status = limit_status
            extra["quota_signal" if limit_status == "quota_exhausted" else "rate_limit_signal"] = signal
    return _base(
        status,
        ok=ok,
        subtype=subtype,
        is_error=is_error,
        session_id=str(payload.get("session_id", "")),
        num_turns=payload.get("num_turns"),
        summary=_summary(str(text), s),
        errors=errors,
        permission_denials=denials,
        cost_usd_cumulative=payload.get("total_cost_usd"),
        **extra,
    )


def parse_agy(r: ProcResult, s: Settings) -> Dict[str, Any]:
    stderr = redact(_decode(r.stderr).strip(), s.secrets)
    errors = [ln for ln in stderr.splitlines() if ln.strip()][-5:]
    if r.timed_out:
        return _base("timeout", summary=_stderr_tail(r, s), errors=errors)
    stdout_text = _decode(r.stdout)
    objs = _json_lines(stdout_text)
    payload = _agy_payload(stdout_text, objs=objs)
    if payload is None:
        limit_status, signal = _agy_classify_limit(objs, None, stdout_text, stderr, False, s)
        tail = _stderr_tail(r, s) or (truncate_middle(redact(stdout_text, s.secrets), 1500) if not objs else "")
        if limit_status and signal:
            sig_key = "quota_signal" if limit_status == "quota_exhausted" else "rate_limit_signal"
            return _base(
                limit_status,
                summary=tail or f"Antigravity {limit_status} ({signal})",
                errors=errors,
                **{sig_key: signal},
            )
        return _base("bad_output", summary=_stderr_tail(r, s), errors=errors)

    worker_status = str(payload.get("status", ""))
    denials = [
        {"tool_name": str(d.get("display_name", "")), "input_preview": str(d.get("action", ""))[:200]}
        for d in (payload.get("denied_actions") or [])
        if isinstance(d, dict)
    ]
    ok = r.exit_code == 0 and worker_status.upper() == "SUCCESS"
    status = "success" if ok else "failed"
    extra: Dict[str, Any] = {}
    if denials:
        status, ok = "permission_denied", False
    else:
        limit_status, signal = _agy_classify_limit(objs, payload, stdout_text, stderr, ok, s)
        if limit_status and signal:
            status, ok = limit_status, False
            extra["quota_signal" if limit_status == "quota_exhausted" else "rate_limit_signal"] = signal
    summary_raw = str(payload.get("response", ""))
    if not summary_raw and status in ("quota_exhausted", "rate_limited"):
        summary_raw = _stderr_tail(r, s) or str(payload.get("error") or "")
    return _base(
        status,
        ok=ok,
        agy_status=worker_status,
        session_id=str(payload.get("conversation_id", "")),
        num_turns=payload.get("num_turns"),
        summary=_summary(summary_raw, s),
        errors=errors,
        permission_denials=denials,
        usage=_agy_usage(objs, payload),
        **extra,
    )


def parse_deepseek(r: ProcResult, s: Settings, return_all_events: bool = False) -> Dict[str, Any]:
    if r.timed_out:
        return _base("timeout", summary=_stderr_tail(r, s))
    events: List[Dict[str, Any]] = []
    bad_lines = 0
    session_id = ""
    final: Optional[Dict[str, Any]] = None
    runner_errors: List[str] = []
    last_text = ""
    for raw in _decode(r.stdout).splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            bad_lines += 1
            continue
        if not isinstance(ev, dict):
            continue
        events.append(ev)
        kind = ev.get("type", "")
        if ev.get("sessionId") and kind in ("session", "final"):
            session_id = str(ev["sessionId"])
        if kind == "final":
            final = ev
        elif kind == "text" and ev.get("text"):
            last_text = str(ev["text"])
        elif kind == "error":
            runner_errors.append(str(ev.get("error") or ev.get("message") or ev))

    reason = (final or {}).get("reason") or {}
    kind = reason.get("kind", "") if isinstance(reason, dict) else ""
    extra: Dict[str, Any] = {"bad_lines": bad_lines, "session_id": session_id}
    if return_all_events:
        extra["all_events"] = events

    if r.exit_code == 0 and final is not None and kind == "completed":
        return _base("success", ok=True, reason="completed",
                     summary=_summary(str(final.get("text", "") or last_text), s), **extra)

    parts: List[str] = []
    err = reason.get("error") if isinstance(reason, dict) else None
    if isinstance(err, dict):
        if err.get("code") == "MISSING_CREDENTIAL":
            parts.append("Missing DeepSeek API key: set DEEPSEEK_API_KEY in the MCP env or %USERPROFILE%\\.dsh\\.env.")
        if err.get("message"):
            parts.append(str(err["message"]))
    parts.extend(runner_errors)
    stderr_tail = _stderr_tail(r, s)
    if stderr_tail:
        parts.append("stderr: " + stderr_tail)
    return _base(
        "failed",
        reason=kind or ("truncated" if final is None else "unknown"),
        summary=_summary("\n".join(parts) or last_text, s),
        errors=runner_errors,
        **extra,
    )


def write_job_logs(
    log_dir: Path, prompt: str, r: Optional[ProcResult], result: Dict[str, Any], secrets: Iterable[str]
) -> None:
    secrets = tuple(secrets)
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "prompt.txt").write_text(redact(prompt, secrets), encoding="utf-8")
    if r is not None:
        (log_dir / "stdout.txt").write_text(redact(_decode(r.stdout), secrets), encoding="utf-8")
        (log_dir / "stderr.txt").write_text(redact(_decode(r.stderr), secrets), encoding="utf-8")
    (log_dir / "result.json").write_text(
        redact(json.dumps(result, ensure_ascii=False, indent=2, default=str), secrets), encoding="utf-8"
    )
