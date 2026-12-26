"""Retry local attribution only. A completed learning task owns its review material."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any

from sqlalchemy import delete, update
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session, col, select

from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import BackgroundTaskRecord, MessageRecord, PersonWritebackCandidate
from maibot_mcp.memory.host_ports import get_person_id, is_bot_self
from maibot_mcp.onebot.models import parse_session_id


RETRY_SECONDS = 3600
MAX_RETRIES = 3


@dataclass(frozen=True)
class PendingFact:
    key: str
    session_id: str
    person_id: str
    fact: str
    message_db_id: int


def _candidate(session: Session, sid: str, item: dict[str, Any]) -> PendingFact | None:
    """独立核对发言人。正文是否与候选相符，始终交给原写回路径判断。"""
    row_id = item.get("source_db_id")
    pid, fact = item.get("person_id"), item.get("fact")
    if type(row_id) is not int or row_id <= 0 or not isinstance(pid, str) or not isinstance(fact, str):
        return None
    msg = session.get(MessageRecord, row_id)
    if (not msg or msg.session_id != sid or not msg.platform_msg_id or not msg.sender_id
            or msg.event_kind != "message" or msg.domain != "real_chat" or msg.is_self or msg.recalled
            or msg.is_notify or msg.is_command or msg.clear_context_marker or msg.reply_to_msg_id):
        return None
    try:
        platform, kind, target = parse_session_id(sid)
    except ValueError:
        return None
    if (get_person_id(platform, msg.sender_id) != pid or is_bot_self(platform, msg.sender_id)
            or (kind == "private" and get_person_id(platform, target) != pid)):
        return None
    duplicate = session.exec(select(MessageRecord.id).where(
        MessageRecord.session_id == sid, MessageRecord.platform_msg_id == msg.platform_msg_id,
        MessageRecord.id != row_id,
    ).limit(1)).first()
    if duplicate is not None:
        return None
    # 不绑定可修复的正文解析结果。替换消息、改人或改会话后旧候选均失效。
    cleaned = " ".join(fact.split())
    identity = [sid, pid, cleaned, row_id, msg.platform_msg_id, msg.account_id, msg.timestamp]
    key = sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    return PendingFact(key, sid, pid, cleaned, row_id)


def _review(session: Session, task_id: str) -> tuple[str, list[dict[str, Any]]]:
    task = session.exec(select(BackgroundTaskRecord.session_id, BackgroundTaskRecord.result_json).where(
        BackgroundTaskRecord.task_id == task_id, BackgroundTaskRecord.status == "COMPLETED",
        BackgroundTaskRecord.task_type == "chat_learn",
    )).first()
    if not task:
        return "", []
    try:
        result = json.loads(task[1])
    except ValueError:
        return "", []
    items = result.get("person_fact_review") if isinstance(result, dict) else None
    return task[0], items if isinstance(items, list) else []


def stage_candidates(session: Session, task_id: str, now: float) -> None:
    """与租约提交同一事务。相同候选重复出现时沿用原有进度。"""
    sid, items = _review(session, task_id)
    for index, item in enumerate(items):
        candidate = _candidate(session, sid, item)
        if candidate:
            session.execute(insert(PersonWritebackCandidate).values(
                candidate_id=candidate.key, task_id=task_id, review_index=index, retry_at=now + RETRY_SECONDS,
                attempts=0,
            ).on_conflict_do_nothing(index_elements=["candidate_id"]))


def take_due(db: DatabaseManager, now: float) -> PendingFact | None:
    """只领取一条，从本次领取起再等一小时。停机时间不折算重试次数。"""
    with db.session() as session:
        queue = PersonWritebackCandidate
        row = session.exec(select(queue).where(
            col(queue.attempts).in_(range(MAX_RETRIES)), col(queue.retry_at) <= now,
        ).order_by(col(queue.retry_at), col(queue.candidate_id)).limit(1)).first()
        if not row:
            return None
        claimed = session.exec(update(queue).where(
            col(queue.candidate_id) == row.candidate_id, col(queue.attempts) == row.attempts,
            col(queue.retry_at) <= now,
        ).values(attempts=row.attempts + 1, retry_at=now + RETRY_SECONDS))
        if claimed.rowcount != 1:
            return None
        sid, items = _review(session, row.task_id)
        item = items[row.review_index] if 0 <= row.review_index < len(items) else None
        candidate = _candidate(session, sid, item) if isinstance(item, dict) else None
        if not candidate or candidate.key != row.candidate_id:
            session.delete(row)
            return None
        return candidate


def discard(db: DatabaseManager, key: str) -> None:
    with db.session() as session:
        session.exec(delete(PersonWritebackCandidate).where(col(PersonWritebackCandidate.candidate_id) == key))
