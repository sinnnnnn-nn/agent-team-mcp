"""Usage ledger: 5h/7d windows, cross-instance aggregation, resumed-session cost dedup, legacy tolerance."""

from __future__ import annotations

import json
import math
import os
import time

from agent_team_mcp.jobs import JobManager
from agent_team_mcp.usage import WORKERS, compute_usage


def _rec(
    job_id: str,
    tool: str,
    *,
    started_at: float,
    finished_at: float | None = None,
    status: str = "success",
    duration_s: float | None = None,
    cost_usd_cumulative: float | None = None,
    cost_usd: float | None = None,
    session_id: str | None = None,
    worker_status: str | None = None,
    server_pid: int = 1001,
    server_created: float = 1.0,
) -> dict:
    res: dict = {"status": status}
    if duration_s is not None:
        res["duration_s"] = duration_s
    if cost_usd_cumulative is not None:
        res["cost_usd_cumulative"] = cost_usd_cumulative
    if cost_usd is not None:
        res["cost_usd"] = cost_usd
    if session_id is not None:
        res["session_id"] = session_id
    if worker_status is not None:
        res["worker_status"] = worker_status
    return {
        "job_id": job_id,
        "tool": tool,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "session_id": session_id,
        "result": res,
        "server_pid": server_pid,
        "server_created": server_created,
    }


def test_empty_usage():
    u = compute_usage([], now=1_800_000_000.0)
    assert set(u) == {"5h", "7d", "claude_quota", "note"}
    assert u["claude_quota"] is None
    for win in ("5h", "7d"):
        w = u[win]
        for tool in WORKERS:
            assert w[tool]["jobs"] == 0 and w[tool]["duration_s"] == 0.0
            assert w[tool]["quota_exhausted"] == {"count": 0, "last_at": None, "last_at_epoch": None}
            assert w[tool]["rate_limited"] == {"count": 0, "last_at": None, "last_at_epoch": None}
        assert "cost_usd" in w["claude_code"] and w["claude_code"]["cost_usd"] == 0.0
        assert "cost_usd" not in w["antigravity_agent"] and "cost_usd" not in w["deepseek_worker"]
        assert w["antigravity_agent"]["tokens"] == 0
        assert "tokens" not in w["claude_code"] and "tokens" not in w["deepseek_worker"]
        assert w["share"] == {"claude_code": None, "antigravity_agent": None, "total_duration_s": 0.0}


def test_windows_cross_instance_and_share():
    now = 1_800_000_000.0
    recs = [
        # Inside 5h: claude from instance A (300s, $1.25)
        _rec("j1", "claude_code", started_at=now - 3600, finished_at=now - 3300, duration_s=300.0,
             cost_usd_cumulative=1.25, session_id="s1", server_pid=100),
        # Inside 5h: agy from instance B (100s) — cross-instance!
        _rec("j2", "antigravity_agent", started_at=now - 1800, finished_at=now - 1700, duration_s=100.0,
             cost_usd=99.0, server_pid=200),
        # Inside 5h: deepseek (500s — must NOT affect claude/agy share)
        _rec("j3", "deepseek_worker", started_at=now - 900, finished_at=now - 400, duration_s=500.0,
             server_pid=200),
        # Between 5h and 7d (2 days ago): agy (300s)
        _rec("j4", "antigravity_agent", started_at=now - 2 * 86400, finished_at=now - 2 * 86400 + 300,
             duration_s=300.0, server_pid=300),
        # Older than 7d (8 days ago): ignored
        _rec("j5", "claude_code", started_at=now - 8 * 86400, finished_at=now - 8 * 86400 + 999,
             duration_s=999.0, cost_usd_cumulative=50.0, session_id="old", server_pid=100),
    ]
    u = compute_usage(recs, now=now)

    w5 = u["5h"]
    assert w5["claude_code"]["jobs"] == 1 and w5["claude_code"]["duration_s"] == 300.0
    assert w5["claude_code"]["cost_usd"] == 1.25
    assert w5["antigravity_agent"]["jobs"] == 1 and w5["antigravity_agent"]["duration_s"] == 100.0
    assert "cost_usd" not in w5["antigravity_agent"]
    assert w5["deepseek_worker"]["jobs"] == 1 and w5["deepseek_worker"]["duration_s"] == 500.0
    assert w5["share"] == {"claude_code": 0.75, "antigravity_agent": 0.25, "total_duration_s": 400.0}

    w7 = u["7d"]
    assert w7["claude_code"]["jobs"] == 1 and w7["claude_code"]["duration_s"] == 300.0
    assert w7["antigravity_agent"]["jobs"] == 2 and w7["antigravity_agent"]["duration_s"] == 400.0
    assert w7["share"] == {"claude_code": 0.4286, "antigravity_agent": 0.5714, "total_duration_s": 700.0}


