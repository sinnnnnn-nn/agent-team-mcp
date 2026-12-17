"""Live monitoring: event feed, stream parsers, live tee, model/effort defaults and tier boost."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace

from agent_team_mcp.config import (
    AGY_NEON_MODELS,
    CLAUDE_EFFORTS,
    boost_agy_model,
    boost_claude_effort,
    load_settings,
)
from agent_team_mcp.live import EventFeed, parse_live_stream, parse_live_stream_full, summarize_live_stream
from agent_team_mcp.procs import LiveTee, ProcResult, run_worker
from agent_team_mcp.results import parse_agy, parse_claude
from conftest import FAKE, FIX

SECRET = "sk-ABCDEF1234567890"


# ---------------------------------------------------------------- event feed

def test_feed_append_recent_redact(tmp_path):
    feed = EventFeed(tmp_path, secrets=(SECRET,))
    feed.append("job_started", server_pid=1, role="all", job_id="j1", tool="claude_code", mode="code",
                model="opus", effort="medium", detail={"note": f"key {SECRET}"})
    feed.append("job_finished", server_pid=1, role="all", job_id="j1", status="success")
    raw = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    assert SECRET not in raw and "***" in raw
    rec = feed.recent()
    assert [r["kind"] for r in rec] == ["job_finished", "job_started"]  # newest first
    assert rec[1]["model"] == "opus" and rec[1]["effort"] == "medium" and rec[1]["ts"]
    assert feed.recent(limit=1)[0]["kind"] == "job_finished"


def test_feed_tolerates_corrupt_and_half_lines(tmp_path):
    feed = EventFeed(tmp_path)
    feed.append("a", server_pid=1, role="all")
    with open(tmp_path / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write("not json\n{\"kind\": \"half")
    assert [r["kind"] for r in feed.recent()] == ["a"]
    assert EventFeed(tmp_path / "missing").recent() == []


def test_feed_rotates(tmp_path):
    feed = EventFeed(tmp_path)
    feed.MAX_BYTES = 20_000
    feed.KEEP_LINES = 50
    for i in range(200):
        feed.append("job_pid", server_pid=1, role="all", job_id=f"j{i}", detail="x" * 100)
    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 200 and (tmp_path / "events.jsonl").stat().st_size < 40_000
    assert feed.recent(1)[0]["job_id"] == "j199"


# ---------------------------------------------------------------- stream parsing

def _log(tmp_path, fixture, cut: int = 0):
    d = tmp_path / "log"
    d.mkdir(exist_ok=True)
    data = (FIX / fixture).read_bytes()
    (d / "stdout.txt").write_bytes(data[:-cut] if cut else data)
    return d


def test_parse_claude_stream(tmp_path):
    d = _log(tmp_path, "claude_stream.ndjson")
    ev = parse_live_stream(d, "claude_code")
    kinds = [e["kind"] for e in ev]
    assert kinds == ["init", "thinking", "tool_use", "tool_result", "rate_limit", "tool_use", "tool_result",
                     "text", "result"]
    assert [e["index"] for e in ev] == list(range(len(ev)))
    assert ev[0]["title"] == "Init claude-opus-5-5"
    assert ev[2]["title"] == "Read E:\\repo\\calc.py" and "file_path" in ev[2]["body"]
    assert ev[3]["title"] == "Tool result" and ev[6]["title"] == "Tool error"
    assert ev[4]["meta"]["five_hour"] == 42.5 and ev[4]["meta"]["seven_day"] == 13
    assert ev[5]["title"] == "Grep def add"
    res = ev[-1]
    assert res["title"] == "Result: success" and res["meta"]["cost_usd"] == 0.1234
    assert res["meta"]["num_turns"] == 3 and res["meta"]["duration_ms"] == 12345 and res["meta"]["is_error"] is False
    assert set(res) == {"index", "ts", "kind", "title", "body", "meta"}
    s = summarize_live_stream(d, "claude_code")
    assert s["event_count"] == 9 and s["last_kind"] == "result" and s["turns"] == 3
    assert s["rate_limit"]["five_hour"] == 42.5 and s["stdout_bytes"] == (d / "stdout.txt").stat().st_size


def test_parse_claude_rate_limit_ratio(tmp_path):
    d = tmp_path / "rl"
    d.mkdir()
    line = json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "unifiedWindows": {"five_hour": {"utilization": 0.55}, "seven_day": {"utilization": 0.17}},
        },
    })
    (d / "stdout.txt").write_text(line + "\n", encoding="utf-8")
    ev = parse_live_stream(d, "claude_code")
    assert ev[0]["meta"]["five_hour"] == 55.0 and ev[0]["meta"]["seven_day"] == 17.0


def test_parse_claude_stream_half_line_while_running(tmp_path):
    d = _log(tmp_path, "claude_stream.ndjson", cut=40)  # result line half-written
    ev = parse_live_stream(d, "claude_code")
    assert ev[-1]["kind"] == "text" and len(ev) == 8
    s = summarize_live_stream(d, "claude_code")
    assert s["last_title"] == "Assistant" and s["turns"] == 3  # distinct assistant message ids


def test_parse_max_events_keeps_latest(tmp_path):
    d = _log(tmp_path, "claude_stream.ndjson")
    ev = parse_live_stream(d, "claude_code", max_events=2)
    assert [e["kind"] for e in ev] == ["text", "result"] and ev[-1]["index"] == 8
    full = parse_live_stream_full(d, "claude_code", max_events=2)
    assert full["total"] == 9 and len(full["events"]) == 2


def test_parse_agy_stream_merges_deltas(tmp_path):
    d = _log(tmp_path, "agy_stream.ndjson")
    ev = parse_live_stream(d, "antigravity_agent")
    assert [e["kind"] for e in ev] == ["init", "thinking", "tool_use", "text", "result"]
    assert ev[0]["title"] == "Init gemini-4-neon-high"
    assert ev[1]["body"] == "Reading calc.py" and ev[1]["meta"]["state"] == "done"
    assert "view_file" in ev[2]["title"]
    assert ev[3]["body"] == "Bug: add() subtracts."
    assert ev[4]["title"] == "Result: SUCCESS" and ev[4]["body"] == "Bug: add() subtracts."
    assert summarize_live_stream(d, "antigravity_agent")["turns"] == 2


def test_parse_agy_plain_json(tmp_path):
    d = _log(tmp_path, "agy_denied.json")
    ev = parse_live_stream(d, "antigravity_agent")
    assert ev[-1]["kind"] == "result" and ev[-1]["meta"]["denied"] == 1


def test_parse_deepseek(tmp_path):
    d = _log(tmp_path, "deepseek_ok.ndjson")
    ev = parse_live_stream(d, "deepseek_worker")
    kinds = [e["kind"] for e in ev]
    assert kinds[0] == "init" and "text" in kinds and kinds[-1] == "result"
    assert ev[-1]["title"] == "Result: completed" and ev[-1]["body"] == "OK"
    err = tmp_path / "err"
    err.mkdir()
    (err / "stdout.txt").write_text('{"type":"error","error":"boom"}\n{"type":"fin', encoding="utf-8")
    ev = parse_live_stream(err, "deepseek_worker")
    assert [e["kind"] for e in ev] == ["error"] and ev[0]["body"] == "boom"


def test_summary_missing_never_raises(tmp_path):
    s = summarize_live_stream(tmp_path / "nope", "claude_code")
    assert s == {"event_count": 0, "stdout_bytes": 0, "last_kind": "", "last_title": "", "last_ts": "",
                 "turns": 0, "rate_limit": None}
    assert summarize_live_stream(None, "x")["event_count"] == 0
    assert parse_live_stream(tmp_path / "nope", "claude_code") == []
    (tmp_path / "stdout.txt").write_bytes(b"\xff\xfe garbage {{{\n")
    assert parse_live_stream(tmp_path, "") == []


# ---------------------------------------------------------------- final-result parsing of stream output

def _pr(code, name):
    return ProcResult(1, code, (FIX / name).read_bytes(), b"", False, 1.0, True)


def test_parse_claude_stream_result(settings):
    r = parse_claude(_pr(0, "claude_stream.ndjson"), settings)
    assert r["ok"] and r["summary"] == "Bug: add() subtracts." and r["num_turns"] == 3
    assert r["session_id"] == "11111111-2222-3333-4444-555555555555" and r["cost_usd_cumulative"] == 0.1234


def test_parse_claude_stream_without_result_is_not_success(settings):
    data = b"\n".join((FIX / "claude_stream.ndjson").read_bytes().splitlines()[:-1])
    r = parse_claude(ProcResult(1, 1, data, b"", False, 1.0, True), settings)
    assert not r["ok"] and r["status"] == "bad_output"


def test_parse_agy_stream_result(settings):
    r = parse_agy(_pr(0, "agy_stream.ndjson"), settings)
    assert r["ok"] and r["session_id"] == "c0ffee00-0000-4000-8000-000000000001"
    assert r["summary"] == "Bug: add() subtracts." and r["num_turns"] == 2


def test_parse_agy_stream_denied(settings):
    line = json.dumps({"event": "result", "result": json.loads((FIX / "agy_denied.json").read_text())})
    data = (FIX / "agy_stream.ndjson").read_bytes().splitlines()[0] + b"\n" + line.encode()
    r = parse_agy(ProcResult(1, 0, data, b"", False, 1.0, True), settings)
    assert r["status"] == "permission_denied" and r["permission_denials"][0]["tool_name"] == "Bash"


# ---------------------------------------------------------------- live tee

def test_live_tee_redacts_across_chunks(tmp_path):
    p = tmp_path / "out.txt"
    tee = LiveTee(p, (SECRET,))
    tee.write(b"line1 sk-ABCDEF")
    tee.write(b"1234567890 end\nline2 ")
    assert p.read_bytes() == b"line1 *** end\n"  # flushed up to the newline, tail held
    tee.write(b"x" * (LiveTee.HOLD_LIMIT + 10) + SECRET.encode()[:5])
    tee.write(SECRET.encode()[5:] + b"\n")
    tee.close()
    data = p.read_bytes()
    assert SECRET.encode() not in data and data.endswith(b"***\n")


def test_live_tee_redacts_secret_straddling_hold_limit_cut(tmp_path):
    p = tmp_path / "straddle.txt"
    tee = LiveTee(p, (SECRET,))
    # Place a complete secret straddling the exact `len(pending) - keep` cut boundary in a single >64KB chunk.
    pad_len = LiveTee.HOLD_LIMIT + 100
    chunk = b"A" * pad_len + SECRET.encode() + b"B" * (tee.keep - 5)
    tee.write(chunk)
    # Even BEFORE close() (e.g., cancelled/killed mid-run), plaintext secret must NEVER hit disk!
    assert SECRET.encode() not in p.read_bytes()
    tee.write(b"C" * (tee.keep + 10) + b"\n")
    after = p.read_bytes()
    assert SECRET.encode() not in after and b"***" in after
    tee.close()
    assert SECRET.encode() not in p.read_bytes()


def test_live_tee_no_secrets_writes_immediately(tmp_path):
    p = tmp_path / "out.txt"
    tee = LiveTee(p, ())
    tee.write(b"partial")
    assert p.read_bytes() == b"partial"
    tee.close()


async def test_run_worker_streams_live(tmp_path):
    out, err = tmp_path / "logs" / "stdout.txt", tmp_path / "logs" / "stderr.txt"
    payload = f"hello {SECRET}\n" * 3
    r = await run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=30, stdin_text="#FAKE echo\n" + payload,
                         live_stdout_path=out, live_stderr_path=err, secrets=(SECRET,))
    assert r.stdout.decode() == payload  # in-memory copy stays raw for parsing
    assert out.read_text(encoding="utf-8") == "hello ***\n" * 3 and err.read_text(encoding="utf-8") == ""


async def test_run_worker_file_visible_while_running(tmp_path):
    import asyncio
    shutil.copy(FIX / "claude_stream.ndjson", tmp_path / "s.ndjson")
    out = tmp_path / "logs" / "stdout.txt"
    task = asyncio.create_task(run_worker(FAKE, cwd=tmp_path, env=None, timeout_s=60,
                                          stdin_text=f"#FAKE emit-sleep {tmp_path / 's.ndjson'} 30\n",
                                          live_stdout_path=out))
    try:
        for _ in range(100):
            await asyncio.sleep(0.1)
            if summarize_live_stream(out.parent, "claude_code")["last_kind"] == "result":
                break
        assert summarize_live_stream(out.parent, "claude_code")["event_count"] == 9
        assert not task.done()
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------- model / effort defaults

def test_boost_ladders():
    assert CLAUDE_EFFORTS == ("low", "medium", "high", "xhigh", "max")
    assert boost_claude_effort("medium", 0) == "medium"
    assert boost_claude_effort("medium", 1) == "high"
    assert boost_claude_effort("high", 1) == "xhigh"
    assert boost_claude_effort("high", 9) == "max"
    assert boost_claude_effort("weird", 2) == "weird"
    assert boost_agy_model("gemini-4-neon-high", 1) == "gemini-4-neon-xhigh"
    assert boost_agy_model("gemini-4-neon-low", 2) == "gemini-4-neon-high"
    assert boost_agy_model("gemini-4-neon-medium", 99) == AGY_NEON_MODELS[-1]
    assert boost_agy_model("gemini-3-pro", 2) == "gemini-3-pro"


def test_effective_defaults(tmp_path):
    s = load_settings({"LOCALAPPDATA": str(tmp_path), "USERPROFILE": str(tmp_path)})
    assert s.tier_boost == 0
    assert s.effective_claude("review") == ("opus", "high")
    assert s.effective_claude("code") == ("opus", "medium")
    assert s.effective_agy("review") == ("gemini-4-neon-high", "")
    assert s.effective_agy("code") == ("gemini-4-neon-high", "")
    view = s.model_defaults_view()
    assert set(view) == {"normal", "effective"}
    assert set(view["normal"]) == {"claude_review", "claude_code", "agy_review", "agy_code"}
    assert view["normal"] == view["effective"]


def test_effective_with_boost_and_overrides(tmp_path):
    s = load_settings({"LOCALAPPDATA": str(tmp_path), "USERPROFILE": str(tmp_path), "AGENT_TEAM_TIER_BOOST": "1",
                       "AGENT_TEAM_MODEL_CLAUDE_CODE": "sonnet", "AGENT_TEAM_EFFORT_CLAUDE_REVIEW": "xhigh",
                       "AGENT_TEAM_MODEL_AGY_CODE": "gemini-4-neon-medium"})
    assert s.tier_boost == 1
    assert s.effective_claude("review") == ("opus", "max")
    assert s.effective_claude("code") == ("sonnet", "high")
    assert s.effective_agy("review") == ("gemini-4-neon-xhigh", "")
    assert s.effective_agy("code") == ("gemini-4-neon-high", "")
    # explicit overrides are used verbatim, no boost
    assert s.effective_claude("code", "haiku", "low") == ("haiku", "low")
    assert s.effective_agy("code", "gemini-4-neon-low", "high") == ("gemini-4-neon-low", "high")
    view = s.model_defaults_view()
    assert view["normal"]["claude_review"] == {"model": "opus", "effort": "xhigh"}
    assert view["effective"]["claude_review"] == {"model": "opus", "effort": "max"}
    assert replace(s, tier_boost=0).effective_claude("review") == ("opus", "xhigh")
