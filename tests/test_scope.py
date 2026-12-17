"""Write-scope validation, git snapshots, out-of-scope detection, review diff."""

from __future__ import annotations

import os
import time

import pytest

from agent_team_mcp.errors import Rejected
from agent_team_mcp.scope import (
    build_review_diff,
    changed_paths,
    compute_changes,
    git_root,
    norm_abs,
    out_of_scope,
    overlaps,
    take_snapshot,
    validate_allowed_paths,
)
from conftest import git


def _edit(repo, *rels):
    for rel in rels:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write("edit\n")


def test_overlaps(git_repo):
    n = lambda p: norm_abs(git_repo, p)  # noqa: E731
    assert overlaps(n("src/a"), n("src/a/x.py")) and overlaps(n("SRC\\A"), n("src/a"))
    assert not overlaps(n("src/a"), n("src/ab"))


def test_bad_paths(tmp_path):
    for p in ["..\\x", "C:\\Windows\\x", "src/*.py", "", "/abs"]:
        with pytest.raises(Rejected):
            validate_allowed_paths(tmp_path, [p])
    assert validate_allowed_paths(tmp_path, ["src/a.py"]) == [norm_abs(tmp_path, "src/a.py")]


async def test_changed_and_out_of_scope(git_repo):
    n = lambda p: norm_abs(git_repo, p)  # noqa: E731
    b = await take_snapshot(git_repo)
    _edit(git_repo, "src/a.py", "src/b.py", "new.txt")
    after = await take_snapshot(git_repo)
    ch = changed_paths(b, after)
    assert ch == {n("src/a.py"), n("src/b.py"), n("new.txt")}
    assert set(out_of_scope(ch, [n("src/a.py")])) == {n("src/b.py"), n("new.txt")}
    assert set(out_of_scope(ch, [n("src")])) == {n("new.txt")}


async def test_chinese_path(git_repo):
    b = await take_snapshot(git_repo)
    _edit(git_repo, "素材/测试.txt")
    a = await take_snapshot(git_repo)
    ch = changed_paths(b, a)
    key = norm_abs(git_repo, "素材/测试.txt")
    assert ch == {key} and a.display[key] == "素材/测试.txt"


async def test_dirty_file_edited_again(git_repo):
    _edit(git_repo, "src/a.py")
    b = await take_snapshot(git_repo)
    time.sleep(0.05)
    _edit(git_repo, "src/a.py")
    assert changed_paths(b, await take_snapshot(git_repo)) == {norm_abs(git_repo, "src/a.py")}


async def test_head_moved(git_repo):
    b = await take_snapshot(git_repo)
    _edit(git_repo, "src/a.py")
    git(git_repo, "commit", "-qam", "x")
    a = await take_snapshot(git_repo)
    assert b.head != a.head
    assert changed_paths(b, a) == set()
    assert await compute_changes(b, a) == {norm_abs(git_repo, "src/a.py")}


async def test_cwd_is_subdir(git_repo):
    b = await take_snapshot(git_repo / "src")
    _edit(git_repo, "docs/readme.md")
    ch = changed_paths(b, await take_snapshot(git_repo / "src"))
    assert ch == {norm_abs(git_repo, "docs/readme.md")}


async def test_large_untracked_fast(git_repo):
    big = git_repo / "素材" / "video.bin"
    with open(big, "wb") as fh:
        fh.seek(200 * 1024 * 1024 - 1)
        fh.write(b"\0")
    t = time.monotonic()
    await take_snapshot(git_repo)
    assert time.monotonic() - t < 2


async def test_review_diff(git_repo):
    _edit(git_repo, "src/a.py", "新文件.py")
    d = await build_review_diff(git_repo, "HEAD", 200_000)
    assert "src/a.py" in d and "新文件.py" in d and "\\346" not in d


async def test_review_diff_too_large(git_repo):
    (git_repo / "big.txt").write_text("y" * 300_000, encoding="utf-8")
    (git_repo / "big2.txt").write_text("y\n" * 150_000, encoding="utf-8")
    git(git_repo, "add", "big2.txt")
    with pytest.raises(Rejected) as ei:
        await build_review_diff(git_repo, "HEAD", 200_000)
    assert ei.value.reason == "diff_too_large"


async def test_not_git(tmp_path):
    assert await git_root(tmp_path) is None
