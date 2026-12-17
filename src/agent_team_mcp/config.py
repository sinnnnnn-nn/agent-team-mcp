"""Settings, defaults and environment overrides for agent-team-mcp."""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

log = logging.getLogger("agent_team_mcp.config")

VERSION = "2.4.0"
BUILD_STAMP = "2026-12-14T08:10"

ROLES = ("antigravity", "claude", "all")

DEFAULT_DSH_BIN = r"D:\deepseek\DeepSeek Harness.exe"
DEFAULT_DSH_ENTRY = r"D:\deepseek\resources\app.asar\dsh\node_modules\@deepseek-ai\dsh\lib\bin.js"

# Commands a worker may never be pre-approved to run (first word, case-insensitive).
FORBIDDEN_FIRST_WORDS = frozenset(
    {
        "rm", "del", "erase", "rd", "rmdir", "remove-item",
        "curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm",
        "powershell", "pwsh", "cmd", "bash", "sh",
    }
)
FORBIDDEN_GIT_SUBCOMMANDS = frozenset(
    {"commit", "push", "reset", "checkout", "clean", "rebase", "merge", "restore", "switch", "stash"}
)

# Reasoning-effort ladder of the claude CLI (`--effort`), lowest first.
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AGY_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
# Antigravity encodes the thinking tier in the model name, lowest first.
AGY_NEON_MODELS = ("gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-xhigh")

# Quota-exhaustion vs. transient rate-limit detection rules (lowercased).
# - DEFAULT_CLAUDE_RATE_LIMIT_STATUSES: matched against rate_limit_event.rate_limit_info.status
#   (verified from real local sample tests/fixtures/real_claude_quota_stdout.ndjson: status="rejected").
# - DEFAULT_CLAUDE_QUOTA_API_ERRORS: matched against result.api_error / assistant.api_error
#   (verified from real local sample: api_error="usage_limit_reached").
# - DEFAULT_*_QUOTA_PATTERNS / DEFAULT_*_RATE_LIMIT_PATTERNS: case-insensitive substrings,
#   configurable via AGENT_TEAM_* env vars (JSON array of strings; [] disables matching).
DEFAULT_CLAUDE_RATE_LIMIT_STATUSES: Tuple[str, ...] = ("rejected",)
DEFAULT_CLAUDE_QUOTA_API_ERRORS: Tuple[str, ...] = ("usage_limit_reached",)
DEFAULT_CLAUDE_QUOTA_PATTERNS: Tuple[str, ...] = (
    "hit your 5-hour limit",
    "hit your 7-day limit",
    "hit your weekly limit",
    "hit your limit",
    "usage_limit_reached",
    "usage limit reached",
    "out of extra usage",
    "exceeded your current quota",
)
DEFAULT_CLAUDE_RATE_LIMIT_PATTERNS: Tuple[str, ...] = (
    "rate_limit_error",
    "rate limit exceeded",
    "http 429",
    "error: 429",
    "error 429",
)
DEFAULT_AGY_QUOTA_PATTERNS: Tuple[str, ...] = (
    "individual quota reached",
    "third-party quota reached",
    "quota exhausted",
    "quota exceeded",
)
DEFAULT_AGY_RATE_LIMIT_PATTERNS: Tuple[str, ...] = (
    "resource_exhausted",
    "http 429",
    "rate_limit_error",
    "rate limit exceeded",
    "error: 429",
    "error 429",
)


def _boost(ladder: Tuple[str, ...], value: str, boost: int) -> str:
    if value not in ladder:
        return value
    return ladder[min(len(ladder) - 1, ladder.index(value) + max(0, int(boost or 0)))]


def boost_claude_effort(effort: str, boost: int) -> str:
    """Move `effort` up the claude ladder by `boost` steps (capped at 'max'); unknown values unchanged."""
    return _boost(CLAUDE_EFFORTS, effort, boost)


def boost_agy_model(model: str, boost: int) -> str:
    """Move a gemini-4-neon-* model up by `boost` tiers (capped at the top); other models unchanged."""
    return _boost(AGY_NEON_MODELS, model, boost)


