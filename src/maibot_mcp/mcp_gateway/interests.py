"""Small, scoped interests. These never enter factual memory or trigger a model call."""
from __future__ import annotations

import re
import time
from uuid import uuid4

from sqlmodel import select

from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import BotInterestRecord

MAX_ITEMS = 8
LIFETIME = 14 * 86400
COOLDOWN = 3 * 86400
_COMMON = set("这个 那个 现在 今天 一下 之前 刚才 什么 怎么 还是 已经 自己 可以 时候 真的 想看 看看 知道 一点 画面".split())


def _terms(text: str) -> set[str]:
    result = set(re.findall(r"[a-z0-9]{2,}", text.casefold()))
    for word in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        result.update(word[i:i+2] for i in range(len(word)-1))
    return result - _COMMON


def _scope(grant: str, sid: str):
    return select(BotInterestRecord).where(
        BotInterestRecord.grant_id == grant, BotInterestRecord.session_id == sid
    )


def change_interest(
    db: DatabaseManager, grant: str, sid: str, text: str, item_id: str, *, now: float, offer: bool,
) -> dict[str, str] | None:
    """An explicit id edits/closes only an existing item in this conversation."""
    with db.session() as session:
        items = sorted(session.exec(_scope(grant, sid)).all(), key=lambda i: i.updated_at, reverse=True)
        current = next((i for i in items if i.id == item_id), None) if item_id else None
        if item_id and current is None:
            return
        if not text:
            if current is not None:
                session.delete(current)
            return
        if any(i.text == text and i.updated_at > now - LIFETIME for i in items):
            return
        if current is None:
            current = BotInterestRecord(id=uuid4().hex[:12], session_id=sid, grant_id=grant, text=text, updated_at=now)
            for old in items[MAX_ITEMS-1:]:
                session.delete(old)
        current.text = text
        current.updated_at = now
        if offer:
            current.last_offered = now
        session.add(current)
        return {"id": current.id, "text": current.text}


def recall_interest(
    db: DatabaseManager, grant: str, sid: str, query: str, *, idle: bool = False, now: float | None = None,
) -> list[dict[str, str]]:
    """Offer at most one relevant item, with a cooldown even if the bot chooses silence."""
    now = time.time() if now is None else now
    with db.session() as session:
        terms = _terms(query[-600:])
        ranked = []
        for item in session.exec(_scope(grant, sid)).all():
            if item.updated_at <= now - LIFETIME:
                session.delete(item)
                continue
            if item.last_offered and now - item.last_offered < COOLDOWN:
                continue
            score = len(terms & _terms(item.text))
            if score or idle:
                ranked.append((score, -item.last_offered, item.updated_at, item.id, item))
        if not ranked:
            return []
        item = max(ranked)[-1]
        item.last_offered = now
        return [{"id": item.id, "text": item.text}]
