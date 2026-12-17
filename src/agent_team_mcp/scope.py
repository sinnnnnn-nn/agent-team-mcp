"""Write-scope checks: path normalisation, overlap, git snapshots, review diffs.

All comparison keys are absolute, normpath'd and normcase'd (Windows: case- and
slash-insensitive). Snapshots never read file contents (stat only).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from agent_team_mcp.errors import Rejected

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GIT_TIMEOUT_S = 60
UNTRACKED_INLINE_LIMIT = 50 * 1024


def norm_abs(base: Path, p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.join(str(base), p)))


def overlaps(a: str, b: str) -> bool:
    if a == b:
        return True
    sep = os.sep
    return b.startswith(a.rstrip(sep) + sep) or a.startswith(b.rstrip(sep) + sep)


def _within(path: str, claim: str) -> bool:
    return path == claim or path.startswith(claim.rstrip(os.sep) + os.sep)


def validate_allowed_paths(cwd: Path, paths: Iterable[str]) -> List[str]:
    root = norm_abs(cwd, ".")
    out: List[str] = []
    for p in paths:
        raw = (p or "").strip()
        if not raw or any(ch in raw for ch in "*?[]"):
            raise Rejected("bad_path", {"path": p, "why": "empty or wildcard"})
        if os.path.isabs(raw) or raw.startswith(("/", "\\")) or (len(raw) > 1 and raw[1] == ":"):
            raise Rejected("bad_path", {"path": p, "why": "must be relative to cd"})
        full = norm_abs(cwd, raw)
        if not _within(full, root):
            raise Rejected("bad_path", {"path": p, "why": "escapes cd"})
        out.append(full)
    return out


async def _git(cwd: Path, *args: str, check: bool = True) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "git", "--no-optional-locks", "-c", "core.quotepath=off", *args,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), GIT_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        raise Rejected("git_timeout", {"args": list(args)})
    if check and proc.returncode != 0:
        raise Rejected("git_failed", {"args": list(args), "stderr": err.decode("utf-8", "replace")[:500]})
    return out


async def git_root(cwd: Path) -> Optional[Path]:
    try:
        out = await _git(cwd, "rev-parse", "--show-toplevel")
    except Rejected:
        return None
    text = out.decode("utf-8", "replace").strip()
    return Path(text) if text else None


@dataclass
class Snapshot:
    repo_root: Path
    head: str
    entries: Dict[str, Tuple[str, int, int]] = field(default_factory=dict)
    display: Dict[str, str] = field(default_factory=dict)


def _stat(path: str) -> Tuple[int, int]:
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns
    except OSError:
        return -1, 0


async def take_snapshot(cwd: Path) -> Snapshot:
    root = await git_root(cwd)
    if root is None:
        raise Rejected("not_a_git_repo", {"cwd": str(cwd)})
    head = (await _git(root, "rev-parse", "--verify", "-q", "HEAD", check=False)).decode().strip()
    raw = await _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    snap = Snapshot(repo_root=root, head=head)
    parts = raw.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if len(item) < 4:
            continue
        xy, rel = item[:2], item[3:]
        rels = [rel]
        if "R" in xy or "C" in xy:
            if i < len(parts) and parts[i]:
                rels.append(parts[i])  # original path of the rename/copy
            i += 1
        for r in rels:
            key = norm_abs(root, r)
            snap.entries[key] = (xy, *_stat(key))
            snap.display[key] = r
    return snap


def changed_paths(before: Snapshot, after: Snapshot) -> Set[str]:
    changed: Set[str] = set()
    for key in set(before.entries) | set(after.entries):
        if before.entries.get(key) != after.entries.get(key):
            changed.add(key)
    after.display.update({k: v for k, v in before.display.items() if k not in after.display})
    return changed


async def add_committed_changes(before: Snapshot, after: Snapshot, changed: Set[str]) -> None:
    """When HEAD moved, files committed during the task vanish from status; add them back."""
    if not before.head or before.head == after.head:
        return
    out = await _git(after.repo_root, "diff", "--name-only", "-z", before.head, after.head, check=False)
    for rel in out.decode("utf-8", "replace").split("\0"):
        if rel:
            key = norm_abs(after.repo_root, rel)
            changed.add(key)
            after.display.setdefault(key, rel)


async def compute_changes(before: Snapshot, after: Snapshot) -> Set[str]:
    """Worktree changes plus anything committed while the task ran."""
    changed = changed_paths(before, after)
    await add_committed_changes(before, after, changed)
    return changed


def out_of_scope(changed: Iterable[str], claims: Iterable[str]) -> List[str]:
    claims = list(claims)
    return sorted(p for p in changed if not any(_within(p, c) for c in claims))


async def build_review_diff(cwd: Path, diff_base: str, limit: int) -> str:
    root = await git_root(cwd)
    if root is None:
        raise Rejected("not_a_git_repo", {"cwd": str(cwd)})
    tracked = (await _git(root, "diff", "--no-color", diff_base)).decode("utf-8", "replace")
    pieces = [tracked]
    size = len(tracked.encode("utf-8"))
    untracked = (await _git(root, "ls-files", "--others", "--exclude-standard", "-z")).decode("utf-8", "replace")
    for rel in filter(None, untracked.split("\0")):
        path = root / rel
        try:
            data = path.read_bytes() if path.stat().st_size <= UNTRACKED_INLINE_LIMIT else None
        except OSError:
            data = None
        if data is None or b"\0" in data:
            block = f"\n=== 新文件（未跟踪，未附内容：二进制或超过 50KB）: {rel}\n"
        else:
            block = f"\n=== 新文件（未跟踪）: {rel}\n{data.decode('utf-8', 'replace')}\n"
        pieces.append(block)
        size += len(block.encode("utf-8"))
        if size > limit:
            break
    if size > limit:
        raise Rejected("diff_too_large", {"bytes": size, "limit": limit})
    return "".join(pieces)
