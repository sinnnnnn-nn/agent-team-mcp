"""Antigravity (`agy usage --json`) quota parsing, high_water/stale logic, subprocess errors, and caching."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_team_mcp import agy_quota
from agent_team_mcp.agy_quota import clear_agy_quota_cache, get_agy_quota, parse_agy_usage
from agent_team_mcp.server import Team
from conftest import FIX


@pytest.fixture(autouse=True)
def _reset_cache():
    clear_agy_quota_cache()
    yield
    clear_agy_quota_cache()


def _utc_epoch(iso_z: str) -> float:
    return datetime.fromisoformat(iso_z.replace("Z", "+00:00")).timestamp()


def _make_payload(
    *,
    gemini_5h_remaining: float | None = 1.0,
    gemini_5h_reset: str | None = "2026-12-14T04:51:38Z",
) -> dict:
    bucket: dict = {"id": "gemini-5h", "window": "5h"}
    if gemini_5h_remaining is not None:
        bucket["remaining_fraction"] = gemini_5h_remaining
    if gemini_5h_reset is not None:
        bucket["reset_time"] = gemini_5h_reset
    return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": [bucket]}]}}}


def test_parse_real_agy_usage_fixture():
    raw = json.loads((FIX / "real_agy_usage.json").read_text(encoding="utf-8"))
    # Choose a `now` before gemini-5h reset_time (2026-12-14T04:51:38Z).
    now = _utc_epoch("2026-12-14T00:00:00Z")
    res = parse_agy_usage(raw, now=now)

    g5 = res["gemini"]["five_hour"]
    gw = res["gemini"]["weekly"]
    t5 = res["third_party"]["five_hour"]
    tw = res["third_party"]["weekly"]

    assert g5 is not None
    assert g5["remaining"] == 1.0
    assert g5["utilization"] == 0.0
    assert isinstance(g5["resets_at"], str) and g5["resets_at_epoch"] == int(_utc_epoch("2026-12-14T04:51:38Z"))
    assert g5["resets_in_s"] == round(_utc_epoch("2026-12-14T04:51:38Z") - now)

    assert gw is not None
    assert gw["remaining"] == pytest.approx(0.927, abs=1e-3)
    assert gw["utilization"] == pytest.approx(0.073, abs=1e-3)
    assert isinstance(gw["resets_at"], str) and gw["resets_at_epoch"] == int(_utc_epoch("2026-12-20T14:32:42Z"))
    assert gw["resets_in_s"] > 0

    assert tw is not None
    assert tw["remaining"] == 0.5
    assert tw["utilization"] == 0.5
    assert isinstance(tw["resets_at"], str) and tw["resets_at_epoch"] == int(_utc_epoch("2026-12-17T07:26:16Z"))

    assert t5 is not None
    assert t5["remaining"] == 1.0
    assert t5["utilization"] == 0.0
    assert t5["resets_at"] is None
    assert t5["resets_at_epoch"] is None
    assert t5["resets_in_s"] is None

    assert res["stale"] is False
    assert res["high_water"] is False
    assert res["five_hour_resets_in_min"] == round(g5["resets_in_s"] / 60.0, 1)

    # After gemini-5h reset_time has passed, stale becomes True.
    after_reset = parse_agy_usage(raw, now=_utc_epoch("2026-12-14T06:00:00Z"))
    assert after_reset["stale"] is True
    assert after_reset["high_water"] is False
    assert after_reset["gemini"]["five_hour"]["resets_in_s"] == 0


def test_parse_missing_and_corrupt_fields_never_raises():
    now = _utc_epoch("2026-12-14T00:00:00Z")
    for bad in (None, "bad", {}, {"command": None}, {"command": {"data": {"groups": "oops"}}}):
        res = parse_agy_usage(bad, now=now)
        assert res["gemini"] == {"five_hour": None, "weekly": None}
        assert res["third_party"] == {"five_hour": None, "weekly": None}
        assert res["high_water"] is False
        assert res["stale"] is False

    partial = {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-5h", "remaining_fraction": True, "reset_time": "not-a-date"},
                            {"id": "gemini-weekly", "remaining_fraction": 1.5},
                        ],
                    }
                ]
            }
        }
    }
    res = parse_agy_usage(partial, now=now)
    assert res["gemini"]["five_hour"] == {
        "remaining": None,
        "utilization": None,
        "resets_at": None,
        "resets_at_epoch": None,
        "resets_in_s": None,
    }
    assert res["gemini"]["weekly"]["remaining"] is None
    assert res["gemini"]["weekly"]["utilization"] is None
    assert res["high_water"] is False


def test_high_water_true_and_false_cases():
    reset_iso = "2026-12-14T05:00:00Z"
    reset_ts = _utc_epoch(reset_iso)

    # utilization = 0.90 >= 0.85, 60 min left -> high_water True
    hw = parse_agy_usage(_make_payload(gemini_5h_remaining=0.10, gemini_5h_reset=reset_iso), now=reset_ts - 3600)
    assert hw["high_water"] is True and hw["stale"] is False

    # Exact threshold: utilization = 0.85, 30 min left -> high_water True
    edge = parse_agy_usage(_make_payload(gemini_5h_remaining=0.15, gemini_5h_reset=reset_iso), now=reset_ts - 1800)
    assert edge["high_water"] is True and edge["stale"] is False

    # Below utilization threshold: 0.80 < 0.85 -> False
    low_util = parse_agy_usage(_make_payload(gemini_5h_remaining=0.20, gemini_5h_reset=reset_iso), now=reset_ts - 3600)
    assert low_util["high_water"] is False and low_util["stale"] is False

    # High utilization (0.95) but < 30 min left (20 min) -> False
    near_reset = parse_agy_usage(_make_payload(gemini_5h_remaining=0.05, gemini_5h_reset=reset_iso), now=reset_ts - 1200)
    assert near_reset["high_water"] is False and near_reset["stale"] is False

    # High utilization (0.95) but already past reset_time -> stale True, high_water False
    past_reset = parse_agy_usage(_make_payload(gemini_5h_remaining=0.05, gemini_5h_reset=reset_iso), now=reset_ts + 60)
    assert past_reset["stale"] is True and past_reset["high_water"] is False

    # Missing reset_time -> cannot know remaining window, high_water False
    no_reset = parse_agy_usage(_make_payload(gemini_5h_remaining=0.05, gemini_5h_reset=None), now=reset_ts - 3600)
    assert no_reset["high_water"] is False and no_reset["stale"] is False


def test_get_agy_quota_subprocess_and_cache(settings, monkeypatch):
    raw_text = (FIX / "real_agy_usage.json").read_text(encoding="utf-8")
    calls: list[tuple[list[str], dict]] = []
    clock = [1000.0]

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), dict(kwargs)))
        return SimpleNamespace(returncode=0, stdout=raw_text, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(agy_quota.time, "monotonic", lambda: clock[0])

    now = _utc_epoch("2026-12-14T00:00:00Z")
    first = get_agy_quota(settings, now=now)
    assert len(calls) == 1
    assert calls[0][0] == [*settings.agy_cmd, "usage", "--json"]
    assert calls[0][1]["timeout"] == 15
    if sys.platform == "win32":
        assert calls[0][1].get("creationflags") == subprocess.CREATE_NO_WINDOW
    assert first["gemini"]["five_hour"]["remaining"] == 1.0
    assert first["gemini"]["weekly"]["remaining"] == pytest.approx(0.927, abs=1e-3)

    # Within 60s TTL -> served from cache without calling subprocess again.
    clock[0] = 1030.0
    second = get_agy_quota(settings, now=now + 30)
    assert len(calls) == 1
    assert second["sampled_age_s"] == 30
    assert second["gemini"]["five_hour"]["remaining"] == 1.0

    # After 60s TTL -> refreshes via subprocess.
    clock[0] = 1061.0
    third = get_agy_quota(settings, now=now + 61)
    assert len(calls) == 2
    assert third["sampled_age_s"] == 0


def test_get_agy_quota_failures_and_timeout(settings, monkeypatch):
    # 1. Non-zero exit code
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=2, stdout="", stderr="boom"))
    res_rc = get_agy_quota(settings)
    assert "error" in res_rc and "code 2" in res_rc["error"] and "boom" in res_rc["error"]

    # 2. Timeout
    clear_agy_quota_cache()
    def raise_timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)
    monkeypatch.setattr(subprocess, "run", raise_timeout)
    res_to = get_agy_quota(settings)
    assert "error" in res_to and "timed out" in res_to["error"]

    # 3. OSError (e.g. executable missing)
    clear_agy_quota_cache()
    def raise_os(cmd, **kw):
        raise FileNotFoundError("agy not found")
    monkeypatch.setattr(subprocess, "run", raise_os)
    res_os = get_agy_quota(settings)
    assert "error" in res_os and "agy not found" in res_os["error"]

    # 4. Invalid JSON
    clear_agy_quota_cache()
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="not json", stderr=""))
    res_json = get_agy_quota(settings)
    assert "error" in res_json and "JSON" in res_json["error"]

    # 5. Missing command.data.groups
    clear_agy_quota_cache()
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=0, stdout='{"status":"ERROR"}', stderr=""))
    res_missing = get_agy_quota(settings)
    assert "error" in res_missing and "groups" in res_missing["error"]


def test_team_status_includes_agy_quota_and_survives_error(settings, monkeypatch):
    raw_text = (FIX / "real_agy_usage.json").read_text(encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=raw_text, stderr=""))
    team = Team(settings)
    st = team.status(["team_status"])
    aq = st["usage"]["agy_quota"]
    assert aq["gemini"]["five_hour"]["remaining"] == 1.0
    assert aq["third_party"]["weekly"]["remaining"] == 0.5

    # Error from agy must never break team_status.
    clear_agy_quota_cache()
    def raise_timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)
    monkeypatch.setattr(subprocess, "run", raise_timeout)
    st_err = team.status(["team_status"])
    assert "error" in st_err["usage"]["agy_quota"]
