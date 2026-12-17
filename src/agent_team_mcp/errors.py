"""Structured rejection used by every tool instead of raising to the MCP client."""

from __future__ import annotations

from typing import Any, Dict, Optional


class Rejected(Exception):
    """A request refused before (or instead of) running a worker."""

    def __init__(self, reason: str, detail: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": False, "status": "rejected", "reason": self.reason, "detail": self.detail}
