"""Session registry refusals and persistence."""

from __future__ import annotations

import pytest

from agent_team_mcp.errors import Rejected
from agent_team_mcp.sessions import SessionRegistry


@pytest.fixture
def reg(tmp_path):
    r = SessionRegistry(tmp_path / "sessions.json", rework_limit=2)
    r.record(session_id="s1", tool="claude_code", mode="code", cwd=r"C:\Proj", task_label="t", resumed_from=None)
    r.record(session_id="r1", tool="claude_code", mode="review", cwd=r"C:\Proj", task_label="t", resumed_from=None)
    return r


def reason(fn):
    with pytest.raises(Rejected) as ei:
        fn()
    return ei.value.reason


def test_unknown(reg):
    assert reason(lambda: reg.check_resume("nope", tool="claude_code", mode="code", cwd=r"C:\Proj")) == "unknown_session"


def test_tool_mismatch(reg):
    assert reason(lambda: reg.check_resume("s1", tool="deepseek_worker", mode="code", cwd=r"C:\Proj")) == "tool_mismatch"


def test_cwd_mismatch(reg):
    assert reason(lambda: reg.check_resume("s1", tool="claude_code", mode="code", cwd=r"C:\Other")) == "cwd_mismatch"


def test_review_needs_fresh(reg):
    assert reason(lambda: reg.check_resume("s1", tool="claude_code", mode="review", cwd=r"C:\Proj")) == "review_needs_fresh_session"


def test_busy(reg):
    reg.mark_busy("s1", "job-1")
    assert reason(lambda: reg.check_resume("s1", tool="claude_code", mode="code", cwd=r"C:\Proj",
                                           is_running=lambda j: j == "job-1")) == "session_busy"
    reg.check_resume("s1", tool="claude_code", mode="code", cwd=r"C:\Proj", is_running=lambda j: False)


def test_rework_limit(reg):
    reg.record(session_id="s1", tool="claude_code", mode="code", cwd=r"C:\Proj", task_label="", resumed_from="s1")
    reg.record(session_id="s1", tool="claude_code", mode="code", cwd=r"C:\Proj", task_label="", resumed_from="s1")
    assert reason(lambda: reg.check_resume("s1", tool="claude_code", mode="code", cwd=r"C:\Proj")) == "rework_limit"


def test_review_followup_allowed(reg):
    assert reg.check_resume("r1", tool="claude_code", mode="review", cwd=r"C:\Proj").session_id == "r1"


def test_cwd_case_and_slash_equal(reg):
    reg.check_resume("s1", tool="claude_code", mode="code", cwd="c:/proj")


def test_persisted_across_instances(reg, tmp_path):
    other = SessionRegistry(tmp_path / "sessions.json", rework_limit=2)
    assert other.get("s1").tool == "claude_code"


def test_new_id_inherits_count(reg):
    reg.record(session_id="s2", tool="claude_code", mode="code", cwd=r"C:\Proj", task_label="", resumed_from="s1")
    assert reg.get("s2").resume_count == 1 and reg.get("s1").resume_count == 1
