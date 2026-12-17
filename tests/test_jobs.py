"""Job manager: survival across waiter cancel, capacity, conflicts, exclusivity, persistence."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from agent_team_mcp.errors import Rejected
from agent_team_mcp.jobs import JobManager
from agent_team_mcp.procs import run_worker
from agent_team_mcp.scope import norm_abs
from conftest import FAKE, wait_gone


@pytest.fixture
def mgr(settings):
    return JobManager(settings)


def slow_ok(seconds):
    async def runner(job):
        await asyncio.sleep(seconds)
        return {"ok": True, "status": "success"}
    return runner


def start(mgr, tmp_path, paths=(), runner=None, tool="deepseek_worker", exclusive=False):
    return mgr.start(tool=tool, mode="code", task_label="t", cwd=tmp_path, session_id=None,
                     allowed_paths=[norm_abs(tmp_path, p) for p in paths], runner=runner or slow_ok(3),
                     exclusive=exclusive)


async def test_request_cancel_does_not_kill_job(mgr, tmp_path):
    j = start(mgr, tmp_path)
    w = asyncio.create_task(mgr.wait(j.job_id, 30))
    await asyncio.sleep(1)
    w.cancel()
    await asyncio.sleep(3)
    assert mgr.result(j.job_id)["status"] == "success"


async def test_wait_returns_running_then_result(mgr, tmp_path):
    j = start(mgr, tmp_path, runner=slow_ok(2))
    r = await mgr.wait(j.job_id, 0.2)
    assert r["status"] == "running" and r["job_id"] == j.job_id
    assert (await mgr.wait(j.job_id, 10))["status"] == "success"


async def test_cancel_job(mgr, tmp_path):
    j = start(mgr, tmp_path, runner=slow_ok(60))
    await asyncio.sleep(0.1)
    assert (await mgr.cancel(j.job_id))["status"] == "cancelled"


async def test_capacity_rejected(mgr, tmp_path):
    for i in range(4):
        start(mgr, tmp_path, [f"d{i}"], runner=slow_ok(30))
    with pytest.raises(Rejected) as ei:
        start(mgr, tmp_path, ["d9"])
    assert ei.value.reason == "capacity" and len(ei.value.detail["running"]) == 4
    await mgr.shutdown()


async def test_path_conflict(mgr, tmp_path):
    start(mgr, tmp_path, ["src\\a"], runner=slow_ok(30))
    with pytest.raises(Rejected) as ei:
        start(mgr, tmp_path, ["src/a/x.py"])
    assert ei.value.reason == "path_conflict"
    start(mgr, tmp_path, ["src/b"])
    await mgr.shutdown()


async def test_concurrent_ids(mgr, tmp_path):
    a = start(mgr, tmp_path, ["a"], runner=slow_ok(30))
    b = start(mgr, tmp_path, ["b"], runner=slow_ok(30))
    assert a.concurrent_ids == {b.job_id} and b.concurrent_ids == {a.job_id}
    await mgr.shutdown()


async def test_exclusive_worker_busy(mgr, tmp_path):
    start(mgr, tmp_path, ["a"], runner=slow_ok(30), tool="antigravity_agent", exclusive=True)
    with pytest.raises(Rejected) as ei:
        start(mgr, tmp_path, ["b"], tool="antigravity_agent", exclusive=True)
    assert ei.value.reason == "worker_busy"
    await mgr.shutdown()
    start(mgr, tmp_path, ["b"], runner=slow_ok(0), tool="antigravity_agent", exclusive=True)


async def test_exclusive_seen_by_other_instance(settings, tmp_path):
    m1 = JobManager(settings)
    start(m1, tmp_path, ["a"], runner=slow_ok(30), tool="antigravity_agent", exclusive=True)
    m2 = JobManager(settings)
    m2.server_pid = m1.server_pid + 100000  # pretend to be another process
    with pytest.raises(Rejected) as ei:
        start(m2, tmp_path, ["b"], tool="antigravity_agent", exclusive=True)
    assert ei.value.reason == "worker_busy"
    await m1.shutdown()


async def test_status_alive_pid(mgr, tmp_path):
    async def runner(job):
        r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=30, stdin_text="#FAKE sleep 10\n",
                             on_start=lambda pid: mgr.set_pid(job, pid))
        return {"ok": True, "status": "success", "exit_code": r.exit_code}
    start(mgr, tmp_path, runner=runner)
    await asyncio.sleep(1.5)
    row = mgr.status()["running"][0]
    assert row["alive"] is True and isinstance(row["pid"], int)
    await mgr.shutdown()


def test_mark_stale(settings):
    m = JobManager(settings)
    (m.jobs_dir / "old.json").write_text(json.dumps(
        {"job_id": "old", "status": "running", "server_pid": 999999, "server_created": 1.0,
         "started_at": time.time()}), encoding="utf-8")
    assert m.mark_stale_on_startup() == 1
    assert json.loads((m.jobs_dir / "old.json").read_text(encoding="utf-8"))["status"] == "aborted_by_restart"


async def test_shutdown_kills_all(mgr, tmp_path):
    pids = []

    def runner_factory():
        async def runner(job):
            await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=60, stdin_text="#FAKE sleep 60\n",
                             on_start=lambda pid: pids.append(pid))
            return {"ok": True, "status": "success"}
        return runner
    start(mgr, tmp_path, ["a"], runner=runner_factory())
    start(mgr, tmp_path, ["b"], runner=runner_factory())
    await asyncio.sleep(1.5)
    await mgr.shutdown()
    assert len(pids) == 2 and all(wait_gone(p) for p in pids)
    assert all(j.status == "cancelled" for j in mgr.jobs.values())
