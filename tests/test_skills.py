"""Skill rendering and sync."""

from __future__ import annotations

from agent_team_mcp.skills import MARKER, check_skills, render, sync_skills


def test_render_roles_share_core():
    a, c = render("antigravity"), render("claude")
    for text in (a, c):
        assert text.startswith("---\nname: agent-team-manager\n") and MARKER in text
        assert "## 团队协作硬规则 v2" in text and "### 七、反例" in text and "worker_busy" in text
        assert "team_status.usage" in text and "quota_exhausted" in text and "rate_limited" in text and "team_monitor" in text
        assert "claude_quota" in text and "0.85" in text
    assert "`claude_code`" in a and "antigravity_agent" not in a.split("## 团队协作硬规则 v2")[0]
    assert "`antigravity_agent`" in c and "逐字匹配" in c


def test_sync_backs_up_handwritten_and_is_idempotent(tmp_path):
    targets = {"antigravity": tmp_path / "g" / "SKILL.md", "claude": tmp_path / "c" / "SKILL.md"}
    targets["antigravity"].parent.mkdir()
    targets["antigravity"].write_text("old hand-written skill", encoding="utf-8")
    assert not any(v["in_sync"] for v in check_skills(targets).values())
    report = sync_skills(targets)
    assert all(v["in_sync"] for v in report.values())
    assert list((tmp_path / "g").glob("SKILL.md.bak-*"))
    assert sync_skills(targets, check_only=True) == check_skills(targets)
