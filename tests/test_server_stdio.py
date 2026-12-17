"""End-to-end: launch the real server over stdio with fake workers."""

from __future__ import annotations

from agent_team_mcp.config import VERSION
import asyncio
import json
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import psutil
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from conftest import FAKE, FIX, git, wait_gone

SRC = Path(__file__).resolve().parents[1] / "src"


def server_env(tmp_path: Path, **extra: str) -> dict:
    env = dict(os.environ)
    for k in ("AGENT_TEAM_DEPTH", "AGENT_TEAM_ROLE"):
        env.pop(k, None)
    env.update({
        "AGENT_TEAM_ROLE": "all",
        "AGENT_TEAM_CLAUDE_CMD": json.dumps(FAKE),
        "AGENT_TEAM_AGY_CMD": json.dumps(FAKE),
        "AGENT_TEAM_DEEPSEEK_CMD": json.dumps(FAKE),
        "AGENT_TEAM_STATE_DIR": str(tmp_path / "state"),
        "AGENT_TEAM_CLIENT_TIMEOUT": "120",
        "PYTHONPATH": str(SRC),
    })
    env.update(extra)
    return env


def _payload(res) -> dict:
    sc = getattr(res, "structured_content", None)
    if isinstance(sc, dict):
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads(res.content[0].text)


@asynccontextmanager
async def server(tmp_path: Path, **extra: str):
    params = StdioServerParameters(command=sys.executable, args=["-m", "agent_team_mcp.server"],
                                   env=server_env(tmp_path, **extra), cwd=str(tmp_path))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()

            async def call(name: str, **args):
                return _payload(await session.call_tool(name, args))

            call.session = session  # type: ignore[attr-defined]
            yield call


async def tool_names(call) -> set:
    return {t.name for t in (await call.session.list_tools()).tools}


async def test_tools_listed_per_role(tmp_path):
    async with server(tmp_path) as call:
        assert {"claude_code", "antigravity_agent", "deepseek_worker", "team_status", "job_result",
                "cancel_job"} <= await tool_names(call)
    async with server(tmp_path, AGENT_TEAM_ROLE="antigravity") as call:
        names = await tool_names(call)
        assert "claude_code" in names and "antigravity_agent" not in names
    async with server(tmp_path, AGENT_TEAM_ROLE="claude") as call:
        names = await tool_names(call)
        assert "antigravity_agent" in names and "claude_code" not in names and "deepseek_worker" in names


async def test_nested_server_has_no_dispatch(tmp_path):
    async with server(tmp_path, AGENT_TEAM_DEPTH="1") as call:
        assert await tool_names(call) == {"team_status"}
        assert (await call("team_status"))["nested"] is True


async def test_status_version(tmp_path):
    async with server(tmp_path) as call:
        s = await call("team_status")
        assert s["version"] == VERSION and s["running"] == [] and s["job_object_available"] is True
        assert s["tier_boost"] == 0 and "team_monitor" in s["tools"]
        assert set(s["usage"]) == {"5h", "7d", "claude_quota", "agy_quota", "note"}
        assert s["usage"]["claude_quota"] is None
        assert isinstance(s["usage"]["agy_quota"], dict)
        assert s["usage"]["5h"]["antigravity_agent"]["tokens"] == 0
        assert s["usage"]["5h"]["share"] == {"claude_code": None, "antigravity_agent": None, "total_duration_s": 0.0}
        assert s["model_defaults"]["effective"]["claude_review"] == {"model": "opus", "effort": "high"}
        assert s["model_defaults"]["effective"]["agy_code"]["model"] == "gemini-4-neon-high"
    async with server(tmp_path, AGENT_TEAM_TIER_BOOST="1") as call:
        s = await call("team_status")
        assert s["tier_boost"] == 1
        eff = s["model_defaults"]["effective"]
        assert eff["claude_review"]["effort"] == "xhigh" and eff["claude_code"]["effort"] == "high"
        assert eff["agy_review"]["model"] == "gemini-4-neon-xhigh"
        assert s["model_defaults"]["normal"]["claude_code"]["effort"] == "medium"


