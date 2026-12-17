"""Cross-instance usage ledger computed from `state_dir/jobs/*.json`.

Aggregates recent 5-hour and 7-day dispatch counts, runtime durations, Claude
API-equivalent cost (deduplicated across resumed sessions), quota-exhaustion
counts/timestamps, and Claude-vs-Antigravity runtime share.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from agent_team_mcp.results import extract_claude_rate_limit

WORKERS: Tuple[str, ...] = ("claude_code", "antigravity_agent", "deepseek_worker")
WINDOWS: Tuple[Tuple[str, int], ...] = (("5h", 5 * 3600), ("7d", 7 * 86400))
_LOG_FALLBACK_MAX_RECORDS = 5
_LOG_TAIL_BYTES = 4 * 1024 * 1024
_HIGH_WATER_UTIL = 0.85
_HIGH_WATER_MIN_RESET_S = 30 * 60
_RL_LOG_CACHE: Dict[str, Tuple[int, int, Optional[Dict[str, Any]]]] = {}
_RL_LOG_CACHE_LOCK = threading.Lock()
_RL_LOG_CACHE_MAX = 64

USAGE_NOTE = (
    "claude_code.cost_usd is API-equivalent (relative indicator, not Pro quota) with resumed sessions deduplicated; "
    "claude_quota reports the latest sampled Claude 5h/7d rate_limit_event utilization and local resets_at; "
    "antigravity_agent.tokens sums total_tokens from agy usage payloads; "
    "share is claude_code vs antigravity_agent by duration_s (null when total_duration_s is 0); "
    "window membership uses finished_at (or started_at if unfinished, now if actively running)."
)


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _nonneg(value: Any) -> Optional[float]:
    val = _num(value)
    return val if val is not None and val >= 0.0 else None


def _pos(value: Any) -> Optional[float]:
    val = _num(value)
    return val if val is not None and val > 0.0 else None


def _iso_local(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


def _parse_iso_epoch(raw: Any) -> Optional[float]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    ts = dt.timestamp()
    return ts if math.isfinite(ts) and ts > 0.0 else None


def _agy_tokens(res: Dict[str, Any]) -> int:
    usage = res.get("usage")
    candidates: List[Any] = []
    if isinstance(usage, dict):
        candidates.extend((usage.get("total_tokens"), usage.get("totalTokens")))
    candidates.append(res.get("total_tokens"))
    for val in candidates:
        num = _nonneg(val)
        if num is not None:
            return int(round(num))
    return 0


def _format_quota_window(win: Any, now_ts: float) -> Optional[Dict[str, Any]]:
    if not isinstance(win, dict):
        return None
    util = _nonneg(win.get("utilization"))
    if util is not None:
        util = round(util / 100.0, 4) if util > 2.0 else round(util, 4)
    ra = _pos(win.get("resetsAt", win.get("resets_at_epoch")))
    if ra is not None and ra > 1e12:
        ra /= 1000.0
    raw_status = win.get("status")
    status = str(raw_status).strip() if isinstance(raw_status, str) and raw_status.strip() else None
    if util is None and ra is None and status is None:
        return None
    return {
        "utilization": util,
        "resets_at": _iso_local(ra) if ra is not None else None,
        "resets_at_epoch": int(ra) if (ra is not None and float(ra).is_integer()) else (round(ra, 3) if ra is not None else None),
        "resets_in_s": max(0, round(ra - now_ts)) if ra is not None else None,
        "status": status,
    }


def _rate_limit_from_log_dir(log_dir: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(log_dir, str) or not log_dir.strip():
        return None
    stdout_path = Path(log_dir) / "stdout.txt"
    cache_key = str(stdout_path)
    try:
        st = stdout_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    with _RL_LOG_CACHE_LOCK:
        cached = _RL_LOG_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2]
    try:
        with open(stdout_path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            start = max(0, size - _LOG_TAIL_BYTES)
            fh.seek(start)
            data = fh.read()
    except OSError:
        return None
    if start > 0:
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else b""
    objs: List[Dict[str, Any]] = []
    for raw in data.decode("utf-8", errors="replace").splitlines():
        if '"rate_limit_event"' not in raw:
            continue
        line = raw.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            objs.append(obj)
    result = extract_claude_rate_limit(objs) if objs else None
    with _RL_LOG_CACHE_LOCK:
        if len(_RL_LOG_CACHE) >= _RL_LOG_CACHE_MAX:
            _RL_LOG_CACHE.pop(next(iter(_RL_LOG_CACHE)), None)
        _RL_LOG_CACHE[cache_key] = (sig[0], sig[1], result)
    return result


def _latest_claude_quota(
    records: List[Dict[str, Any]],
    now_ts: float,
    is_alive: Optional[Callable[[Any, Any], bool]],
) -> Optional[Dict[str, Any]]:
    candidates: List[Tuple[float, str, Dict[str, Any]]] = []
    for rec in records:
        if rec.get("tool") != "claude_code":
            continue
        live_running = _record_is_live_running(rec, is_alive)
        ts = _record_timestamp(rec, now_ts, live_running)
        if ts is None:
            continue
        candidates.append((ts, str(rec.get("job_id") or ""), rec))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    fallback_reads = 0
    for ts, job_id, rec in candidates:
        res = _record_result(rec)
        rl = rec.get("rate_limit") if isinstance(rec.get("rate_limit"), dict) else res.get("rate_limit")
        if not isinstance(rl, dict) or (rl.get("five_hour") is None and rl.get("seven_day") is None):
            if fallback_reads >= _LOG_FALLBACK_MAX_RECORDS:
                continue
            fallback_reads += 1
            rl = _rate_limit_from_log_dir(rec.get("log_dir"))
        if not isinstance(rl, dict):
            continue
        five = _format_quota_window(rl.get("five_hour"), now_ts)
        seven = _format_quota_window(rl.get("seven_day"), now_ts)
        if five is None and seven is None:
            continue
        sampled_ts = _parse_iso_epoch(rl.get("written_at")) or ts
        five_resets_in_s = five.get("resets_in_s") if five is not None else None
        five_util = five.get("utilization") if five is not None else None
        five_resets_at_epoch = five.get("resets_at_epoch") if five is not None else None
        stale = bool(
            five_resets_at_epoch is not None
            and now_ts >= five_resets_at_epoch
        )
        high_water = bool(
            not stale
            and five_util is not None
            and five_util >= _HIGH_WATER_UTIL
            and five_resets_in_s is not None
            and five_resets_in_s >= _HIGH_WATER_MIN_RESET_S
        )
        return {
            "five_hour": five,
            "seven_day": seven,
            "sampled_at": _iso_local(sampled_ts),
            "sampled_at_epoch": round(sampled_ts, 3),
            "sampled_age_s": max(0, round(now_ts - sampled_ts)),
            "five_hour_resets_in_min": round(five_resets_in_s / 60.0, 1) if five_resets_in_s is not None else None,
            "stale": stale,
            "high_water": high_water,
            "job_id": job_id,
        }
    return None


def _record_result(rec: Dict[str, Any]) -> Dict[str, Any]:
    res = rec.get("result")
    return res if isinstance(res, dict) else {}


def _has_status(rec: Dict[str, Any], res: Dict[str, Any], target: str) -> bool:
    return (
        rec.get("status") == target
        or res.get("status") == target
        or res.get("worker_status") == target
    )


def _session_key(rec: Dict[str, Any], res: Dict[str, Any]) -> str:
    for candidate in (res.get("session_id"), res.get("SESSION_ID"), rec.get("session_id")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def _record_is_live_running(
    rec: Dict[str, Any],
    is_alive: Optional[Callable[[Any, Any], bool]],
) -> bool:
    if rec.get("status") != "running" or _pos(rec.get("finished_at")) is not None:
        return False
    if is_alive is None:
        return False
    try:
        return bool(is_alive(rec.get("server_pid"), rec.get("server_created")))
    except Exception:
        return False


def _record_duration(rec: Dict[str, Any], res: Dict[str, Any], now: float, live_running: bool) -> float:
    dur = _nonneg(res.get("duration_s"))
    if dur is not None:
        return dur
    started = _pos(rec.get("started_at"))
    finished = _pos(rec.get("finished_at"))
    if started is not None and finished is not None and finished >= started:
        return finished - started
    if live_running and started is not None and now >= started:
        return now - started
    return 0.0


def _record_timestamp(rec: Dict[str, Any], now: float, live_running: bool) -> Optional[float]:
    finished = _pos(rec.get("finished_at"))
    if finished is not None:
        return finished
    if live_running:
        return now
    return _pos(rec.get("started_at"))


def _claude_incremental_costs(records: List[Dict[str, Any]]) -> Dict[int, float]:
    """Return per-record incremental cost for claude_code jobs (keyed by record index).

    Claude CLI's `total_cost_usd` (stored as `cost_usd_cumulative`) is cumulative across a resumed
    session. Group cumulative records by `session_id`, sort chronologically (including records outside
    the target time window), and take the positive delta from the previous record in that session.
    Legacy records with only `cost_usd` (no `cost_usd_cumulative`) are used as-is.
    """
    costs: Dict[int, float] = {}
    by_session: Dict[str, List[Tuple[float, float, str, int, float]]] = {}

    for idx, rec in enumerate(records):
        if rec.get("tool") != "claude_code":
            continue
        res = _record_result(rec)
        cum = _nonneg(res.get("cost_usd_cumulative"))
        if cum is None:
            single = _nonneg(res.get("cost_usd"))
            if single is not None:
                costs[idx] = single
            continue
        sid = _session_key(rec, res)
        if not sid:
            costs[idx] = cum
            continue
        started = _pos(rec.get("started_at")) or 0.0
        finished = _pos(rec.get("finished_at")) or started
        job_id = str(rec.get("job_id") or "")
        by_session.setdefault(sid, []).append((started, finished, job_id, idx, cum))

    for group in by_session.values():
        group.sort(key=lambda item: (item[0], item[1], item[2]))
        prev = 0.0
        for _started, _finished, _jid, idx, cum in group:
            delta = max(0.0, cum - prev)
            costs[idx] = delta
            if cum > prev:
                prev = cum

    return costs


def _empty_worker(tool: str) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "jobs": 0,
        "duration_s": 0.0,
        "quota_exhausted": {"count": 0, "last_at": None, "last_at_epoch": None},
        "rate_limited": {"count": 0, "last_at": None, "last_at_epoch": None},
    }
    if tool == "claude_code":
        row["cost_usd"] = 0.0
    elif tool == "antigravity_agent":
        row["tokens"] = 0
    return row


def compute_usage(
    records: Iterable[Any],
    *,
    now: Optional[float] = None,
    is_alive: Optional[Callable[[Any, Any], bool]] = None,
) -> Dict[str, Any]:
    """Compute 5h and 7d cross-instance usage statistics from persisted job records."""
    now_ts = time.time() if now is None else float(now)
    valid_records = [r for r in records if isinstance(r, dict)]
    claude_costs = _claude_incremental_costs(valid_records)

    out: Dict[str, Any] = {}
    for label, window_s in WINDOWS:
        cutoff = now_ts - window_s
        raw_dur: Dict[str, float] = {w: 0.0 for w in WORKERS}
        raw_cost = 0.0
        raw_agy_tokens = 0
        counts: Dict[str, int] = {w: 0 for w in WORKERS}
        qe_count: Dict[str, int] = {w: 0 for w in WORKERS}
        qe_last: Dict[str, Optional[float]] = {w: None for w in WORKERS}
        rl_count: Dict[str, int] = {w: 0 for w in WORKERS}
        rl_last: Dict[str, Optional[float]] = {w: None for w in WORKERS}

        for idx, rec in enumerate(valid_records):
            tool = rec.get("tool")
            if tool not in WORKERS:
                continue
            live_running = _record_is_live_running(rec, is_alive)
            ts = _record_timestamp(rec, now_ts, live_running)
            if ts is None or ts < cutoff:
                continue
            res = _record_result(rec)
            counts[tool] += 1
            raw_dur[tool] += _record_duration(rec, res, now_ts, live_running)
            if tool == "claude_code":
                raw_cost += claude_costs.get(idx, 0.0)
            elif tool == "antigravity_agent":
                raw_agy_tokens += _agy_tokens(res)
            if _has_status(rec, res, "quota_exhausted"):
                qe_count[tool] += 1
                prev_last = qe_last[tool]
                if prev_last is None or ts > prev_last:
                    qe_last[tool] = ts
            elif _has_status(rec, res, "rate_limited"):
                rl_count[tool] += 1
                prev_rl = rl_last[tool]
                if prev_rl is None or ts > prev_rl:
                    rl_last[tool] = ts

        win: Dict[str, Any] = {}
        for tool in WORKERS:
            row = _empty_worker(tool)
            row["jobs"] = counts[tool]
            row["duration_s"] = round(raw_dur[tool], 1)
            if tool == "claude_code":
                row["cost_usd"] = round(raw_cost, 4)
            elif tool == "antigravity_agent":
                row["tokens"] = raw_agy_tokens
            last_ts = qe_last[tool]
            row["quota_exhausted"] = {
                "count": qe_count[tool],
                "last_at": _iso_local(last_ts) if last_ts is not None else None,
                "last_at_epoch": round(last_ts, 3) if last_ts is not None else None,
            }
            last_rl_ts = rl_last[tool]
            row["rate_limited"] = {
                "count": rl_count[tool],
                "last_at": _iso_local(last_rl_ts) if last_rl_ts is not None else None,
                "last_at_epoch": round(last_rl_ts, 3) if last_rl_ts is not None else None,
            }
            win[tool] = row

        total_pair = raw_dur["claude_code"] + raw_dur["antigravity_agent"]
        if total_pair > 0.0:
            c_share = round(raw_dur["claude_code"] / total_pair, 4)
            a_share = round(1.0 - c_share, 4)
            win["share"] = {
                "claude_code": c_share,
                "antigravity_agent": a_share,
                "total_duration_s": round(total_pair, 1),
            }
        else:
            win["share"] = {
                "claude_code": None,
                "antigravity_agent": None,
                "total_duration_s": 0.0,
            }
        out[label] = win

    out["claude_quota"] = _latest_claude_quota(valid_records, now_ts, is_alive)
    out["note"] = USAGE_NOTE
    return out