def test_resumed_claude_session_cost_dedup():
    now = 1_800_000_000.0
    recs = [
        # Session A resumed twice, all inside 5h: cumulative 0.50 -> 0.85 -> 1.10 (true spend = 1.10)
        _rec("a1", "claude_code", started_at=now - 3000, finished_at=now - 2900, duration_s=100,
             cost_usd_cumulative=0.50, session_id="sess-A"),
        _rec("a2", "claude_code", started_at=now - 2000, finished_at=now - 1900, duration_s=100,
             cost_usd_cumulative=0.85, session_id="sess-A"),
        _rec("a3", "claude_code", started_at=now - 1000, finished_at=now - 900, duration_s=100,
             cost_usd_cumulative=1.10, session_id="sess-A"),
        # Session B spans the 5h boundary: run 1 at 6h ago ($1.00), resumed run 2 at 1h ago ($1.40 cumulative -> $0.40 delta)
        _rec("b1", "claude_code", started_at=now - 6 * 3600, finished_at=now - 6 * 3600 + 60, duration_s=60,
             cost_usd_cumulative=1.00, session_id="sess-B"),
        _rec("b2", "claude_code", started_at=now - 3600, finished_at=now - 3540, duration_s=60,
             cost_usd_cumulative=1.40, session_id="sess-B"),
        # Legacy record with per-job cost_usd and no session_id ($0.20)
        _rec("c1", "claude_code", started_at=now - 600, finished_at=now - 550, duration_s=50,
             cost_usd=0.20, session_id=None),
    ]
    u = compute_usage(recs, now=now)
    # 5h: sess-A (1.10) + sess-B delta (0.40) + legacy (0.20) = 1.70
    assert u["5h"]["claude_code"]["jobs"] == 5
    assert u["5h"]["claude_code"]["cost_usd"] == 1.7
    # 7d: sess-A (1.10) + sess-B (1.00 + 0.40 = 1.40) + legacy (0.20) = 2.70
    assert u["7d"]["claude_code"]["jobs"] == 6
    assert u["7d"]["claude_code"]["cost_usd"] == 2.7


def test_quota_exhausted_and_rate_limited_counts_and_last_at():
    now = 1_800_000_000.0
    t1 = now - 7200
    t2 = now - 600
    t_rl = now - 300
    t_old = now - 2 * 86400
    recs = [
        _rec("q1", "claude_code", started_at=t1 - 10, finished_at=t1, status="quota_exhausted", duration_s=5.0),
        # Even if outer status became scope_violation, worker_status="quota_exhausted" is counted.
        _rec("q2", "claude_code", started_at=t2 - 10, finished_at=t2, status="scope_violation",
             worker_status="quota_exhausted", duration_s=3.0),
        _rec("rl1", "claude_code", started_at=t_rl - 5, finished_at=t_rl, status="rate_limited", duration_s=2.0),
        _rec("q3", "antigravity_agent", started_at=t_old - 5, finished_at=t_old, status="quota_exhausted",
             duration_s=2.0),
        _rec("rl2", "antigravity_agent", started_at=t_rl - 10, finished_at=t_rl, status="rate_limited",
             duration_s=1.0),
    ]
    u = compute_usage(recs, now=now)
    qe_c5 = u["5h"]["claude_code"]["quota_exhausted"]
    assert qe_c5["count"] == 2 and qe_c5["last_at_epoch"] == round(t2, 3) and isinstance(qe_c5["last_at"], str)
    rl_c5 = u["5h"]["claude_code"]["rate_limited"]
    assert rl_c5["count"] == 1 and rl_c5["last_at_epoch"] == round(t_rl, 3) and isinstance(rl_c5["last_at"], str)
    assert u["5h"]["antigravity_agent"]["quota_exhausted"]["count"] == 0
    assert u["5h"]["antigravity_agent"]["rate_limited"]["count"] == 1
    qe_a7 = u["7d"]["antigravity_agent"]["quota_exhausted"]
    assert qe_a7["count"] == 1 and qe_a7["last_at_epoch"] == round(t_old, 3)


