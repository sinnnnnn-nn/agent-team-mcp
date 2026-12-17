"""Fake headless worker driven by a `#FAKE <action> <args...>` line.

The directive is the first stdin line starting with `#FAKE`; if stdin has none,
any argv element containing `#FAKE` is used (agy receives its prompt via argv).
Lines after the directive are the payload. All I/O is UTF-8 bytes (no print).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time


def out(data: bytes) -> None:
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def find_directive() -> tuple[list[str], bytes]:
    raw = b""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.buffer.read()
    except (OSError, ValueError):
        raw = b""
    text = raw.decode("utf-8", errors="replace")
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.startswith("#FAKE"):
            payload = "\n".join(lines[i + 1:])
            return line.split()[1:], payload.encode("utf-8")
    for arg in sys.argv[1:]:
        idx = arg.find("#FAKE")
        if idx >= 0:
            sub = arg[idx:].split("\n")
            return sub[0].split()[1:], "\n".join(sub[1:]).encode("utf-8")
    return [], b""


def sleeper_argv(seconds: int) -> list[str]:
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


def main() -> int:
    words, payload = find_directive()
    if not words:
        return 3
    action, args = words[0], words[1:]
    if action == "echo":
        out(payload)
    elif action == "pwd":
        out(os.getcwd().encode("utf-8"))
    elif action == "sleep":
        time.sleep(float(args[0]))
    elif action == "spawn-child-then-sleep":
        child = subprocess.Popen(sleeper_argv(600))
        with open(args[1], "w", encoding="utf-8") as fh:
            fh.write(str(child.pid))
        time.sleep(float(args[0]))
    elif action == "spawn-orphan":
        child = subprocess.Popen(
            sleeper_argv(600),
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
        )
        with open(args[0], "w", encoding="utf-8") as fh:
            fh.write(str(child.pid))
    elif action == "touch":
        for rel in args:
            path = os.path.join(os.getcwd(), rel)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("touched\n")
    elif action == "commit":
        subprocess.run(["git", "commit", "-qam", "fake"], check=False)
    elif action == "emit":
        if args[0] != "-":
            with open(args[0], "rb") as fh:
                out(fh.read())
        if len(args) > 2 and args[2] and args[2] != "-":
            with open(args[2], "rb") as fh:
                sys.stderr.buffer.write(fh.read())
                sys.stderr.buffer.flush()
        return int(args[1]) if len(args) > 1 else 0
    elif action == "emit-sleep":
        # stream a fixture line by line, then stay alive (a job the monitor can watch live)
        with open(args[0], "rb") as fh:
            for line in fh.read().splitlines(keepends=True):
                out(line)
        time.sleep(float(args[1]))
    elif action == "bigout":
        chunk = b"x" * (1024 * 1024)
        for _ in range(int(args[0])):
            out(chunk)
    elif action == "env":
        out(os.environ.get(args[0], "").encode("utf-8"))
    else:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
