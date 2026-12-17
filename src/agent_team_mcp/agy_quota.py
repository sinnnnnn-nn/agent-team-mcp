"""Fetch and parse Antigravity (`agy usage --json`) quota with module-level caching."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from agent_team_mcp.config import Settings

_HIGH_WATER_UTIL = 0.85
_HIGH_WATER_MIN_RESET_S = 30 * 60
_AGY_USAGE_TIMEOUT_S = 15
_CACHE_TTL_S = 60.0
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_BUCKET_MAP: Dict[str, Tuple[str, str]] = {
    "gemini-5h": ("gemini", "five_hour"),
    "gemini-weekly": ("gemini", "weekly"),
    "3p-5h": ("third_party", "five_hour"),
    "3p-weekly": ("third_party", "weekly"),
}

# key: tuple(cmd) -> (fetched_monotonic, sampled_epoch, raw_obj, error_msg)
_CACHE: Dict[Tuple[str, ...], Tuple[float, float, Optional[Dict[str, Any]], Optional[str]]] = {}
_CACHE_LOCK = threading.Lock()


def clear_agy_quota_cache() -> None:
    """Clear the module-level agy usage cache (useful in tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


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
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = dt.timestamp()
    return ts if math.isfinite(ts) and ts > 0.0 else None


def _to_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _infer_slot(group_name: str, bucket: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    bid = str(bucket.get("id") or "").strip().lower()
    if bid in _BUCKET_MAP:
        return _BUCKET_MAP[bid]
    g = group_name.strip().lower()
    if "gemini" in g:
        group_key = "gemini"
    elif any(tag in g for tag in ("claude", "gpt", "3p", "third")):
        group_key = "third_party"
    else:
        return None
    win = str(bucket.get("window") or "").strip().lower()
    if win in ("5h", "five_hour"):
        return (group_key, "five_hour")
    if win in ("weekly", "7d", "seven_day"):
        return (group_key, "weekly")
    return None


def _format_bucket(bucket: Any, now_ts: float) -> Optional[Dict[str, Any]]:
    if not isinstance(bucket, dict):
        return None
    rem_raw = _num(bucket.get("remaining_fraction"))
    if rem_raw is not None and 0.0 <= rem_raw <= 1.0:
        rem: Optional[float] = round(rem_raw, 4)
        util: Optional[float] = round(1.0 - rem, 4)
    else:
        rem = None
        util = None

    ra = _parse_iso_epoch(bucket.get("reset_time"))
    if ra is not None:
        resets_at: Optional[str] = _iso_local(ra)
        resets_at_epoch: Optional[Any] = int(ra) if float(ra).is_integer() else round(ra, 3)
        resets_in_s: Optional[int] = max(0, round(ra - now_ts))
    else:
        resets_at = None
        resets_at_epoch = None
        resets_in_s = None

    return {
        "remaining": rem,
        "utilization": util,
        "resets_at": resets_at,
        "resets_at_epoch": resets_at_epoch,
        "resets_in_s": resets_in_s,
    }


def parse_agy_usage(
    obj: Any,
    now: Optional[float] = None,
    *,
    sampled_at: Optional[float] = None,
) -> Dict[str, Any]:
    """Parse `agy usage --json` payload using `command.data.groups[].buckets[]`."""
    now_ts = time.time() if now is None else float(now)
    sampled_ts = now_ts if sampled_at is None else float(sampled_at)

    gemini: Dict[str, Optional[Dict[str, Any]]] = {"five_hour": None, "weekly": None}
    third_party: Dict[str, Optional[Dict[str, Any]]] = {"five_hour": None, "weekly": None}
    slots = {"gemini": gemini, "third_party": third_party}

    groups = None
    if isinstance(obj, dict):
        cmd = obj.get("command")
        if isinstance(cmd, dict):
            data = cmd.get("data")
            if isinstance(data, dict):
                raw_groups = data.get("groups")
                if isinstance(raw_groups, list):
                    groups = raw_groups

    if groups is not None:
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_name = str(group.get("name") or "")
            buckets = group.get("buckets")
            if not isinstance(buckets, list):
                continue
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                slot = _infer_slot(group_name, bucket)
                if slot is None:
                    continue
                group_key, win_key = slot
                formatted = _format_bucket(bucket, now_ts)
                if formatted is not None:
                    slots[group_key][win_key] = formatted

    five = gemini["five_hour"]
    five_util = five.get("utilization") if five is not None else None
    five_resets_in_s = five.get("resets_in_s") if five is not None else None
    five_ra = five.get("resets_at_epoch") if five is not None else None
    stale = bool(five_ra is not None and now_ts >= five_ra)
    high_water = bool(
        not stale
        and five_util is not None
        and five_util >= _HIGH_WATER_UTIL
        and five_resets_in_s is not None
        and five_resets_in_s >= _HIGH_WATER_MIN_RESET_S
    )

    return {
        "gemini": gemini,
        "third_party": third_party,
        "sampled_at": _iso_local(sampled_ts),
        "sampled_at_epoch": round(sampled_ts, 3),
        "sampled_age_s": max(0, round(now_ts - sampled_ts)),
        "five_hour_resets_in_min": round(five_resets_in_s / 60.0, 1) if five_resets_in_s is not None else None,
        "stale": stale,
        "high_water": high_water,
    }


def _extract_json_dict(text: str) -> Optional[Dict[str, Any]]:
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    for line in reversed(text.splitlines()):
        ln = line.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
    return None


def _store_cache(
    key: Tuple[str, ...],
    mono: float,
    sampled_ts: float,
    raw_obj: Optional[Dict[str, Any]],
    error_msg: Optional[str],
) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (mono, sampled_ts, raw_obj, error_msg)


def get_agy_quota(settings: Settings, *, now: Optional[float] = None) -> Dict[str, Any]:
    """Run `<agy_cmd> usage --json` (timeout 15s, cached 60s). Never raises."""
    agy_cmd = list(getattr(settings, "agy_cmd", None) or ())
    if not agy_cmd:
        return {"error": "agy_cmd is not configured"}

    cmd = [*agy_cmd, "usage", "--json"]
    key = tuple(cmd)
    mono = time.monotonic()
    now_ts = time.time() if now is None else float(now)

    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached is not None and (mono - cached[0]) < _CACHE_TTL_S:
        _c_mono, c_sampled, c_obj, c_err = cached
        if c_obj is not None:
            return parse_agy_usage(c_obj, now=now_ts, sampled_at=c_sampled)
        return {"error": c_err or "agy usage failed"}

    run_kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": _AGY_USAGE_TIMEOUT_S,
        "check": False,
    }
    if sys.platform == "win32" and CREATE_NO_WINDOW:
        run_kwargs["creationflags"] = CREATE_NO_WINDOW

    try:
        proc = subprocess.run(cmd, **run_kwargs)
    except subprocess.TimeoutExpired:
        msg = f"agy usage timed out after {_AGY_USAGE_TIMEOUT_S}s"
        _store_cache(key, time.monotonic(), now_ts, None, msg)
        return {"error": msg}
    except OSError as exc:
        msg = f"agy usage failed to start: {exc}"
        _store_cache(key, time.monotonic(), now_ts, None, msg)
        return {"error": msg}
    except Exception as exc:
        msg = f"agy usage failed: {type(exc).__name__}: {exc}"
        _store_cache(key, time.monotonic(), now_ts, None, msg)
        return {"error": msg}

    stdout = _to_str(getattr(proc, "stdout", ""))
    stderr = _to_str(getattr(proc, "stderr", ""))
    rc = getattr(proc, "returncode", None)
    fetched_mono = time.monotonic()
    sampled_ts = time.time() if now is None else float(now)

    if rc != 0:
        detail = (stderr.strip() or stdout.strip())[-300:]
        msg = f"agy usage exited with code {rc}" + (f": {detail}" if detail else "")
        _store_cache(key, fetched_mono, sampled_ts, None, msg)
        return {"error": msg}

    obj = _extract_json_dict(stdout)
    if obj is None:
        msg = "agy usage returned invalid JSON"
        _store_cache(key, fetched_mono, sampled_ts, None, msg)
        return {"error": msg}

    cmd_node = obj.get("command")
    data_node = cmd_node.get("data") if isinstance(cmd_node, dict) else None
    groups = data_node.get("groups") if isinstance(data_node, dict) else None
    if not isinstance(groups, list):
        err_hint = obj.get("error") or obj.get("status")
        msg = f"agy usage output missing command.data.groups ({err_hint})" if err_hint else "agy usage output missing command.data.groups"
        _store_cache(key, fetched_mono, sampled_ts, None, msg)
        return {"error": msg}

    _store_cache(key, fetched_mono, sampled_ts, obj, None)
    return parse_agy_usage(obj, now=sampled_ts, sampled_at=sampled_ts)
