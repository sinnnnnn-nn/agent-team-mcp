"""Process runner: timeout/cancel tree cleanup, stdio hygiene, unicode cwd."""

from __future__ import annotations

import asyncio
import sys

import pytest

from agent_team_mcp.procs import run_worker
from conftest import FAKE, FAKE_PATH, wait_gone


async def test_timeout_kills_tree(tmp_path):
    pf = tmp_path / "c.pid"
    r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=5,
                         stdin_text=f"#FAKE spawn-child-then-sleep 600 {pf}\n")
    assert r.timed_out and r.duration_s < 15
    assert wait_gone(r.pid) and wait_gone(int(pf.read_text()))


async def test_orphan_grandchild_killed(tmp_path):
    pf = tmp_path / "c.pid"
    r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=30,
                         stdin_text=f"#FAKE spawn-orphan {pf}\n")
    assert r.exit_code == 0 and r.job_object is True
    assert wait_gone(int(pf.read_text()))


async def test_cancel_kills_tree(tmp_path):
    pf = tmp_path / "c.pid"
    t = asyncio.create_task(run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=600,
                                       stdin_text=f"#FAKE spawn-child-then-sleep 600 {pf}\n"))
    await asyncio.sleep(3)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert wait_gone(int(pf.read_text()))


async def test_stdin_roundtrip_unicode(tmp_path):
    payload = "中文「引号」\"双引号\" \\反斜杠 🙂\n" * 2000 + "尾" * 100_000
    r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=60,
                         stdin_text="#FAKE echo\n" + payload)
    assert r.stdout.decode("utf-8") == payload


async def test_cmd_shim_tree_killed(tmp_path):
    pf = tmp_path / "c.pid"
    shim = tmp_path / "fakeclaude.cmd"
    shim.write_text(f'@"{sys.executable}" "{FAKE_PATH}" %*\r\n', encoding="utf-8")
    r = await run_worker([str(shim)], cwd=tmp_path, env=None, timeout_s=5,
                         stdin_text=f"#FAKE spawn-child-then-sleep 600 {pf}\n")
    assert r.timed_out and wait_gone(int(pf.read_text()))


async def test_cwd_chinese_and_space(tmp_path):
    d = tmp_path / "抖音 项目"
    d.mkdir()
    r = await run_worker(FAKE, cwd=d, env=None, timeout_s=30, stdin_text="#FAKE pwd\n")
    assert r.stdout.decode("utf-8").strip() == str(d)


async def test_env_passed(tmp_path):
    r = await run_worker(FAKE, cwd=tmp_path, env={"AGENT_TEAM_DEPTH": "1"}, timeout_s=30,
                         stdin_text="#FAKE env AGENT_TEAM_DEPTH\n")
    assert r.stdout.decode() == "1"


async def test_large_output_no_deadlock(tmp_path):
    r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=60, stdin_text="#FAKE bigout 20\n")
    assert r.exit_code == 0 and len(r.stdout) == 20 * 1024 * 1024
