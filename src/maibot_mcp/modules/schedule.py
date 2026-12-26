"""Backward-compatible re-export shim for ScheduleService (canonical implementation lives in maibot_mcp.core.schedule)."""

from __future__ import annotations

from maibot_mcp.core.schedule import ScheduleService, _parse_due_at, _serialize_schedule

__all__ = [
    "ScheduleService",
    "_parse_due_at",
    "_serialize_schedule",
]