async def test_review_ok(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("claude_code", PROMPT=f"#FAKE emit {FIX / 'claude_success.json'}\n", mode="review",
                       cd=str(git_repo))
        assert r["ok"] and r["status"] == "success" and r["SESSION_ID"] and Path(r["log_dir"]).is_dir()


async def test_worker_gets_depth_and_preamble(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("deepseek_worker", PROMPT="#FAKE env AGENT_TEAM_DEPTH\n", cd=str(git_repo),
                       permission_mode="read-only")
        log_dir = Path(r["log_dir"])
        assert (log_dir / "stdout.txt").read_text(encoding="utf-8") == "1"
        assert "不要调用 agent-team" in (log_dir / "prompt.txt").read_text(encoding="utf-8")


async def test_review_writes_flagged(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("claude_code", PROMPT="#FAKE touch src/a.py\n", mode="review", cd=str(git_repo))
        assert r["status"] == "review_modified_files" and r["modified_files"] == ["src/a.py"]


async def test_scope_violation(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("deepseek_worker", PROMPT="#FAKE touch src/a.py docs/readme.md\n", cd=str(git_repo),
                       allowed_paths=["src/a.py"])
        assert r["status"] == "scope_violation" and r["out_of_scope_files"] == ["docs/readme.md"]
        assert r["changed_files"] == ["src/a.py"] and r["worker_status"] == "failed"


async def test_missing_allowed_paths(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("claude_code", PROMPT="x", mode="code", cd=str(git_repo))
        assert r["status"] == "rejected" and r["reason"] == "missing_allowed_paths"


async def test_not_a_git_repo_and_forbidden(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    async with server(tmp_path) as call:
        r = await call("deepseek_worker", PROMPT="x", cd=str(plain), allowed_paths=["a.txt"])
        assert r["reason"] == "not_a_git_repo"
        r = await call("claude_code", PROMPT="x", mode="code", cd=str(plain), allowed_paths=["a"],
                       allowed_commands=["git push"])
        assert r["reason"] == "forbidden_command"


async def test_overlap_rejected(tmp_path, git_repo):
    async with server(tmp_path) as call:
        first = await call("deepseek_worker", PROMPT="#FAKE sleep 5\n", cd=str(git_repo), allowed_paths=["src"],
                           wait_s=0)
        assert first["status"] == "running"
        r = await call("deepseek_worker", PROMPT="#FAKE sleep 1\n", cd=str(git_repo), allowed_paths=["src/a.py"])
        assert r["reason"] == "path_conflict" and r["detail"]["job_id"] == first["job_id"]


async def test_wait_then_job_result(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("deepseek_worker", PROMPT="#FAKE sleep 6\n", cd=str(git_repo), allowed_paths=["src"],
                       wait_s=1)
        assert r["status"] == "running"
        st = await call("team_status")
        assert [j["job_id"] for j in st["running"]] == [r["job_id"]] and st["running"][0]["alive"] is True
        final = await call("job_result", job_id=r["job_id"], wait_s=30)
        assert final["status"] == "failed" and final["reason"] == "truncated"
        assert (await call("team_status"))["running"] == []


async def test_agy_exclusive_and_denied(tmp_path, git_repo):
    async with server(tmp_path) as call:
        first = await call("antigravity_agent", PROMPT="#FAKE sleep 4\n", cd=str(git_repo), wait_s=0)
        busy = await call("antigravity_agent", PROMPT="#FAKE sleep 1\n", cd=str(git_repo), wait_s=0)
        assert busy["reason"] == "worker_busy" and busy["detail"]["job_id"] == first["job_id"]
        await call("job_result", job_id=first["job_id"], wait_s=30)
        r = await call("antigravity_agent", PROMPT=f"#FAKE emit {FIX / 'agy_denied.json'}\n", cd=str(git_repo),
                       mode="code", allowed_paths=["src"])
        assert r["status"] == "permission_denied" and r["permission_denials"][0]["tool_name"] == "Bash"


async def test_agy_long_prompt_spills_to_file(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("antigravity_agent", PROMPT="#FAKE sleep 0\n" + "长" * 20000, cd=str(git_repo))
        task = Path(r["log_dir"]) / "task.md"
        assert task.is_file() and "长" * 20000 in task.read_text(encoding="utf-8")


async def test_session_mixup_rejected(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("claude_code", PROMPT=f"#FAKE emit {FIX / 'claude_success.json'}\n", mode="review",
                       cd=str(git_repo))
        sid = r["SESSION_ID"]
        bad = await call("deepseek_worker", PROMPT="x", cd=str(git_repo), SESSION_ID=sid, allowed_paths=["src"])
        assert bad["reason"] == "tool_mismatch"
        other = tmp_path / "other"
        other.mkdir()
        bad = await call("claude_code", PROMPT="x", cd=str(other), SESSION_ID=sid)
        assert bad["reason"] == "cwd_mismatch"


async def test_head_moved(tmp_path, git_repo):
    (git_repo / "src" / "a.py").write_text("dirty\n", encoding="utf-8")
    async with server(tmp_path) as call:
        r = await call("deepseek_worker", PROMPT="#FAKE commit\n", cd=str(git_repo), allowed_paths=["src"])
        assert r["status"] == "head_moved" and r["head_moved"] is True


async def test_cancel_job(tmp_path, git_repo):
    pf = tmp_path / "c.pid"
    async with server(tmp_path) as call:
        r = await call("deepseek_worker", PROMPT=f"#FAKE spawn-child-then-sleep 600 {pf}\n", cd=str(git_repo),
                       allowed_paths=["src"], wait_s=2)
        c = await call("cancel_job", job_id=r["job_id"])
        assert c["status"] == "cancelled" and wait_gone(int(pf.read_text()))


async def test_server_killed_mid_job(tmp_path, git_repo):
    pf = tmp_path / "c.pid"
    params = StdioServerParameters(command=sys.executable, args=["-m", "agent_team_mcp.server"],
                                   env=server_env(tmp_path), cwd=str(tmp_path))
    job_id = None
    with pytest.raises(BaseException):
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                res = _payload(await session.call_tool("deepseek_worker", {
                    "PROMPT": f"#FAKE spawn-child-then-sleep 600 {pf}\n", "cd": str(git_repo),
                    "allowed_paths": ["src"], "wait_s": 2}))
                job_id = res["job_id"]
                st = _payload(await session.call_tool("team_status", {}))
                server_pid = st["server_pid"]
                psutil.Process(server_pid).kill()
                await session.call_tool("team_status", {}, read_timeout_seconds=5)
    assert job_id and wait_gone(int(pf.read_text()), timeout=10)
    async with server(tmp_path) as call:
        recent = {j["job_id"]: j["status"] for j in (await call("team_status"))["recent"]}
        assert recent[job_id] == "aborted_by_restart"


def _meta(obj) -> dict:
    return getattr(obj, "meta", None) or getattr(obj, "_meta", None) or {}


async def test_monitor_tool_resource_and_app_tools(tmp_path):
    async with server(tmp_path) as call:
        tools = {t.name: t for t in (await call.session.list_tools()).tools}
        mon = _meta(tools["team_monitor"])
        assert mon["ui"]["resourceUri"] == "ui://agent-team/monitor.html"
        eps = mon["com.google.antigravity/ui"]["entrypoints"]
        assert {"type": "aux_pane", "title": "Agent Team Monitor", "hideFloatingComposer": True} in eps
        assert {"type": "global", "title": "Agent Team"} in eps
        for name in ("_ui_snapshot", "_ui_job_detail", "_ui_cancel_job"):
            assert _meta(tools[name]) == {"ui": {"visibility": ["app"]}}
        res = await call.session.read_resource("ui://agent-team/monitor.html")
        content = res.contents[0]
        assert content.mime_type == "text/html;profile=mcp-app" and "<html" in content.text.lower()
        assert VERSION in content.text and "quota_exhausted" in content.text and "rate_limited" in content.text
        listed = {str(r.uri): r for r in (await call.session.list_resources()).resources}
        assert listed["ui://agent-team/monitor.html"].mime_type == "text/html;profile=mcp-app"
        snap = await call("team_monitor", job_id="abc")
        assert snap["focus_job_id"] == "abc" and snap["server"]["version"] == VERSION
        assert set(snap["server"]["workers"]) == {"claude", "agy", "deepseek"}
        assert snap["running"] == [] and isinstance(snap["events"], list)
        missing = await call("_ui_job_detail", job_id="nope")
        assert missing == {"ok": False, "status": "rejected", "reason": "unknown_job", "detail": {"job_id": "nope"}}


async def test_monitor_ui_html_override(tmp_path):
    page = tmp_path / "m.html"
    page.write_text("<html><body>custom monitor</body></html>", encoding="utf-8")
    async with server(tmp_path, AGENT_TEAM_UI_HTML=str(page)) as call:
        res = await call.session.read_resource("ui://agent-team/monitor.html")
        assert "custom monitor" in res.contents[0].text


async def test_nested_server_has_no_monitor(tmp_path):
    async with server(tmp_path, AGENT_TEAM_DEPTH="1") as call:
        assert (await call.session.list_resources()).resources == []


async def test_monitor_live_running_job(tmp_path, git_repo):
    async with server(tmp_path) as call:
        r = await call("claude_code", PROMPT=f"#FAKE emit-sleep {FIX / 'claude_stream.ndjson'} 60\n",
                       mode="review", cd=str(git_repo), wait_s=0, task_label="live", effort="xhigh")
        assert r["status"] == "running"
        job_id = r["job_id"]
        row = None
        for _ in range(100):
            snap = await call("_ui_snapshot", limit_events=50, limit_recent=5)
            rows = [x for x in snap["running"] if x["job_id"] == job_id]
            if rows and rows[0]["live_summary"]["last_kind"] == "result":
                row = rows[0]
                break
            await asyncio.sleep(0.1)
        assert row is not None, "live stream never showed up"
        assert row["model"] == "opus" and row["effort"] == "xhigh" and row["alive"] is True
        assert row["other_instance"] is False and row["task_label"] == "live" and row["log_dir"]
        assert row["live_summary"]["event_count"] == 9 and row["live_summary"]["rate_limit"]["five_hour"] == 42.5
        kinds = [e["kind"] for e in snap["events"] if e.get("job_id") == job_id]
        assert "job_started" in kinds and "job_pid" in kinds
        started = next(e for e in snap["events"] if e["kind"] == "job_started" and e["job_id"] == job_id)
        assert started["model"] == "opus" and started["effort"] == "xhigh"

        d = await call("_ui_job_detail", job_id=job_id, max_events=5)
        assert d["ok"] and d["job"]["status"] == "running" and d["job"]["effort"] == "xhigh"
        assert d["total_stream_events"] == 9 and len(d["stream_events"]) == 5
        assert d["stream_events"][-1]["kind"] == "result" and d["stdout_bytes"] > 0
        assert "不要调用 agent-team" in d["prompt"] and '"type":"result"' in d["raw_tail"]

        c = await call("_ui_cancel_job", job_id=job_id)
        assert c["status"] == "cancelled"
        snap = await call("_ui_snapshot")
        assert snap["running"] == []
        rec = next(x for x in snap["recent"] if x["job_id"] == job_id)
        assert rec["status"] == "cancelled" and rec["effort"] == "xhigh" and rec["ok"] is False
        assert {"changed_count", "out_of_scope_count", "denials_count", "summary_preview", "cost_usd",
                "num_turns", "duration_s", "started_at", "finished_at"} <= set(rec)
        assert snap["events"][0]["kind"] == "job_cancelled" and snap["events"][0]["job_id"] == job_id


async def test_dispatch_effort_in_result_and_rejections_logged(tmp_path, git_repo):
    async with server(tmp_path, AGENT_TEAM_TIER_BOOST="1") as call:
        r = await call("claude_code", PROMPT=f"#FAKE emit {FIX / 'claude_stream.ndjson'}\n", mode="review",
                       cd=str(git_repo))
        assert r["ok"] and r["model"] == "opus" and r["effort"] == "xhigh"  # high + boost 1
        assert r["summary"] == "Bug: add() subtracts."
        log_dir = Path(r["log_dir"])
        assert '"type":"result"' in (log_dir / "stdout.txt").read_text(encoding="utf-8")
        a = await call("antigravity_agent", PROMPT=f"#FAKE emit {FIX / 'agy_stream.ndjson'}\n", cd=str(git_repo))
        assert a["ok"] and a["model"] == "gemini-4-neon-xhigh" and a["summary"] == "Bug: add() subtracts."
        bad = await call("claude_code", PROMPT="x", cd=str(git_repo), effort="turbo")
        assert bad["reason"] == "bad_effort"
        rejected = await call("claude_code", PROMPT="x", mode="code", cd=str(git_repo))
        assert rejected["reason"] == "missing_allowed_paths"
        events = (await call("_ui_snapshot"))["events"]
        assert [e["reason"] for e in events if e["kind"] == "dispatch_rejected"][:2] == [
            "missing_allowed_paths", "bad_effort"]
        finished = [e for e in events if e["kind"] == "job_finished"]
        assert len(finished) == 2 and finished[-1]["effort"] == "xhigh"
        assert not any(e["kind"] in ("team_status", "_ui_snapshot") for e in events)


def test_no_print():
    for p in SRC.rglob("*.py"):
        for line in p.read_text(encoding="utf-8").splitlines():
            if re.search(r"(?<![\w.])print\(", line):
                assert "file=sys.stderr" in line, f"{p}: {line}"


async def test_quota_exhausted_and_usage_ledger_e2e(tmp_path, git_repo):
    async with server(tmp_path) as call:
        # 1. Claude normal success (with cost)
        c_ok = await call("claude_code", PROMPT=f"#FAKE emit {FIX / 'claude_stream.ndjson'}\n",
                          mode="review", cd=str(git_repo))
        assert c_ok["ok"] and c_ok["status"] == "success"

        # 2. Claude quota exhausted via rate_limit_event(status=rejected)
        c_qe = await call("claude_code", PROMPT=f"#FAKE emit {FIX / 'claude_rate_limit_rejected.ndjson'} 1\n",
                          mode="review", cd=str(git_repo))
        assert not c_qe["ok"] and c_qe["status"] == "quota_exhausted"
        assert c_qe["quota_signal"] == "rate_limit_event:rejected"

        # 2b. Claude transient 429 -> rate_limited (separate from quota_exhausted)
        c_rl = await call("claude_code", PROMPT=f"#FAKE emit {FIX / 'claude_rate_limited.json'} 1\n",
                          mode="review", cd=str(git_repo))
        assert not c_rl["ok"] and c_rl["status"] == "rate_limited"
        assert c_rl["rate_limit_signal"] == "api_error_status:429"

        # 3. Claude normal failure stays failed
        c_fail = await call("claude_code", PROMPT=f"#FAKE emit {FIX / 'claude_is_error.json'} 1\n",
                            mode="review", cd=str(git_repo))
        assert not c_fail["ok"] and c_fail["status"] == "failed"

        # 4. agy quota exhausted via stderr (no stdout)
        a_qe_err = await call("antigravity_agent",
                              PROMPT=f"#FAKE emit - 1 {FIX / 'agy_quota_stderr.txt'}\n",
                              mode="review", cd=str(git_repo))
        assert not a_qe_err["ok"] and a_qe_err["status"] == "quota_exhausted"
        assert a_qe_err["quota_signal"].startswith("stderr:")

        # 4b. agy transient 429 RESOURCE_EXHAUSTED -> rate_limited
        a_rl_err = await call("antigravity_agent",
                              PROMPT=f"#FAKE emit - 1 {FIX / 'agy_rate_limited_stderr.txt'}\n",
                              mode="review", cd=str(git_repo))
        assert not a_rl_err["ok"] and a_rl_err["status"] == "rate_limited"
        assert a_rl_err["rate_limit_signal"].startswith("stderr:")

        # 5. agy quota exhausted via response
        a_qe_resp = await call("antigravity_agent",
                               PROMPT=f"#FAKE emit {FIX / 'agy_quota_response.json'} 1\n",
                               mode="review", cd=str(git_repo))
        assert not a_qe_resp["ok"] and a_qe_resp["status"] == "quota_exhausted"
        assert a_qe_resp["quota_signal"].startswith("response:")

        # 5b. agy normal success with usage.total_tokens (1234)
        a_ok = await call("antigravity_agent",
                          PROMPT=f"#FAKE emit {FIX / 'agy_stream.ndjson'}\n",
                          mode="review", cd=str(git_repo))
        assert a_ok["ok"] and a_ok["status"] == "success"

        # 6. agy normal failure stays failed
        a_fail = await call("antigravity_agent",
                            PROMPT=f"#FAKE emit {FIX / 'agy_failed.json'} 1\n",
                            mode="review", cd=str(git_repo))
        assert not a_fail["ok"] and a_fail["status"] == "failed"

        # 7. team_status.usage aggregates all dispatches, claude_quota, and agy tokens
        st = await call("team_status")
        w5 = st["usage"]["5h"]
        assert w5["claude_code"]["jobs"] == 4
        assert w5["claude_code"]["quota_exhausted"]["count"] == 1
        assert w5["claude_code"]["quota_exhausted"]["last_at"] is not None
        assert w5["claude_code"]["rate_limited"]["count"] == 1
        assert w5["claude_code"]["rate_limited"]["last_at"] is not None
        assert w5["claude_code"]["cost_usd"] > 0
        assert w5["antigravity_agent"]["jobs"] == 5
        assert w5["antigravity_agent"]["quota_exhausted"]["count"] == 2
        assert w5["antigravity_agent"]["rate_limited"]["count"] == 1
        assert w5["antigravity_agent"]["tokens"] == 1234
        assert "cost_usd" not in w5["antigravity_agent"]
        cq = st["usage"]["claude_quota"]
        assert cq is not None and cq["five_hour"]["utilization"] == 1.0 and cq["five_hour"]["status"] == "rejected"
        assert cq["seven_day"]["utilization"] == 0.42 and cq["sampled_at"] is not None
        share = w5["share"]
        assert share["total_duration_s"] > 0
        assert 0.0 <= share["claude_code"] <= 1.0 and 0.0 <= share["antigravity_agent"] <= 1.0
        assert abs((share["claude_code"] + share["antigravity_agent"]) - 1.0) <= 0.001
