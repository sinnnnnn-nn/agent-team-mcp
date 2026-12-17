"""Result parsing for claude/agy/deepseek, truncation, redaction, logs."""

from __future__ import annotations

import json

from agent_team_mcp.config import load_settings
from agent_team_mcp.procs import ProcResult
from agent_team_mcp.results import (
    parse_agy,
    parse_claude,
    parse_deepseek,
    redact,
    truncate_middle,
    write_job_logs,
)
from conftest import FIX


def pr(code, name, stderr=b""):
    return ProcResult(1, code, (FIX / name).read_bytes(), stderr, False, 1.0, True)


def pr_raw(code, data):
    return ProcResult(1, code, data, b"", False, 1.0, True)


def pr_timeout():
    return ProcResult(1, None, b"", b"", True, 5.0, True)


def test_claude_success(settings):
    r = parse_claude(pr(0, "claude_success.json"), settings)
    assert r["ok"] and r["status"] == "success" and r["session_id"] and r["summary"] == "OK"


def test_claude_is_error(settings):
    assert parse_claude(pr(0, "claude_is_error.json"), settings)["status"] == "failed"


def test_claude_max_turns(settings):
    r = parse_claude(pr(1, "claude_max_turns.json"), settings)
    assert r["status"] == "failed" and r["errors"] == ["max turns"] and "max turns" in r["summary"]


def test_claude_bad_output(settings):
    assert parse_claude(pr_raw(0, b"not json"), settings)["status"] == "bad_output"


def test_claude_wrapper_log_lines(settings):
    data = b"[INIT] preflight\n" + (FIX / "claude_success.json").read_bytes()
    assert parse_claude(pr_raw(0, data), settings)["ok"]


def test_claude_timeout(settings):
    assert parse_claude(pr_timeout(), settings)["status"] == "timeout"


def test_denials_trimmed(settings):
    r = parse_claude(pr(0, "claude_denials.json"), settings)
    d = r["permission_denials"][0]
    assert set(d) == {"tool_name", "input_preview"} and len(d["input_preview"]) <= 200
    assert r["status"] == "permission_denied" and not r["ok"]


def test_cost_cumulative(settings):
    assert "cost_usd_cumulative" in parse_claude(pr(0, "claude_success.json"), settings)


def test_deepseek_ok(settings):
    r = parse_deepseek(pr(0, "deepseek_ok.ndjson"), settings)
    assert r["ok"] and r["summary"] == "OK" and r["session_id"].startswith("session-")


def test_deepseek_truncated(settings):
    r = parse_deepseek(pr(0, "deepseek_truncated.ndjson"), settings)
    assert r["status"] == "failed" and r["reason"] == "truncated" and r["bad_lines"] == 1


def test_deepseek_missing_credential(settings):
    stdout = json.dumps({"type": "final", "sessionId": "s", "reason": {
        "kind": "error", "error": {"code": "MISSING_CREDENTIAL", "message": "No key"}}}).encode()
    r = parse_deepseek(pr_raw(1, stdout), settings)
    assert r["status"] == "failed" and "DEEPSEEK_API_KEY" in r["summary"]


def test_agy_success(settings):
    r = parse_agy(pr(0, "agy_success.json"), settings)
    assert r["ok"] and r["status"] == "success" and r["session_id"] == "d3d961b7-84dc-4075-994c-6bc5e6ade7b7"


def test_agy_denied_is_not_success(settings):
    r = parse_agy(pr(0, "agy_denied.json", (FIX / "agy_denied_stderr.txt").read_bytes()), settings)
    assert not r["ok"] and r["status"] == "permission_denied"
    assert r["permission_denials"] == [{"tool_name": "Bash", "input_preview": "command"}]
    assert any("auto-denied" in e for e in r["errors"])


def test_agy_bad_output_and_timeout(settings):
    assert parse_agy(pr_raw(0, b"oops"), settings)["status"] == "bad_output"
    assert parse_agy(pr_timeout(), settings)["status"] == "timeout"


def test_truncate_middle():
    t = truncate_middle("头" + "x" * 9000 + "尾", 3000)
    assert len(t) <= 3000 and t.startswith("头") and t.endswith("尾") and "已截断" in t
    assert truncate_middle("short", 3000) == "short"


def test_redact():
    assert redact("key=sk-ABCDEF1234567890", ["sk-ABCDEF1234567890"]) == "key=***"


def test_logs_redacted(tmp_path, settings):
    secret = settings.secrets[0]
    r = ProcResult(1, 0, f"out {secret}".encode(), f"err {secret}".encode(), False, 1.0, True)
    write_job_logs(tmp_path, f"prompt {secret}", r, {"summary": f"s {secret}"}, settings.secrets)
    names = {"prompt.txt", "stdout.txt", "stderr.txt", "result.json"}
    assert names <= {p.name for p in tmp_path.iterdir()}
    for n in names:
        assert secret not in (tmp_path / n).read_text(encoding="utf-8")


