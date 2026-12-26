"""FastAPI router for live chat monitoring timelines and reasoning traces."""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter
from sqlalchemy import func
from sqlmodel import select

import json

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import ChatSessionRecord, MessageRecord, ReasoningTraceRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.focus.sharing import rule_matches


def _serialize_trace_row(rec: ReasoningTraceRecord, display_name: str) -> Dict[str, Any]:
    try:
        detail = json.loads(rec.detail_json or "{}")
        if not isinstance(detail, dict):
            detail = {}
    except ValueError:
        detail = {}
    return {
        "id": rec.id,
        "session_id": rec.session_id,
        "display_name": display_name or rec.display_name or rec.session_id,
        "batch_id": rec.batch_id,
        "plan_id": rec.plan_id,
        "grant_id": rec.grant_id,
        "stage": rec.stage,
        "action": rec.action,
        "summary": rec.summary,
        "detail": detail,
        "latency_ms": rec.latency_ms,
        "created_at": rec.created_at,
    }


def _collect_live_session_states(focus_manager: FocusManager) -> Dict[str, Dict[str, Any]]:
    live_map: Dict[str, Dict[str, Any]] = {}
    for rt in focus_manager.list_runtimes():
        snap = rt.snapshot()
        for s in snap["sessions"]:
            sid = str(s["session_id"])
            live_map[sid] = {
                "focus_group_id": snap["group_id"],
                "focus_group_name": snap["name"],
                "group_paused": bool(snap["paused"]),
                "pending_count": int(s.get("pending_count", 0)),
                "gated_count": int(s.get("gated_count", 0)),
                "debouncing": bool(s.get("debouncing", False)),
                "wait_remaining_s": float(s.get("wait_remaining_s", 0.0)),
                "backoff_remaining_s": float(s.get("backoff_remaining_s", 0.0)),
                "last_debounce_reason": str(s.get("last_debounce_reason") or ""),
                "last_gate_detail": str(s.get("last_gate_detail") or ""),
            }
    return live_map