def test_live_running_vs_stale_running_duration():
    now = 1_800_000_000.0
    recs = [
        {"job_id": "live1", "tool": "claude_code", "status": "running", "started_at": now - 120.0,
         "finished_at": None, "result": None, "server_pid": 111, "server_created": 1.0},
        {"job_id": "stale1", "tool": "antigravity_agent", "status": "running", "started_at": now - 3000.0,
         "finished_at": None, "result": None, "server_pid": 999, "server_created": 2.0},
    ]
    u = compute_usage(recs, now=now, is_alive=lambda pid, _c: pid == 111)
    assert u["5h"]["claude_code"]["jobs"] == 1 and u["5h"]["claude_code"]["duration_s"] == 120.0
    assert u["5h"]["antigravity_agent"]["jobs"] == 1 and u["5h"]["antigravity_agent"]["duration_s"] == 0.0
    assert u["5h"]["share"]["claude_code"] == 1.0


def test_legacy_missing_and_corrupt_records_never_crash():
    now = 1_800_000_000.0
    recs = [
        None,
        "not a dict",
        [],
        {},
        {"job_id": "unknown", "tool": "other_tool", "started_at": now - 10},
        # Missing result & finished_at, fallback to started_at
        {"job_id": "old1", "tool": "claude_code", "started_at": now - 100},
        # Finished without result.duration_s -> fallback finished_at - started_at
        {"job_id": "old2", "tool": "antigravity_agent", "started_at": now - 200, "finished_at": now - 150,
         "result": None},
        # Corrupt numeric types (bool, NaN, inf, strings, negative)
        {"job_id": "weird", "tool": "claude_code", "started_at": now - 50, "finished_at": now - 40,
         "result": {"duration_s": True, "cost_usd_cumulative": float("nan"), "cost_usd": math.inf}},
        {"job_id": "neg", "tool": "claude_code", "started_at": now - 30, "finished_at": now - 20,
         "result": {"duration_s": -5, "cost_usd_cumulative": -1.0}},
        {"job_id": "badts", "tool": "claude_code", "started_at": "yesterday", "finished_at": True},
    ]
    u = compute_usage(recs, now=now)
    assert u["5h"]["claude_code"]["jobs"] == 3  # old1, weird, neg
    assert u["5h"]["claude_code"]["duration_s"] == 20.0  # weird (10s fallback) + neg (10s fallback)
    assert u["5h"]["claude_code"]["cost_usd"] == 0.0
    assert u["5h"]["antigravity_agent"]["jobs"] == 1 and u["5h"]["antigravity_agent"]["duration_s"] == 50.0


def test_job_manager_status_includes_cross_instance_usage(settings):
    mgr = JobManager(settings)
    now = time.time()
    foreign_rec = _rec("foreign-1", "antigravity_agent", started_at=now - 120, finished_at=now - 60,
                       duration_s=60.0, server_pid=os.getpid() + 100000)
    own_rec = _rec("own-1", "claude_code", started_at=now - 240, finished_at=now - 60,
                   duration_s=180.0, cost_usd_cumulative=0.75, session_id="s-own", server_pid=os.getpid())
    (mgr.jobs_dir / "foreign-1.json").write_text(json.dumps(foreign_rec), encoding="utf-8")
    (mgr.jobs_dir / "own-1.json").write_text(json.dumps(own_rec), encoding="utf-8")
    (mgr.jobs_dir / "corrupt.json").write_text("{broken json", encoding="utf-8")

    st = mgr.status()
    assert "usage" in st
    w5 = st["usage"]["5h"]
    assert w5["claude_code"]["jobs"] == 1 and w5["claude_code"]["cost_usd"] == 0.75
    assert w5["antigravity_agent"]["jobs"] == 1 and w5["antigravity_agent"]["duration_s"] == 60.0
    assert w5["share"] == {"claude_code": 0.75, "antigravity_agent": 0.25, "total_duration_s": 240.0}


