"""Host-side chat access and summary queries shared by plugins and the memory service."""
from __future__ import annotations

from maibot_mcp.plugin_runtime.ports import MemoryPort
from dataclasses import dataclass
import math

from maibot_mcp.core.config import MemoryFilterConfig, MemorySubtypeFilterConfig
from maibot_mcp.onebot.models import parse_session_id

from .injection import (
    _extract_hit_domain,
    _is_phatic_only_query,
    is_lightweight_private_chat_for_config as is_lightweight_private_chat_for_config,
)

def is_phatic_only_query(text: str) -> bool:
    return _is_phatic_only_query(text)


def normalize_filter_chats(raw_chats: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in raw_chats:
        token = raw.strip()
        if not token:
            continue
        candidates = [token]
        parts = token.split(":")
        if len(parts) == 3 and parts[1] in ("group", "private") and parts[2]:
            candidates = [f"stream:{token}", f"{parts[1]}:{parts[2]}"]
        for c in candidates:
            if c not in seen:
                seen.add(c)
                normalized.append(c)
    return normalized


def chat_filter_allows(flt: MemoryFilterConfig | MemorySubtypeFilterConfig, session_id: str) -> bool:
    if not flt.enabled:
        return True
    if not flt.chats:
        return flt.mode == "blacklist"
    group_id = ""
    user_id = ""
    try:
        _, chat_type, target_id = parse_session_id(session_id)
        if chat_type == "group":
            group_id = target_id
        else:
            user_id = target_id
    except ValueError:
        pass
    candidates = {t for t in (session_id, group_id, user_id) if t}
    matched = False
    for pattern in normalize_filter_chats(flt.chats):
        if ":" in pattern:
            prefix, value = pattern.split(":", 1)
            prefix = prefix.strip().lower()
            value = value.strip()
            if prefix == "group" and value and value == group_id:
                matched = True
            elif prefix in ("user", "private") and value and value == user_id:
                matched = True
            elif prefix == "stream" and value and value == session_id:
                matched = True
        elif pattern in candidates:
            matched = True
        if matched:
            break
    return (not matched) if flt.mode == "blacklist" else matched


@dataclass(frozen=True)
class SessionSummary:
    text: str
    timestamp: float | None


async def search_session_summaries(
    memory: MemoryPort, sid: str, *, clear_ts: float, end: float, limit: int,
) -> list[SessionSummary]:
    """Return only real-chat summaries scoped to this session and fully after its clear marker."""
    result = await memory.search_memory(
        "", session_id=sid, mode="time", limit=limit,
        time_start=str(int(clear_ts)), time_end=str(int(end)),
    )
    summaries: list[SessionSummary] = []
    for hit in result.get("hits") or []:
        meta = hit.get("metadata") or {}
        source = meta.get("source") or hit.get("source")
        typed_summary = meta.get("source_type") == "chat_summary" and meta.get("chat_id") == sid
        if source != f"chat_summary:{sid}" and not (source == "temporal_scan" and typed_summary):
            continue
        if meta.get("chat_id", sid) != sid or _extract_hit_domain(meta) != "real_chat":
            continue
        times = meta.get("time_meta") or {}
        timestamp = (meta.get("event_time_end") or times.get("event_time_end")
                     or times.get("effective_end") or hit.get("timestamp"))
        ts = float(timestamp) if timestamp is not None else None
        # The kernel may project just the fact text and chat scope after its time scan.
        # Never guess its date or use an unverified interval across a clear marker.
        if ts is None:
            if clear_ts or hit.get("source") != "temporal_scan":
                continue
        elif not math.isfinite(ts) or not clear_ts < ts < end:
            continue
        start = meta.get("event_time_start") or times.get("event_time_start") or times.get("effective_start")
        if clear_ts and not clear_ts < float(start or 0) < end:
            continue
        summaries.append(SessionSummary(str(hit.get("text") or ""), ts))
    return summaries