# ---------------------------------------------------------------- quota_exhausted detection

def test_claude_rate_limit_event_rejected(settings):
    r = parse_claude(pr(1, "claude_rate_limit_rejected.ndjson"), settings)
    assert not r["ok"] and r["status"] == "quota_exhausted"
    assert r["quota_signal"] == "rate_limit_event:rejected"


def test_claude_normal_overage_rejected_stays_success(settings):
    # Matches real local claude.exe output: status="allowed" with overageStatus="rejected" must stay success.
    lines = [
        json.dumps({
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "overageStatus": "rejected",
                "overageDisabledReason": "org_level_disabled",
                "isUsingOverage": False,
                "unifiedWindows": {"five_hour": {"utilization": 0.79, "status": "allowed"}},
            },
        }),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK",
                    "session_id": "s1", "total_cost_usd": 0.04}),
    ]
    r = parse_claude(pr_raw(0, "\n".join(lines).encode()), settings)
    assert r["ok"] and r["status"] == "success" and "quota_signal" not in r


def test_claude_only_last_rate_limit_event_counts(settings):
    # Earlier rejected event followed by later allowed event + unrelated failure -> failed, not quota_exhausted.
    lines = [
        json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}),
        json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}),
        json.dumps({"type": "result", "subtype": "error", "is_error": True, "result": "Tool crashed",
                    "session_id": "s1"}),
    ]
    r = parse_claude(pr_raw(1, "\n".join(lines).encode()), settings)
    assert r["status"] == "failed" and "quota_signal" not in r


def test_claude_api_error_429_is_rate_limited_and_quota_takes_precedence(settings):
    # Plain 429 / rate_limit_error / rate limit exceeded -> rate_limited (NOT quota_exhausted)
    payload_429 = json.dumps({"type": "result", "subtype": "error", "is_error": True,
                              "api_error_status": 429, "result": "Too many requests", "session_id": "s1"}).encode()
    r429 = parse_claude(pr_raw(1, payload_429), settings)
    assert r429["status"] == "rate_limited" and r429["rate_limit_signal"] == "api_error_status:429"
    assert "quota_signal" not in r429

    for msg in ("API error: rate_limit_error", "Rate limit exceeded, slow down"):
        payload_rl = json.dumps({"type": "result", "subtype": "error", "is_error": True,
                                 "result": msg, "session_id": "s1"}).encode()
        rrl = parse_claude(pr_raw(1, payload_rl), settings)
        assert rrl["status"] == "rate_limited" and rrl["rate_limit_signal"].startswith("result:")

    # Explicit quota message takes precedence over 429!
    both = json.dumps({"type": "result", "subtype": "error", "is_error": True, "api_error_status": 429,
                       "result": "You've hit your limit · resets 5pm (UTC)", "session_id": "s1"}).encode()
    rb = parse_claude(pr_raw(1, both), settings)
    assert rb["status"] == "quota_exhausted" and rb["quota_signal"] == "result:hit your limit"

    r_txt = parse_claude(pr(1, "claude_quota_result.json"), settings)
    assert r_txt["status"] == "quota_exhausted" and r_txt["quota_signal"] == "result:hit your limit"


def test_claude_no_false_positive_on_review_prose_or_max_turns(settings):
    # exit_code != 0 with is_error=False: result contains review text quoting quota keywords -> failed, not quota.
    review_fail = json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "session_id": "s1",
        "result": "Reviewed code: check 'hit your limit' and 'rate_limit_error' handling.",
    }).encode()
    assert parse_claude(pr_raw(1, review_fail), settings)["status"] == "failed"

    # error_max_turns with quota words in result -> failed, not quota.
    max_turns = json.dumps({
        "type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": "s1",
        "result": "Stopped while editing rate_limit_error handler",
    }).encode()
    assert parse_claude(pr_raw(1, max_turns), settings)["status"] == "failed"


def test_claude_no_result_payload_with_rejected_event_is_quota(settings):
    data = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}).encode()
    r = parse_claude(pr_raw(1, data), settings)
    assert r["status"] == "quota_exhausted" and r["quota_signal"] == "rate_limit_event:rejected"