def test_claude_quota_latest_and_log_fallback(tmp_path):
    now = 1_800_000_000.0
    older = _rec("c-old", "claude_code", started_at=now - 3600, finished_at=now - 3500, duration_s=100)
    older["result"]["rate_limit"] = {
        "five_hour": {"utilization": 0.50, "resetsAt": 1797175800, "status": "allowed"},
        "seven_day": {"utilization": 0.15, "resetsAt": 1797174000, "status": "allowed"},
    }
    newer = _rec("c-new", "claude_code", started_at=now - 300, finished_at=now - 200, duration_s=100)
    newer["result"]["rate_limit"] = {
        "five_hour": {"utilization": 0.89, "resetsAt": 1797175800, "status": "allowed"},
        "seven_day": {"utilization": 0.20, "resetsAt": 1797174000, "status": "allowed"},
        "written_at": "2026-12-13T13:48:44.052Z",
    }
    u = compute_usage([older, newer], now=now)
    cq = u["claude_quota"]
    assert cq is not None and cq["job_id"] == "c-new"
    assert cq["five_hour"]["utilization"] == 0.89 and cq["five_hour"]["resets_at_epoch"] == 1797175800
    assert isinstance(cq["five_hour"]["resets_at"], str) and cq["five_hour"]["status"] == "allowed"
    assert cq["seven_day"]["utilization"] == 0.2 and cq["seven_day"]["resets_at_epoch"] == 1797174000
    assert isinstance(cq["sampled_at"], str) and cq["sampled_at_epoch"] > 0

    # Pre-v2.3.0 legacy record without result.rate_limit falls back to reading log_dir/stdout.txt.
    log_dir = tmp_path / "legacy_log"
    log_dir.mkdir()
    (log_dir / "stdout.txt").write_text(
        json.dumps({
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "unifiedWindows": {
                    "five_hour": {"utilization": 0.91, "resetsAt": 1797175800, "status": "allowed"},
                    "seven_day": {"utilization": 0.22, "resetsAt": 1797174000, "status": "allowed"},
                },
            },
            "written_at": "2026-12-13T13:50:00.000Z",
        }) + "\n",
        encoding="utf-8",
    )
    legacy = _rec("c-legacy", "claude_code", started_at=now - 100, finished_at=now - 50, duration_s=50)
    legacy["log_dir"] = str(log_dir)
    u_leg = compute_usage([legacy], now=now)
    assert u_leg["claude_quota"]["job_id"] == "c-legacy"
    assert u_leg["claude_quota"]["five_hour"]["utilization"] == 0.91
    assert u_leg["claude_quota"]["seven_day"]["utilization"] == 0.22

    # high_water flag: True when util >= 0.85 and resets_in_s >= 1800; False when < 30m or already reset.
    hw_rec = _rec("c-hw", "claude_code", started_at=now - 60, finished_at=now - 10, duration_s=50)
    hw_rec["result"]["rate_limit"] = {
        "five_hour": {"utilization": 0.89, "resetsAt": int(now + 3600), "status": "allowed"},
    }
    cq_hw = compute_usage([hw_rec], now=now)["claude_quota"]
    assert cq_hw["high_water"] is True and cq_hw["stale"] is False and cq_hw["five_hour_resets_in_min"] == 60.0
    assert cq_hw["sampled_at_epoch"] == round(now - 10, 3)  # fallback when written_at absent

    cq_near = compute_usage([hw_rec], now=now + 2400)["claude_quota"]  # only 20 min left
    assert cq_near["high_water"] is False and cq_near["stale"] is False and cq_near["five_hour_resets_in_min"] == 20.0

    cq_reset = compute_usage([hw_rec], now=now + 4000)["claude_quota"]  # already reset
    assert cq_reset["stale"] is True and cq_reset["high_water"] is False and cq_reset["five_hour"]["resets_in_s"] == 0


def test_agy_tokens_accumulated_per_window():
    now = 1_800_000_000.0
    a1 = _rec("a1", "antigravity_agent", started_at=now - 600, finished_at=now - 550, duration_s=50)
    a1["result"]["usage"] = {"input_tokens": 1000, "output_tokens": 234, "total_tokens": 1234}
    a2 = _rec("a2", "antigravity_agent", started_at=now - 300, finished_at=now - 250, duration_s=50)
    a2["result"]["usage"] = {"total_tokens": 2000}
    a_old = _rec("a-old", "antigravity_agent", started_at=now - 2 * 86400, finished_at=now - 2 * 86400 + 40,
                 duration_s=40)
    a_old["result"]["usage"] = {"total_tokens": 5000}
    a_bad = _rec("a-bad", "antigravity_agent", started_at=now - 100, finished_at=now - 90, duration_s=10)
    a_bad["result"]["usage"] = {"total_tokens": True}

    u = compute_usage([a1, a2, a_old, a_bad], now=now)
    assert u["5h"]["antigravity_agent"]["tokens"] == 3234
    assert u["7d"]["antigravity_agent"]["tokens"] == 8234