def create_monitor_router(
    *,
    config_manager: ConfigManager,
    db: DatabaseManager,
    focus_manager: FocusManager,
) -> APIRouter:
    """Create FastAPI router serving /api/monitor/* endpoints (sync def handlers run in threadpool)."""
    router = APIRouter()

    @router.get("/api/monitor/chats")
    def monitor_chats(limit: int = 120) -> Dict[str, Any]:
        bounded = max(1, min(int(limit), 300))
        cfg = config_manager.config
        live_map = _collect_live_session_states(focus_manager)
        with db.session(auto_commit=False) as session:
            chats = list(
                session.exec(
                    select(ChatSessionRecord)
                    .order_by(ChatSessionRecord.last_active_at.desc())  # type: ignore[union-attr]
                    .limit(bounded)
                ).all()
            )
            trace_counts_rows = session.exec(
                select(ReasoningTraceRecord.session_id, func.count())
                .group_by(ReasoningTraceRecord.session_id)
            ).all()
            trace_counts = {str(sid): int(cnt) for sid, cnt in trace_counts_rows}
            items: List[Dict[str, Any]] = []
            for chat in chats:
                last_msg = session.exec(
                    select(MessageRecord)
                    .where(MessageRecord.session_id == chat.session_id)
                    .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
                    .limit(1)
                ).first()
                live = live_map.get(chat.session_id, {})
                ov = cfg.chat_overrides.get(chat.session_id)
                paused = bool(live.get("group_paused", False))
                if ov is not None and ov.paused == "on":
                    paused = True
                elif chat.chat_type == "private" and cfg.reply_timing.private_reply_paused:
                    if ov is None or ov.paused != "off":
                        paused = True
                lightweight = chat.chat_type == "private" and any(
                    r.chat_type == "private" and rule_matches(r, chat.platform, chat.chat_type, chat.target_id)
                    for r in cfg.reply_timing.lightweight_private_chats
                )
                items.append(
                    {
                        "session_id": chat.session_id,
                        "display_name": chat.display_name or chat.session_id,
                        "platform": chat.platform,
                        "chat_type": chat.chat_type,
                        "target_id": chat.target_id,
                        "last_active_at": chat.last_active_at,
                        "last_message_preview": (
                            (
                                "[BOT] "
                                if last_msg.is_self
                                else f"{last_msg.sender_card or last_msg.sender_name or last_msg.sender_id}: "
                            )
                            + (last_msg.plain_text or f"[{last_msg.event_kind}]")[:90]
                            if last_msg is not None
                            else ""
                        ),
                        "last_message_at": last_msg.timestamp if last_msg is not None else chat.last_active_at,
                        "trace_count": trace_counts.get(chat.session_id, 0),
                        "paused": paused,
                        "lightweight_mode": lightweight,
                        "focus_group_id": live.get("focus_group_id", ""),
                        "focus_group_name": live.get("focus_group_name", ""),
                        "pending_count": live.get("pending_count", 0),
                        "gated_count": live.get("gated_count", 0),
                        "debouncing": live.get("debouncing", False),
                        "wait_remaining_s": live.get("wait_remaining_s", 0.0),
                        "backoff_remaining_s": live.get("backoff_remaining_s", 0.0),
                        "last_debounce_reason": live.get("last_debounce_reason", ""),
                        "last_gate_detail": live.get("last_gate_detail", ""),
                    }
                )
        return {
            "ok": True,
            "save_reasoning_trace": bool(cfg.server.save_reasoning_trace),
            "items": items,
        }

    @router.get("/api/monitor/chats/{session_id}/timeline")
    def monitor_chat_timeline(
        session_id: str,
        limit: int = 80,
        trace_limit: int = 60,
    ) -> Dict[str, Any]:
        sid = session_id.strip()
        msg_lim = max(1, min(int(limit), 200))
        tr_lim = max(1, min(int(trace_limit), 200))
        live_map = _collect_live_session_states(focus_manager)
        with db.session(auto_commit=False) as session:
            chat = session.get(ChatSessionRecord, sid)
            display_name = (chat.display_name or sid) if chat is not None else sid
            msg_rows = list(
                reversed(
                    list(
                        session.exec(
                            select(MessageRecord)
                            .where(MessageRecord.session_id == sid)
                            .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
                            .limit(msg_lim)
                        ).all()
                    )
                )
            )
            trace_rows = list(
                reversed(
                    list(
                        session.exec(
                            select(ReasoningTraceRecord)
                            .where(ReasoningTraceRecord.session_id == sid)
                            .order_by(ReasoningTraceRecord.id.desc())  # type: ignore[union-attr]
                            .limit(tr_lim)
                        ).all()
                    )
                )
            )

        messages_out: List[Dict[str, Any]] = []
        for rec in msg_rows:
            try:
                media = json.loads(rec.media_json or "[]")
                if not isinstance(media, list):
                    media = []
            except ValueError:
                media = []
            messages_out.append(
                {
                    "id": rec.id,
                    "msg_id": rec.platform_msg_id,
                    "sender_id": rec.sender_id,
                    "sender_name": rec.sender_card or rec.sender_name or rec.sender_id,
                    "is_self": rec.is_self,
                    "is_at_bot": rec.is_at_bot,
                    "is_notify": rec.is_notify,
                    "is_command": rec.is_command,
                    "clear_context_marker": rec.clear_context_marker,
                    "recalled": rec.recalled,
                    "event_kind": rec.event_kind,
                    "reply_to_msg_id": rec.reply_to_msg_id,
                    "text": rec.plain_text,
                    "media": media,
                    "timestamp": rec.timestamp,
                }
            )
        live = live_map.get(sid, {})
        return {
            "ok": True,
            "chat": {
                "session_id": sid,
                "display_name": display_name,
                "chat_type": chat.chat_type if chat is not None else ("group" if ":group:" in sid else "private"),
                "target_id": chat.target_id if chat is not None else "",
                "last_active_at": chat.last_active_at if chat is not None else 0.0,
                **live,
            },
            "messages": messages_out,
            "traces": [_serialize_trace_row(t, display_name) for t in trace_rows],
        }

    @router.get("/api/monitor/traces")
    def monitor_traces(
        session_id: str = "",
        stage: str = "",
        limit: int = 100,
    ) -> Dict[str, Any]:
        bounded = max(1, min(int(limit), 300))
        sid = session_id.strip()
        stg = stage.strip()
        with db.session(auto_commit=False) as session:
            stmt = select(ReasoningTraceRecord)
            if sid:
                stmt = stmt.where(ReasoningTraceRecord.session_id == sid)
            if stg:
                stmt = stmt.where(ReasoningTraceRecord.stage == stg)
            stmt = stmt.order_by(ReasoningTraceRecord.id.desc()).limit(bounded)  # type: ignore[union-attr]
            rows = list(session.exec(stmt).all())
            name_map = {
                c.session_id: (c.display_name or c.session_id)
                for c in session.exec(select(ChatSessionRecord)).all()
            }
        return {
            "ok": True,
            "save_reasoning_trace": bool(config_manager.config.server.save_reasoning_trace),
            "items": [_serialize_trace_row(r, name_map.get(r.session_id, r.display_name)) for r in rows],
        }

    @router.delete("/api/monitor/traces")
    def clear_monitor_traces(session_id: str = "") -> Dict[str, Any]:
        sid = session_id.strip()
        deleted = 0
        with db.session() as session:
            stmt = select(ReasoningTraceRecord)
            if sid:
                stmt = stmt.where(ReasoningTraceRecord.session_id == sid)
            for row in session.exec(stmt).all():
                session.delete(row)
                deleted += 1
        return {"ok": True, "deleted": deleted}

    return router