@dataclass(frozen=True)
class Settings:
    role: str
    depth: int
    claude_cmd: List[str]
    agy_cmd: List[str]
    deepseek_cmd: List[str]
    deepseek_env: Dict[str, str]
    state_dir: Path
    timeouts: Dict[str, int]
    client_timeout: int
    max_concurrent_jobs: int = 4
    max_turns: Dict[str, int] = field(default_factory=lambda: {"code": 60, "review": 40})
    summary_limit: int = 3000
    review_diff_limit: int = 200_000
    rework_limit: int = 2
    log_retention_days: int = 14
    inline_prompt_limit: int = 8000
    secrets: Tuple[str, ...] = ()
    claude_models: Dict[str, str] = field(default_factory=lambda: {"review": "opus", "code": "opus"})
    claude_efforts: Dict[str, str] = field(default_factory=lambda: {"review": "high", "code": "medium"})
    agy_models: Dict[str, str] = field(
        default_factory=lambda: {"review": "gemini-4-neon-high", "code": "gemini-4-neon-high"})
    tier_boost: int = 0
    claude_rate_limit_statuses: Tuple[str, ...] = DEFAULT_CLAUDE_RATE_LIMIT_STATUSES
    claude_quota_api_errors: Tuple[str, ...] = DEFAULT_CLAUDE_QUOTA_API_ERRORS
    claude_quota_patterns: Tuple[str, ...] = DEFAULT_CLAUDE_QUOTA_PATTERNS
    claude_rate_limit_patterns: Tuple[str, ...] = DEFAULT_CLAUDE_RATE_LIMIT_PATTERNS
    agy_quota_patterns: Tuple[str, ...] = DEFAULT_AGY_QUOTA_PATTERNS
    agy_rate_limit_patterns: Tuple[str, ...] = DEFAULT_AGY_RATE_LIMIT_PATTERNS

    @staticmethod
    def _mode(mode: str) -> str:
        return "code" if mode == "code" else "review"

    def effective_claude(self, mode: str, model_override: str = "", effort_override: str = "") -> Tuple[str, str]:
        """(model, effort) for one claude dispatch: explicit overrides win, else normal default + tier_boost."""
        m = self._mode(mode)
        model = (model_override or "").strip() or self.claude_models.get(m, "")
        effort = (effort_override or "").strip() or boost_claude_effort(self.claude_efforts.get(m, ""),
                                                                         self.tier_boost)
        return model, effort

    def effective_agy(self, mode: str, model_override: str = "", effort_override: str = "") -> Tuple[str, str]:
        """(model, effort) for one agy dispatch: explicit overrides win, else normal default + tier_boost."""
        m = self._mode(mode)
        model = (model_override or "").strip() or boost_agy_model(self.agy_models.get(m, ""), self.tier_boost)
        return model, (effort_override or "").strip()

    def model_defaults_view(self) -> Dict[str, Dict[str, Dict[str, str]]]:
        """Normal defaults vs. what a dispatch without overrides gets right now (after tier_boost)."""
        normal: Dict[str, Dict[str, str]] = {}
        effective: Dict[str, Dict[str, str]] = {}
        for m in ("review", "code"):
            normal[f"claude_{m}"] = {"model": self.claude_models.get(m, ""), "effort": self.claude_efforts.get(m, "")}
            cm, ce = self.effective_claude(m)
            effective[f"claude_{m}"] = {"model": cm, "effort": ce}
        for m in ("review", "code"):
            normal[f"agy_{m}"] = {"model": self.agy_models.get(m, ""), "effort": ""}
            am, ae = self.effective_agy(m)
            effective[f"agy_{m}"] = {"model": am, "effort": ae}
        return {"normal": normal, "effective": effective}

    @property
    def default_wait_s(self) -> int:
        """How long a dispatch call blocks before returning a running job_id."""
        return max(10, self.client_timeout - 60)


def _json_list(env: Mapping[str, str], key: str) -> Optional[List[str]]:
    raw = env.get(key, "").strip()
    if not raw:
        return None
    value = json.loads(raw)
    if not isinstance(value, list) or not value or not all(isinstance(x, str) for x in value):
        raise ValueError(f"{key} must be a non-empty JSON array of strings")
    return value


def _resolve_claude_cmd(env: Mapping[str, str]) -> List[str]:
    override = _json_list(env, "AGENT_TEAM_CLAUDE_CMD")
    if override:
        return override
    configured = env.get("CLAUDE_CLI_CMD", "").strip()
    if configured:
        if configured.lower().endswith(".ps1"):
            return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", configured]
        return [configured]
    found = shutil.which("claude")
    if found:
        return [found]
    local_exe = Path.home() / ".local" / "bin" / "claude.exe"
    return [str(local_exe)] if local_exe.exists() else ["claude"]