def test_claude_quota_patterns_configurable_and_lenient(tmp_path):
    base_env = {"LOCALAPPDATA": str(tmp_path), "USERPROFILE": str(tmp_path)}
    custom = load_settings({**base_env, "AGENT_TEAM_CLAUDE_QUOTA_PATTERNS": '["custom-quota-sentinel"]'})
    payload = json.dumps({"type": "result", "subtype": "error", "is_error": True,
                          "result": "Boom: CUSTOM-QUOTA-SENTINEL triggered"}).encode()
    r = parse_claude(pr_raw(1, payload), custom)
    assert r["status"] == "quota_exhausted" and r["quota_signal"] == "result:custom-quota-sentinel"

    disabled = load_settings({**base_env, "AGENT_TEAM_CLAUDE_QUOTA_PATTERNS": "[]"})
    assert parse_claude(pr(1, "claude_quota_result.json"), disabled)["status"] == "failed"

    # Invalid JSON env falls back to defaults without raising.
    bad = load_settings({**base_env, "AGENT_TEAM_CLAUDE_QUOTA_PATTERNS": "{not-json"})
    assert parse_claude(pr(1, "claude_quota_result.json"), bad)["status"] == "quota_exhausted"


def test_agy_quota_stderr_and_response(settings):
    # stderr with no JSON payload -> quota_exhausted (not bad_output)
    r_err = parse_agy(ProcResult(1, 1, b"", (FIX / "agy_quota_stderr.txt").read_bytes(), False, 1.0, True), settings)
    assert r_err["status"] == "quota_exhausted" and r_err["quota_signal"] == "stderr:individual quota reached"

    # failed payload with quota error in short response -> quota_exhausted
    r_resp = parse_agy(pr(1, "agy_quota_response.json"), settings)
    assert r_resp["status"] == "quota_exhausted" and r_resp["quota_signal"] == "response:individual quota reached"

    # silent exit-0 SUCCESS with empty response + quota in stderr -> quota_exhausted
    empty_ok = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": ""}).encode()
    r_silent = parse_agy(ProcResult(1, 0, empty_ok, (FIX / "agy_quota_stderr.txt").read_bytes(), False, 1.0, True),
                         settings)
    assert r_silent["status"] == "quota_exhausted" and r_silent["quota_signal"].startswith("stderr:")

    # normal failure remains failed
    assert parse_agy(pr(1, "agy_failed.json"), settings)["status"] == "failed"


def test_agy_no_false_positive_on_success_or_long_prose_or_stream_text(settings):
    # Successful review quoting RESOURCE_EXHAUSTED stays success.
    ok_review = json.dumps({"conversation_id": "c1", "status": "SUCCESS",
                            "response": "Checked RESOURCE_EXHAUSTED and Individual quota reached patterns."}).encode()
    assert parse_agy(pr_raw(0, ok_review), settings)["status"] == "success"

    # Failed payload with long (>500 char) response mentioning quota stays failed.
    long_fail = json.dumps({"conversation_id": "c1", "status": "ERROR",
                            "response": "Review notes: " + ("x" * 520) + " resource_exhausted"}).encode()
    assert parse_agy(pr_raw(1, long_fail), settings)["status"] == "failed"

    # Truncated stream with step_update mentioning quota stays bad_output; stream error event triggers rate_limited.
    trunc_text = json.dumps({"event": "step_update", "step": {"step_type": "agent_response",
                                                              "text": "Individual quota reached in docs"}}).encode()
    assert parse_agy(pr_raw(1, trunc_text), settings)["status"] == "bad_output"

    trunc_err = json.dumps({"event": "error", "error": "HTTP 429 RESOURCE_EXHAUSTED"}).encode()
    r_se = parse_agy(pr_raw(1, trunc_err), settings)
    assert r_se["status"] == "rate_limited" and r_se["rate_limit_signal"].startswith("stream_error:")

    # agy stderr transient 429 / resource_exhausted -> rate_limited; quota + 429 -> quota_exhausted.
    r_rl_err = parse_agy(ProcResult(1, 1, b"", (FIX / "agy_rate_limited_stderr.txt").read_bytes(), False, 1.0, True),
                         settings)
    assert r_rl_err["status"] == "rate_limited" and r_rl_err["rate_limit_signal"].startswith("stderr:")

    r_both = parse_agy(ProcResult(1, 1, b"", b"HTTP 429 RESOURCE_EXHAUSTED: Individual quota reached\n",
                                  False, 1.0, True), settings)
    assert r_both["status"] == "quota_exhausted" and r_both["quota_signal"] == "stderr:individual quota reached"

    # Old rate-limit line >20 lines earlier in stderr does not misclassify an unrelated later failure.
    old_stderr = b"HTTP 429 retry\n" + b"".join(f"normal log line {i}\n".encode() for i in range(25))
    assert parse_agy(ProcResult(1, 1, (FIX / "agy_failed.json").read_bytes(), old_stderr, False, 1.0, True),
                     settings)["status"] == "failed"


