"""Console entry point: `agent-team-mcp` (stdio server) or `agent-team-mcp sync-skills [--check]`."""

from __future__ import annotations

import json
import sys


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "sync-skills":
        from agent_team_mcp.skills import sync_skills

        report = sync_skills(check_only="--check" in args)
        sys.stderr.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        sys.exit(0 if all(v["in_sync"] for v in report.values()) else 1)
    from agent_team_mcp.server import run

    run()


if __name__ == "__main__":
    main()
