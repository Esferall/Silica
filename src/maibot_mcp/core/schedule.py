"""Persistent one-shot schedule service aligned to MaiBot builtin_tool/schedule.py & schedules/service.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import uuid4

from sqlmodel import select

import asyncio
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import ChatSessionRecord, ScheduleRecord
from maibot_mcp.focus.group_manager import FocusManager

logger = get_logger("core.schedule")


def _parse_due_at(
    *,
    delay_seconds: Optional[float] = None,
    due_at: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> float:
    now = time.time() if now_ts is None else now_ts
    if delay_seconds is not None and due_at is not None:
        raise ValueError("delay_seconds 和 due_at 不能同时填写")
    if delay_seconds is not None:
        val = float(delay_seconds)
        if val <= 0.0:
            raise ValueError("delay_seconds 必须大于 0")
        return now + val
    if due_at is not None:
        raw = str(due_at).strip()
        if not raw:
            raise ValueError("due_at 不能为空")
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"due_at 不是有效的 ISO 8601 时间: {raw!r}") from exc
        ts = dt.timestamp()
        if ts <= now:
            raise ValueError("due_at 必须是未来时间")
        return ts
    raise ValueError("必须填写 delay_seconds 或 due_at 之一")


def _serialize_schedule(rec: ScheduleRecord) -> Dict[str, Any]:
    return {
        "todo_id": rec.todo_id,
        "id": rec.todo_id,
        "session_id": rec.session_id,
        "session_name": rec.session_name,
        "creator_user_id": rec.creator_user_id,
        "creator_name": rec.creator_name,
        "text": rec.text,
        "due_at": rec.due_at,
        "due_at_local": datetime.fromtimestamp(rec.due_at).astimezone().isoformat() if rec.due_at else None,
        "status": rec.status,
        "revision": rec.revision,
        "error_message": rec.error_message,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
    }


class ScheduleService:
    """SQLite-backed one-shot chat reminder scheduler delivering wakeups into FocusManager."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        db: DatabaseManager,
        focus_manager: FocusManager,
    ) -> None:
        self._config_manager = config_manager
        self._db = db
        self._focus_manager = focus_manager
        self._lock = asyncio.Lock()
        self._worker: Optional[asyncio.Task[None]] = None
        self._stopping = False

    @property
    def enabled(self) -> bool:
        return bool(self._config_manager.config.modules.schedule_enabled)

    def list_schedules_sync(self, *, session_id: str = "", status: str = "") -> List[Dict[str, Any]]:
        with self._db.session(auto_commit=False) as session:
            stmt = select(ScheduleRecord)
            if session_id:
                stmt = stmt.where(ScheduleRecord.session_id == session_id)
            if status:
                stmt = stmt.where(ScheduleRecord.status == status)
            stmt = stmt.order_by(ScheduleRecord.due_at.asc())  # type: ignore[union-attr]
            return [_serialize_schedule(r) for r in session.exec(stmt).all()]

    def cancel_schedule_sync(self, todo_id: str) -> Dict[str, Any]:
        clean_id = str(todo_id or "").strip()
        if not clean_id:
            return {"ok": False, "error": "todo_id 不能为空"}
        now = time.time()
        with self._db.session() as session:
            rec = session.get(ScheduleRecord, clean_id)
            if rec is None:
                return {"ok": False, "error": f"定时任务 {clean_id!r} 不存在"}
            rec.status = "cancelled"
            rec.revision += 1
            rec.updated_at = now
            session.add(rec)
            session.flush()
            return {"ok": True, "cancelled": rec.todo_id, "item": _serialize_schedule(rec)}

    async def start(self) -> None:
        self._stopping = False
        await asyncio.to_thread(self._recover_dispatching_sync)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name="core.schedule")

    async def stop(self) -> None:
        self._stopping = True
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None

    def _recover_dispatching_sync(self) -> None:
        with self._db.session() as session:
            stmt = select(ScheduleRecord).where(ScheduleRecord.status == "dispatching")
            for rec in session.exec(stmt).all():
                rec.status = "pending"
                rec.updated_at = time.time()
                session.add(rec)

    async def _run(self) -> None:
        try:
            while not self._stopping:
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("日程调度检查失败")
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            raise

    async def tick(self) -> int:
        """Claim and dispatch all due pending schedules; returns number of dispatched items."""
        if not self._config_manager.config.modules.schedule_enabled:
            return 0
        async with self._lock:
            due_items = await asyncio.to_thread(self._claim_due_sync)
        dispatched = 0
        for item in due_items:
            try:
                ok = await self._focus_manager.enqueue_schedule_wakeup(
                    session_id=item["session_id"],
                    session_name=item["session_name"],
                    todo_id=item["todo_id"],
                    text=item["text"],
                    due_at=item["due_at"],
                    creator_user_id=str(item.get("creator_user_id") or ""),
                    creator_name=str(item.get("creator_name") or ""),
                )
                if not ok:
                    raise RuntimeError("没有匹配的活跃 Focus 会话组接收此日程唤醒")
                await asyncio.to_thread(self._finish_sync, item["todo_id"], item["revision"], "")
                dispatched += 1
                logger.info("日程到期已投递: id=%s session=%s text=%s", item["todo_id"], item["session_id"], item["text"])
            except asyncio.CancelledError:
                await asyncio.to_thread(self._revert_pending_sync, item["todo_id"], item["revision"])
                raise
            except Exception as exc:
                logger.warning("日程投递失败 (id=%s): %s", item["todo_id"], exc)
                await asyncio.to_thread(self._finish_sync, item["todo_id"], item["revision"], str(exc))
        return dispatched

    def _claim_due_sync(self) -> List[Dict[str, Any]]:
        now = time.time()
        claimed: List[Dict[str, Any]] = []
        with self._db.session() as session:
            stmt = (
                select(ScheduleRecord)
                .where(
                    ScheduleRecord.status == "pending",
                    ScheduleRecord.due_at <= now,
                )
                .order_by(ScheduleRecord.due_at.asc())  # type: ignore[union-attr]
            )
            for rec in session.exec(stmt).all():
                rec.status = "dispatching"
                rec.revision += 1
                rec.updated_at = now
                session.add(rec)
                session.flush()
                claimed.append(_serialize_schedule(rec))
        return claimed

    def _finish_sync(self, todo_id: str, revision: int, error: str) -> None:
        now = time.time()
        with self._db.session() as session:
            rec = session.get(ScheduleRecord, todo_id)
            if rec is None or rec.revision != revision:
                return
            rec.status = "failed" if error else "done"
            rec.error_message = error[:400]
            rec.updated_at = now
            session.add(rec)

    def _revert_pending_sync(self, todo_id: str, revision: int) -> None:
        with self._db.session() as session:
            rec = session.get(ScheduleRecord, todo_id)
            if rec is None or rec.revision != revision:
                return
            rec.status = "pending"
            rec.updated_at = time.time()
            session.add(rec)

    async def execute_command(
        self,
        *,
        action: str,
        session_id: str,
        text: Optional[str] = None,
        delay_seconds: Optional[float] = None,
        due_at: Optional[str] = None,
        todo_id: Optional[str] = None,
        include_completed: bool = False,
        creator_user_id: str = "",
        creator_name: str = "",
    ) -> Dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(
                self._execute_sync,
                action=action,
                session_id=session_id,
                text=text,
                delay_seconds=delay_seconds,
                due_at=due_at,
                todo_id=todo_id,
                include_completed=include_completed,
                creator_user_id=creator_user_id,
                creator_name=creator_name,
            )

    def _execute_sync(
        self,
        *,
        action: str,
        session_id: str,
        text: Optional[str],
        delay_seconds: Optional[float],
        due_at: Optional[str],
        todo_id: Optional[str],
        include_completed: bool,
        creator_user_id: str = "",
        creator_name: str = "",
    ) -> Dict[str, Any]:
        if action not in ("add", "list", "update", "cancel", "complete"):
            raise ValueError(f"未知日程操作: {action!r}")

        now = time.time()
        with self._db.session() as session:
            if action == "list":
                stmt = select(ScheduleRecord)
                if session_id:
                    stmt = stmt.where(ScheduleRecord.session_id == session_id)
                if not include_completed:
                    stmt = stmt.where(ScheduleRecord.status.in_(["pending", "dispatching"]))  # type: ignore[union-attr]
                stmt = stmt.order_by(ScheduleRecord.due_at.asc())  # type: ignore[union-attr]
                return {"items": [_serialize_schedule(r) for r in session.exec(stmt).all()]}

            if action == "add":
                cleaned_text = str(text or "").strip()
                if not cleaned_text or len(cleaned_text) > 200:
                    raise ValueError("新增日程必须填写 1~200 字的任务内容 text")
                due_ts = _parse_due_at(delay_seconds=delay_seconds, due_at=due_at, now_ts=now)
                chat_rec = session.get(ChatSessionRecord, session_id)
                sess_name = chat_rec.display_name if (chat_rec is not None and chat_rec.display_name) else session_id
                rec = ScheduleRecord(
                    todo_id=f"todo_{uuid4().hex[:10]}",
                    session_id=session_id,
                    session_name=sess_name,
                    creator_user_id=str(creator_user_id or "").strip()[:64],
                    creator_name=str(creator_name or "").strip()[:80],
                    text=cleaned_text,
                    due_at=due_ts,
                    status="pending",
                    revision=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(rec)
                session.flush()
                return {"item": _serialize_schedule(rec)}

            clean_id = str(todo_id or "").strip()
            if not clean_id:
                raise ValueError("请先查询并填写真实 todo_id")
            rec = session.get(ScheduleRecord, clean_id)
            if rec is None or (session_id and rec.session_id != session_id):
                raise ValueError("当前聊天中不存在此日程，请先查询真实 todo_id")

            if action == "update":
                if text is not None:
                    cleaned_text = str(text).strip()
                    if not cleaned_text or len(cleaned_text) > 200:
                        raise ValueError("日程内容 text 长度须在 1~200 字之间")
                    rec.text = cleaned_text
                if delay_seconds is not None or due_at is not None:
                    rec.due_at = _parse_due_at(delay_seconds=delay_seconds, due_at=due_at, now_ts=now)
                    rec.status = "pending"
                rec.revision += 1
                rec.updated_at = now
                session.add(rec)
                session.flush()
                return {"item": _serialize_schedule(rec)}

            if action == "cancel":
                rec.status = "cancelled"
                rec.revision += 1
                rec.updated_at = now
                session.add(rec)
                return {"cancelled": rec.todo_id, "item": _serialize_schedule(rec)}

            rec.status = "done"
            rec.revision += 1
            rec.updated_at = now
            session.add(rec)
            return {"completed": rec.todo_id, "item": _serialize_schedule(rec)}