def test_agy_quota_patterns_configurable(tmp_path):
    s = load_settings({"LOCALAPPDATA": str(tmp_path), "USERPROFILE": str(tmp_path),
                       "AGENT_TEAM_AGY_QUOTA_PATTERNS": '["my-agy-cap"]'})
    r = parse_agy(ProcResult(1, 1, b"", b"Fatal: MY-AGY-CAP hit\n", False, 1.0, True), s)
    assert r["status"] == "quota_exhausted" and r["quota_signal"] == "stderr:my-agy-cap"


def test_claude_extracts_last_rate_limit_event_windows(settings):
    lines = [
        json.dumps({
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "unifiedWindows": {
                    "five_hour": {"utilization": 0.86, "resetsAt": 1797175800, "status": "allowed"},
                    "seven_day": {"utilization": 0.19, "resetsAt": 1797174000, "status": "allowed"},
                },
            },
            "written_at": "2026-12-13T13:47:54.227Z",
        }),
        json.dumps({
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "unifiedWindows": {
                    "five_hour": {"utilization": 0.89, "resetsAt": 1797175800, "status": "allowed"},
                    "seven_day": {"utilization": 0.2, "resetsAt": 1797174000, "status": "allowed"},
                },
            },
            "written_at": "2026-12-13T13:48:44.052Z",
        }),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK",
                    "session_id": "s1", "total_cost_usd": 0.05}),
    ]
    r = parse_claude(pr_raw(0, "\n".join(lines).encode()), settings)
    assert r["ok"] and r["rate_limit"] == {
        "five_hour": {"utilization": 0.89, "resetsAt": 1797175800, "status": "allowed"},
        "seven_day": {"utilization": 0.2, "resetsAt": 1797174000, "status": "allowed"},
        "written_at": "2026-12-13T13:48:44.052Z",
    }

    # Percentage-scale (>1) values in synthetic stream fixture are normalized to 0..1.
    rs = parse_claude(pr(0, "claude_stream.ndjson"), settings)
    assert rs["rate_limit"]["five_hour"]["utilization"] == 0.425
    assert rs["rate_limit"]["seven_day"]["utilization"] == 0.13

    # Overshoot ratio (>1.0, <=2.0) such as 1.02 stays 1.02 rather than turning into 0.0102.
    over = json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "rejected",
            "unifiedWindows": {"five_hour": {"utilization": 1.02, "resetsAt": 1797175800, "status": "rejected"}},
        },
    }).encode()
    rq = parse_claude(pr_raw(1, over), settings)
    assert rq["status"] == "quota_exhausted"
    assert rq["rate_limit"]["five_hour"] == {"utilization": 1.02, "resetsAt": 1797175800, "status": "rejected"}

    # Timed-out Claude run still preserves the last rate_limit_event seen before timeout.
    rt = parse_claude(ProcResult(1, None, over, b"", True, 5.0, True), settings)
    assert rt["status"] == "timeout"
    assert rt["rate_limit"]["five_hour"]["utilization"] == 1.02


def test_claude_real_quota_sample_full_and_result_only(settings):
    raw_out = (FIX / "real_claude_quota_stdout.ndjson").read_bytes()
    raw_err = (FIX / "real_claude_quota_stderr.txt").read_bytes()

    # 1. Full real stream -> quota_exhausted via rate_limit_event:rejected + rate_limit captured.
    r = parse_claude(ProcResult(1, 1, raw_out, raw_err, False, 1.0, True), settings)
    assert not r["ok"] and r["status"] == "quota_exhausted"
    assert r["quota_signal"] == "rate_limit_event:rejected"
    assert r["rate_limit"]["five_hour"] == {"utilization": 1.0, "resetsAt": 1797175800, "status": "rejected"}
    assert r["rate_limit"]["seven_day"] == {"utilization": 0.21, "resetsAt": 1797174000, "status": "allowed"}

    # 2. Final result line alone (no rate_limit_event) -> quota_exhausted via api_error:usage_limit_reached.
    last_line = raw_out.splitlines()[-1]
    r_only = parse_claude(ProcResult(1, 1, last_line, raw_err, False, 1.0, True), settings)
    assert r_only["status"] == "quota_exhausted" and r_only["quota_signal"] == "api_error:usage_limit_reached"

    # 3. Result line without api_error field -> still quota_exhausted via "hit your 5-hour limit" (not 429 rate_limited).
    obj = json.loads(last_line.decode("utf-8"))
    obj.pop("api_error", None)
    r_text = parse_claude(pr_raw(1, json.dumps(obj).encode("utf-8")), settings)
    assert r_text["status"] == "quota_exhausted" and r_text["quota_signal"] == "result:hit your 5-hour limit"