def _resolve_agy_cmd(env: Mapping[str, str]) -> List[str]:
    override = _json_list(env, "AGENT_TEAM_AGY_CMD")
    if override:
        return override
    found = shutil.which("agy")
    if found:
        return [found]
    local = Path(env.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "agy" / "bin" / "agy.exe"
    return [str(local)] if local.exists() else ["agy"]


def _resolve_deepseek_cmd(env: Mapping[str, str]) -> List[str]:
    override = _json_list(env, "AGENT_TEAM_DEEPSEEK_CMD")
    if override:
        return override
    dsh_bin = env.get("DSH_BIN", "").strip() or DEFAULT_DSH_BIN
    dsh_entry = env.get("DSH_ENTRY", DEFAULT_DSH_ENTRY).strip()
    return [dsh_bin, "--no-warnings", dsh_entry] if dsh_entry else [dsh_bin]


def _read_dotenv(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _collect_secrets(env: Mapping[str, str]) -> Tuple[str, ...]:
    found = set()
    dotenv = _read_dotenv(Path(env.get("USERPROFILE", str(Path.home()))) / ".dsh" / ".env")
    for source in (dotenv, env):
        for k, v in source.items():
            up = k.upper()
            if any(tag in up for tag in ("KEY", "TOKEN", "SECRET")) and len(v) >= 16:
                found.add(v)
    # Longest first so overlapping secrets are fully masked.
    return tuple(sorted(found, key=len, reverse=True))


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    return int(raw) if raw else default


def _str(env: Mapping[str, str], key: str, default: str) -> str:
    return env.get(key, "").strip() or default


def _pattern_tuple(env: Mapping[str, str], key: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
    """Parse an optional JSON array of strings from env (lowercased; [] allowed; invalid falls back with warning)."""
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("invalid JSON in %s; falling back to defaults", key)
        return default
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        log.warning("%s must be a JSON array of strings; falling back to defaults", key)
        return default
    return tuple(s.strip().lower() for s in value if s.strip())


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    env = dict(os.environ if env is None else env)
    role = env.get("AGENT_TEAM_ROLE", "antigravity").strip().lower() or "antigravity"
    if role not in ROLES:
        raise ValueError(f"AGENT_TEAM_ROLE must be one of {ROLES}, got {role!r}")
    local = Path(env.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    state_dir = Path(env.get("AGENT_TEAM_STATE_DIR", "").strip() or local / "agent-team-mcp")
    return Settings(
        role=role,
        depth=_int(env, "AGENT_TEAM_DEPTH", 0),
        claude_cmd=_resolve_claude_cmd(env),
        agy_cmd=_resolve_agy_cmd(env),
        deepseek_cmd=_resolve_deepseek_cmd(env),
        deepseek_env={"ELECTRON_RUN_AS_NODE": "1"},
        state_dir=state_dir,
        timeouts={
            "claude_code": _int(env, "AGENT_TEAM_TIMEOUT_CLAUDE_CODE", 1500),
            "claude_review": _int(env, "AGENT_TEAM_TIMEOUT_CLAUDE_REVIEW", 900),
            "agy_code": _int(env, "AGENT_TEAM_TIMEOUT_AGY_CODE", 1500),
            "agy_review": _int(env, "AGENT_TEAM_TIMEOUT_AGY_REVIEW", 900),
            "deepseek": _int(env, "AGENT_TEAM_TIMEOUT_DEEPSEEK", 900),
        },
        client_timeout=_int(env, "AGENT_TEAM_CLIENT_TIMEOUT", 1800),
        max_concurrent_jobs=_int(env, "AGENT_TEAM_MAX_CONCURRENT_JOBS", 4),
        rework_limit=_int(env, "AGENT_TEAM_REWORK_LIMIT", 2),
        secrets=_collect_secrets(env),
        claude_models={"review": _str(env, "AGENT_TEAM_MODEL_CLAUDE_REVIEW", "opus"),
                       "code": _str(env, "AGENT_TEAM_MODEL_CLAUDE_CODE", "opus")},
        claude_efforts={"review": _str(env, "AGENT_TEAM_EFFORT_CLAUDE_REVIEW", "high"),
                        "code": _str(env, "AGENT_TEAM_EFFORT_CLAUDE_CODE", "medium")},
        agy_models={"review": _str(env, "AGENT_TEAM_MODEL_AGY_REVIEW", "gemini-4-neon-high"),
                    "code": _str(env, "AGENT_TEAM_MODEL_AGY_CODE", "gemini-4-neon-high")},
        tier_boost=max(0, _int(env, "AGENT_TEAM_TIER_BOOST", 0)),
        claude_rate_limit_statuses=_pattern_tuple(
            env, "AGENT_TEAM_CLAUDE_RATE_LIMIT_STATUSES", DEFAULT_CLAUDE_RATE_LIMIT_STATUSES),
        claude_quota_api_errors=_pattern_tuple(
            env, "AGENT_TEAM_CLAUDE_QUOTA_API_ERRORS", DEFAULT_CLAUDE_QUOTA_API_ERRORS),
        claude_quota_patterns=_pattern_tuple(
            env, "AGENT_TEAM_CLAUDE_QUOTA_PATTERNS", DEFAULT_CLAUDE_QUOTA_PATTERNS),
        claude_rate_limit_patterns=_pattern_tuple(
            env, "AGENT_TEAM_CLAUDE_RATE_LIMIT_PATTERNS", DEFAULT_CLAUDE_RATE_LIMIT_PATTERNS),
        agy_quota_patterns=_pattern_tuple(
            env, "AGENT_TEAM_AGY_QUOTA_PATTERNS", DEFAULT_AGY_QUOTA_PATTERNS),
        agy_rate_limit_patterns=_pattern_tuple(
            env, "AGENT_TEAM_AGY_RATE_LIMIT_PATTERNS", DEFAULT_AGY_RATE_LIMIT_PATTERNS),
    )
