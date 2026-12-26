"""Manual expression/jargon CRUD, review workflows, import/export, and text-learning jobs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional
from uuid import uuid4

from sqlmodel import select

import asyncio
import json
import json_repair
import re
import time

from maibot_mcp.core.models import (
    ChatSessionRecord,
    ExpressionRecord,
    JargonRecord,
    TextLearningJobRecord,
)
from maibot_mcp.focus.sharing import rule_matches

if TYPE_CHECKING:
    from maibot_mcp.core.config import ConfigManager
    from maibot_mcp.core.database import DatabaseManager
    from maibot_mcp.core.llm_client import OpenAICompatClient
    from .codex_pool import CodexPool

_TEXT_CHUNK_LENGTH = 4500


def split_learning_text(raw_text: str, max_len: int = _TEXT_CHUNK_LENGTH) -> List[str]:
    """Split raw text into <=max_len chunks preferring paragraph, line, and sentence boundaries."""
    cleaned = raw_text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_len:
        return [cleaned]
    chunks: List[str] = []
    pos = 0
    total = len(cleaned)
    while pos < total:
        end = min(total, pos + max_len)
        if end < total:
            window = cleaned[pos:end]
            cut = window.rfind("\n\n")
            if cut < max_len // 3:
                cut = window.rfind("\n")
            if cut < max_len // 3:
                for sep in ("。", "！", "？", ".", "!", "?"):
                    idx = window.rfind(sep)
                    if idx >= max_len // 3:
                        cut = idx + 1
                        break
            if cut >= max_len // 4:
                end = pos + cut
        piece = cleaned[pos:end].strip()
        if piece:
            chunks.append(piece)
        pos = end
    return chunks


class LearningReviewMixin:
    """Mixin providing WebUI/manual CRUD, curation, import/export, and text-learning jobs."""

    if TYPE_CHECKING:
        _db: DatabaseManager
        _config_manager: ConfigManager
        _llm: OpenAICompatClient
        _delivered_jargons: Dict[str, Dict[str, float]]

        def _enqueue_task_sync(
            self,
            *,
            task_type: str,
            session_id: str,
            dedup_key: str,
            payload: Dict[str, Any],
        ) -> Optional[int]: ...

    def _sharing_group_member_session_ids(self, session: Any, group_id: str, kind: str) -> Optional[set[str]]:
        cfg = self._config_manager.config
        group = next((g for g in cfg.sharing_groups if g.id == group_id and g.enabled), None)
        if group is None:
            return set()
        if kind == "expression" and not group.share_expression:
            return set()
        if kind == "jargon" and not group.share_jargon:
            return set()
        all_chats = list(session.exec(select(ChatSessionRecord)).all())
        matched: set[str] = {f"share:{group.id}"}
        for chat in all_chats:
            if any(rule_matches(rule, chat.platform, chat.chat_type, chat.target_id) for rule in group.targets):
                matched.add(chat.session_id)
        for rule in group.targets:
            if rule.item_id != "*":
                matched.add(f"{rule.platform}:{rule.chat_type}:{rule.item_id}")
        return matched

    @staticmethod
    def _serialize_expression(r: ExpressionRecord, name_map: Dict[str, str]) -> Dict[str, Any]:
        is_global = bool(r.is_global or not r.session_id)
        display_name = "全局（所有聊天）" if is_global else name_map.get(r.session_id, r.session_id)
        return {
            "id": r.id,
            "session_id": r.session_id,
            "display_name": display_name,
            "is_global": is_global,
            "situation": r.situation,
            "style": r.style,
            "count": r.count,
            "checked": bool(r.checked),
            "rejected": bool(r.rejected),
            "modified_by": r.modified_by or "",
            "is_curated": bool(r.checked and r.modified_by == "user"),
            "created_at": r.created_at or r.last_active_time,
            "last_active_time": r.last_active_time,
        }

    def _invalidate_jargon_delivery_cache(self, session_id: str = "", *, clear_all: bool = False) -> None:
        if not hasattr(self, "_delivered_jargons"):
            return
        if clear_all or not session_id:
            self._delivered_jargons.clear()
        else:
            self._delivered_jargons.pop(session_id, None)

    @staticmethod
    def _normalize_jargon_key(content: str) -> str:
        return " ".join(str(content or "").strip().lower().split())

    @staticmethod
    def _parse_jargon_clues(raw_json: str) -> List[str]:
        try:
            parsed = json.loads(raw_json or "[]")
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if isinstance(x, str) and str(x).strip()]
        except Exception:
            pass
        return []

    @classmethod
    def _serialize_jargon(
        cls,
        r: JargonRecord,
        name_map: Dict[str, str],
        *,
        peer_groups: Optional[Dict[str, List[JargonRecord]]] = None,
    ) -> Dict[str, Any]:
        display_name = (
            "全局（所有聊天）"
            if r.is_global and not r.session_id
            else name_map.get(r.session_id, r.session_id or "全局（所有聊天）")
        )
        peer_scopes: List[Dict[str, Any]] = []
        if peer_groups is not None:
            key = cls._normalize_jargon_key(r.content)
            for peer in peer_groups.get(key, []):
                if peer.id == r.id:
                    continue
                peer_dn = (
                    "全局（所有聊天）"
                    if peer.is_global and not peer.session_id
                    else name_map.get(peer.session_id, peer.session_id or "全局（所有聊天）")
                )
                peer_scopes.append(
                    {
                        "id": peer.id,
                        "session_id": peer.session_id,
                        "display_name": peer_dn,
                        "is_global": bool(peer.is_global),
                        "meaning": peer.meaning,
                        "is_jargon": bool(peer.is_jargon),
                        "auto_update_paused": bool(peer.auto_update_paused),
                    }
                )
        return {
            "id": r.id,
            "session_id": r.session_id,
            "display_name": display_name,
            "content": r.content,
            "meaning": r.meaning,
            "is_jargon": bool(r.is_jargon),
            "is_complete": bool(r.is_complete),
            "is_global": bool(r.is_global),
            "auto_update_paused": bool(r.auto_update_paused),
            "created_by": r.created_by or "AI",
            "count": r.count,
            "clues": cls._parse_jargon_clues(r.raw_content_json),
            "peer_count": len(peer_scopes),
            "peer_scopes": peer_scopes,
            "created_at": r.created_at or r.updated_at,
            "updated_at": r.updated_at,
        }

    # --- Expressions Full CRUD, Review, Scope & Import/Export ---

    def list_expressions_sync(self, *, limit: int = 80) -> List[Dict[str, Any]]:
        return self.query_expressions_sync(page=1, page_size=limit)["items"]

    def query_expressions_sync(
        self,
        *,
        session_id: str = "",
        sharing_group_id: str = "",
        only_global: bool = False,
        review_filter: str = "all",
        search: str = "",
        sort_by: str = "time",
        page: int = 1,
        page_size: int = 30,
    ) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            all_rows = list(session.exec(select(ExpressionRecord)).all())
            name_map = self._session_name_map(session, {r.session_id for r in all_rows if r.session_id})
            group_members = (
                self._sharing_group_member_session_ids(session, sharing_group_id, "expression")
                if sharing_group_id
                else None
            )

        kw = search.strip().lower()
        filtered: List[ExpressionRecord] = []
        for r in all_rows:
            is_glob = bool(r.is_global or not r.session_id)
            if only_global:
                if not is_glob:
                    continue
            elif session_id:
                if r.session_id != session_id:
                    continue
            elif group_members is not None:
                if not is_glob and r.session_id not in group_members:
                    continue

            is_curated = bool(r.checked and r.modified_by == "user")
            if review_filter == "user_checked" and not is_curated:
                continue
            if review_filter == "unchecked" and is_curated:
                continue

            if kw and kw not in f"{r.situation} {r.style}".lower():
                continue
            filtered.append(r)

        if sort_by == "time_asc":
            filtered.sort(key=lambda r: (r.last_active_time, r.id or 0))
        elif sort_by == "created":
            filtered.sort(key=lambda r: (r.created_at or r.last_active_time, r.id or 0), reverse=True)
        elif sort_by == "created_asc":
            filtered.sort(key=lambda r: (r.created_at or r.last_active_time, r.id or 0))
        elif sort_by == "count":
            filtered.sort(key=lambda r: (r.count, r.last_active_time), reverse=True)
        else:
            filtered.sort(key=lambda r: (r.last_active_time, r.id or 0), reverse=True)

        total = len(filtered)
        bounded_size = max(1, min(int(page_size), 200))
        bounded_page = max(1, int(page))
        start = (bounded_page - 1) * bounded_size
        page_rows = filtered[start : start + bounded_size]

        chat_counts: Dict[str, int] = {}
        global_count = 0
        curated_count = 0
        for r in all_rows:
            if r.checked and r.modified_by == "user":
                curated_count += 1
            if r.is_global or not r.session_id:
                global_count += 1
            else:
                chat_counts[r.session_id] = chat_counts.get(r.session_id, 0) + 1

        return {
            "items": [self._serialize_expression(r, name_map) for r in page_rows],
            "total": total,
            "page": bounded_page,
            "page_size": bounded_size,
            "summary": {
                "total": len(all_rows),
                "curated": curated_count,
                "unchecked": len(all_rows) - curated_count,
                "global_count": global_count,
            },
            "chat_counts": [
                {"session_id": sid, "display_name": name_map.get(sid, sid), "count": cnt}
                for sid, cnt in sorted(chat_counts.items(), key=lambda x: x[1], reverse=True)
            ],
        }

    def create_expression_sync(
        self,
        *,
        situation: str,
        style: str,
        session_id: str = "",
        is_global: bool = False,
    ) -> Dict[str, Any]:
        clean_sit = situation.strip()[:200]
        clean_style = style.strip()[:300]
        if not clean_sit or not clean_style:
            raise ValueError("语境 (situation) 与说话风格 (style) 均不能为空")
        if not is_global and not session_id.strip():
            raise ValueError("非全局表达必须指定所属聊天")
        now = time.time()
        with self._db.session() as session:
            rec = ExpressionRecord(
                session_id="" if is_global else session_id.strip(),
                situation=clean_sit,
                style=clean_style,
                count=1.0,
                checked=bool(is_global),
                rejected=False,
                modified_by="user" if is_global else "",
                is_global=is_global,
                created_at=now,
                last_active_time=now,
            )
            session.add(rec)
            session.flush()
            session.refresh(rec)
            name_map = self._session_name_map(session, {rec.session_id} if rec.session_id else set())
            return self._serialize_expression(rec, name_map)

    def update_expression_sync(
        self,
        expr_id: int,
        *,
        situation: Optional[str] = None,
        style: Optional[str] = None,
        session_id: Optional[str] = None,
        is_global: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._db.session() as session:
            rec = session.get(ExpressionRecord, expr_id)
            if rec is None:
                return None
            if situation is not None and situation.strip():
                rec.situation = situation.strip()[:200]
            if style is not None and style.strip():
                rec.style = style.strip()[:300]
            if is_global is not None:
                rec.is_global = is_global
                if is_global:
                    rec.session_id = ""
            if session_id is not None and not rec.is_global:
                rec.session_id = session_id.strip()
            rec.last_active_time = time.time()
            session.add(rec)
            session.flush()
            session.refresh(rec)
            name_map = self._session_name_map(session, {rec.session_id} if rec.session_id else set())
            return self._serialize_expression(rec, name_map)

    def set_expression_review_status_sync(self, expr_id: int, *, approved: bool) -> Optional[Dict[str, Any]]:
        with self._db.session() as session:
            rec = session.get(ExpressionRecord, expr_id)
            if rec is None:
                return None
            rec.checked = approved
            rec.modified_by = "user" if approved else ""
            rec.rejected = False
            session.add(rec)
            session.flush()
            session.refresh(rec)
            name_map = self._session_name_map(session, {rec.session_id} if rec.session_id else set())
            return self._serialize_expression(rec, name_map)

    def review_expressions_batch_sync(self, items: List[Dict[str, Any]]) -> Dict[str, int]:
        """MaiBot quick reviewer semantics: approved=True curates; approved=False deletes."""
        approved_count = 0
        deleted_count = 0
        with self._db.session() as session:
            for item in items:
                expr_id = int(item.get("id") or 0)
                approved = bool(item.get("approved"))
                rec = session.get(ExpressionRecord, expr_id)
                if rec is None:
                    continue
                if approved:
                    rec.checked = True
                    rec.modified_by = "user"
                    rec.rejected = False
                    session.add(rec)
                    approved_count += 1
                else:
                    session.delete(rec)
                    deleted_count += 1
        return {"approved": approved_count, "deleted": deleted_count}

    def delete_expression_sync(self, expr_id: int) -> bool:
        with self._db.session() as session:
            rec = session.get(ExpressionRecord, expr_id)
            if rec is None:
                return False
            session.delete(rec)
            return True

    def batch_delete_expressions_sync(self, ids: List[int]) -> int:
        deleted = 0
        with self._db.session() as session:
            for expr_id in ids:
                rec = session.get(ExpressionRecord, expr_id)
                if rec is not None:
                    session.delete(rec)
                    deleted += 1
        return deleted

    def clear_session_expressions_sync(self, session_id: str) -> int:
        deleted = 0
        with self._db.session() as session:
            rows = list(session.exec(select(ExpressionRecord).where(ExpressionRecord.session_id == session_id)).all())
            for r in rows:
                session.delete(r)
                deleted += 1
        return deleted

    def export_expressions_sync(
        self,
        *,
        ids: Optional[List[int]] = None,
        session_id: str = "",
        sharing_group_id: str = "",
    ) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            all_rows = list(session.exec(select(ExpressionRecord)).all())
            group_members = (
                self._sharing_group_member_session_ids(session, sharing_group_id, "expression")
                if sharing_group_id
                else None
            )
        id_set = set(ids) if ids else None
        selected: List[ExpressionRecord] = []
        for r in all_rows:
            if id_set is not None:
                if r.id in id_set:
                    selected.append(r)
            elif session_id:
                if r.session_id == session_id:
                    selected.append(r)
            elif group_members is not None:
                if r.is_global or r.session_id in group_members:
                    selected.append(r)
            else:
                selected.append(r)
        return {
            "type": "maibot.expression.export",
            "version": 1,
            "exported_at": time.time(),
            "expressions": [
                {
                    "situation": r.situation,
                    "style": r.style,
                    "count": r.count,
                    "checked": bool(r.checked),
                    "modified_by": r.modified_by or "",
                }
                for r in selected
            ],
        }

    def import_expressions_sync(
        self,
        *,
        expressions: List[Dict[str, Any]],
        session_ids: Optional[List[str]] = None,
        is_global: bool = False,
    ) -> Dict[str, int]:
        targets = [""] if is_global else [s.strip() for s in (session_ids or []) if s.strip()]
        if not targets:
            raise ValueError("请指定目标聊天或勾选全局导入")
        imported = 0
        skipped = 0
        now = time.time()
        with self._db.session() as session:
            for target_sid in targets:
                for item in expressions:
                    if not isinstance(item, dict):
                        continue
                    sit = str(item.get("situation") or item.get("title") or "").strip()[:200]
                    sty = str(item.get("style") or item.get("description") or "").strip()[:300]
                    if not sit or not sty:
                        skipped += 1
                        continue
                    existing = session.exec(
                        select(ExpressionRecord).where(
                            ExpressionRecord.session_id == target_sid,
                            ExpressionRecord.is_global == is_global,
                            ExpressionRecord.situation == sit,
                            ExpressionRecord.style == sty,
                        )
                    ).first()
                    if existing is not None:
                        skipped += 1
                        continue
                    session.add(
                        ExpressionRecord(
                            session_id=target_sid,
                            situation=sit,
                            style=sty,
                            count=float(item.get("count") or 1.0),
                            checked=bool(item.get("checked", True)),
                            rejected=False,
                            modified_by=str(item.get("modified_by") or "user"),
                            is_global=is_global,
                            created_at=now,
                            last_active_time=now,
                        )
                    )
                    imported += 1
        return {"imported": imported, "skipped": skipped}

    # --- Jargons Full CRUD, Pin/Unpin, 6-Way Classification & Import/Export ---

    def list_jargons_sync(self, *, limit: int = 80) -> List[Dict[str, Any]]:
        return self.query_jargons_sync(page=1, page_size=limit)["items"]

    def query_jargons_sync(
        self,
        *,
        session_id: str = "",
        sharing_group_id: str = "",
        classification: str = "total",
        search: str = "",
        sort_by: str = "time",
        page: int = 1,
        page_size: int = 30,
    ) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            all_rows = list(session.exec(select(JargonRecord)).all())
            name_map = self._session_name_map(session, {r.session_id for r in all_rows if r.session_id})
            group_members = (
                self._sharing_group_member_session_ids(session, sharing_group_id, "jargon")
                if sharing_group_id
                else None
            )

        peer_groups: Dict[str, List[JargonRecord]] = {}
        for r in all_rows:
            peer_groups.setdefault(self._normalize_jargon_key(r.content), []).append(r)

        kw = search.strip().lower()
        filtered: List[JargonRecord] = []
        for r in all_rows:
            if classification != "global_count":
                if session_id:
                    if r.session_id != session_id:
                        continue
                elif group_members is not None:
                    if not r.is_global and r.session_id not in group_members:
                        continue

            has_meaning = bool((r.meaning or "").strip())
            if classification == "confirmed_jargon" and not (r.is_jargon and has_meaning):
                continue
            elif classification == "confirmed_not_jargon" and (r.is_jargon and has_meaning):
                continue
            elif classification == "manual_jargon" and r.created_by != "MANUAL":
                continue
            elif classification == "global_count" and not r.is_global:
                continue
            elif classification == "complete_count" and not r.is_complete:
                continue
            elif classification == "paused" and not r.auto_update_paused:
                continue
            elif classification == "multi_scope" and len(peer_groups.get(self._normalize_jargon_key(r.content), [])) < 2:
                continue

            if kw and kw not in f"{r.content} {r.meaning}".lower():
                continue
            filtered.append(r)

        if sort_by == "time_asc":
            filtered.sort(key=lambda r: (r.updated_at, r.id or 0))
        elif sort_by == "created":
            filtered.sort(key=lambda r: (r.created_at or r.updated_at, r.id or 0), reverse=True)
        elif sort_by == "created_asc":
            filtered.sort(key=lambda r: (r.created_at or r.updated_at, r.id or 0))
        elif sort_by == "count":
            filtered.sort(key=lambda r: (r.count, r.updated_at), reverse=True)
        else:
            filtered.sort(key=lambda r: (r.updated_at, r.id or 0), reverse=True)

        total = len(filtered)
        bounded_size = max(1, min(int(page_size), 200))
        bounded_page = max(1, int(page))
        start = (bounded_page - 1) * bounded_size
        page_rows = filtered[start : start + bounded_size]

        summary = {
            "total": len(all_rows),
            "confirmed_jargon": sum(1 for r in all_rows if r.is_jargon and bool((r.meaning or "").strip())),
            "confirmed_not_jargon": sum(1 for r in all_rows if not (r.is_jargon and bool((r.meaning or "").strip()))),
            "manual_jargon": sum(1 for r in all_rows if r.created_by == "MANUAL"),
            "global_count": sum(1 for r in all_rows if r.is_global),
            "complete_count": sum(1 for r in all_rows if r.is_complete),
            "paused_count": sum(1 for r in all_rows if r.auto_update_paused),
            "multi_scope_count": sum(
                1 for r in all_rows if len(peer_groups.get(self._normalize_jargon_key(r.content), [])) >= 2
            ),
        }
        chat_counts: Dict[str, int] = {}
        for r in all_rows:
            if r.session_id:
                chat_counts[r.session_id] = chat_counts.get(r.session_id, 0) + 1

        return {
            "items": [self._serialize_jargon(r, name_map, peer_groups=peer_groups) for r in page_rows],
            "total": total,
            "page": bounded_page,
            "page_size": bounded_size,
            "summary": summary,
            "chat_counts": [
                {"session_id": sid, "display_name": name_map.get(sid, sid), "count": cnt}
                for sid, cnt in sorted(chat_counts.items(), key=lambda x: x[1], reverse=True)
            ],
        }

    def _serialize_single_jargon_in_session(self, session: Any, rec: JargonRecord) -> Dict[str, Any]:
        key = self._normalize_jargon_key(rec.content)
        peers = [
            r
            for r in session.exec(select(JargonRecord)).all()
            if self._normalize_jargon_key(r.content) == key
        ]
        sids = {r.session_id for r in peers if r.session_id}
        if rec.session_id:
            sids.add(rec.session_id)
        name_map = self._session_name_map(session, sids)
        return self._serialize_jargon(rec, name_map, peer_groups={key: peers})

    def create_jargon_sync(
        self,
        *,
        content: str,
        meaning: str = "",
        session_id: str = "",
        is_global: bool = False,
        auto_update_paused: bool = False,
    ) -> Dict[str, Any]:
        clean_content = content.strip()[:80]
        clean_meaning = meaning.strip()[:300]
        if not clean_content:
            raise ValueError("黑话词条 (content) 不能为空")
        if not is_global and not session_id.strip():
            raise ValueError("非全局黑话必须指定所属聊天")
        now = time.time()
        target_sid = "" if is_global else session_id.strip()
        norm_key = self._normalize_jargon_key(clean_content)
        with self._db.session() as session:
            existing_scope_rows = list(
                session.exec(
                    select(JargonRecord).where(
                        JargonRecord.session_id == target_sid,
                        JargonRecord.is_global == is_global,
                    )
                ).all()
            )
            if any(self._normalize_jargon_key(r.content) == norm_key for r in existing_scope_rows):
                raise ValueError("该范围下已存在同名黑话词条，请直接编辑原词条或选择其他聊天流建立分义")
            rec = JargonRecord(
                session_id=target_sid,
                content=clean_content,
                meaning=clean_meaning,
                is_jargon=bool(clean_meaning),
                is_complete=bool(clean_meaning),
                is_global=is_global,
                auto_update_paused=bool(auto_update_paused),
                created_by="MANUAL",
                count=1,
                created_at=now,
                updated_at=now,
            )
            session.add(rec)
            session.flush()
            session.refresh(rec)
            payload = self._serialize_single_jargon_in_session(session, rec)
        self._invalidate_jargon_delivery_cache(target_sid, clear_all=is_global)
        return payload

    def update_jargon_sync(
        self,
        jargon_id: int,
        *,
        content: Optional[str] = None,
        meaning: Optional[str] = None,
        session_id: Optional[str] = None,
        is_jargon: Optional[bool] = None,
        is_global: Optional[bool] = None,
        auto_update_paused: Optional[bool] = None,
        created_by: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._db.session() as session:
            rec = session.get(JargonRecord, jargon_id)
            if rec is None:
                return None
            next_content = content.strip()[:80] if (content is not None and content.strip()) else rec.content
            next_global = rec.is_global if is_global is None else bool(is_global)
            if next_global:
                next_sid = "" if session_id is None else session_id.strip()
                if is_global is True and session_id is None:
                    next_sid = ""
            else:
                next_sid = rec.session_id if session_id is None else session_id.strip()
                if not next_sid:
                    raise ValueError("非全局黑话必须指定所属聊天")

            norm_key = self._normalize_jargon_key(next_content)
            conflict_rows = list(
                session.exec(
                    select(JargonRecord).where(
                        JargonRecord.session_id == next_sid,
                        JargonRecord.is_global == next_global,
                        JargonRecord.id != jargon_id,
                    )
                ).all()
            )
            if any(self._normalize_jargon_key(r.content) == norm_key for r in conflict_rows):
                raise ValueError("目标范围下已存在同名黑话词条，无法重复设置")

            rec.content = next_content
            rec.is_global = next_global
            rec.session_id = next_sid
            if meaning is not None:
                rec.meaning = meaning.strip()[:300]
                if rec.meaning:
                    rec.is_complete = True
            if is_jargon is not None:
                rec.is_jargon = is_jargon
            if auto_update_paused is not None:
                rec.auto_update_paused = bool(auto_update_paused)
            if created_by in ("AI", "MANUAL"):
                rec.created_by = created_by
            rec.updated_at = time.time()
            session.add(rec)
            session.flush()
            session.refresh(rec)
            payload = self._serialize_single_jargon_in_session(session, rec)
        self._invalidate_jargon_delivery_cache(clear_all=True)
        return payload

    def fork_jargon_sync(
        self,
        jargon_id: int,
        *,
        target_session_id: str = "",
        is_global: bool = False,
        meaning: Optional[str] = None,
        auto_update_paused: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Create a sibling per-chat (or global) definition for an existing jargon term."""
        with self._db.session() as session:
            src = session.get(JargonRecord, jargon_id)
            if src is None:
                return None
            clean_meaning = src.meaning if meaning is None else meaning.strip()[:300]
            clean_sid = "" if is_global else target_session_id.strip()
            if not is_global and not clean_sid:
                raise ValueError("非全局分义必须指定目标聊天流")
            norm_key = self._normalize_jargon_key(src.content)
            existing_rows = list(
                session.exec(
                    select(JargonRecord).where(
                        JargonRecord.session_id == clean_sid,
                        JargonRecord.is_global == is_global,
                    )
                ).all()
            )
            if any(self._normalize_jargon_key(r.content) == norm_key for r in existing_rows):
                raise ValueError("目标范围下已存在该词条，请直接编辑对应词条")
            now = time.time()
            rec = JargonRecord(
                session_id=clean_sid,
                content=src.content,
                meaning=clean_meaning,
                is_jargon=bool(clean_meaning),
                is_complete=bool(clean_meaning),
                is_global=is_global,
                auto_update_paused=bool(auto_update_paused),
                created_by="MANUAL",
                count=1,
                created_at=now,
                updated_at=now,
            )
            session.add(rec)
            session.flush()
            session.refresh(rec)
            payload = self._serialize_single_jargon_in_session(session, rec)
        self._invalidate_jargon_delivery_cache(clean_sid, clear_all=is_global)
        return payload

    def batch_set_jargon_sync(self, ids: List[int], *, is_jargon: bool) -> int:
        updated = 0
        now = time.time()
        with self._db.session() as session:
            for jid in ids:
                rec = session.get(JargonRecord, jid)
                if rec is not None:
                    rec.is_jargon = is_jargon
                    rec.updated_at = now
                    session.add(rec)
                    updated += 1
        if updated:
            self._invalidate_jargon_delivery_cache(clear_all=True)
        return updated

    def batch_set_jargon_paused_sync(self, ids: List[int], *, auto_update_paused: bool) -> int:
        updated = 0
        now = time.time()
        with self._db.session() as session:
            for jid in ids:
                rec = session.get(JargonRecord, jid)
                if rec is not None:
                    rec.auto_update_paused = bool(auto_update_paused)
                    rec.updated_at = now
                    session.add(rec)
                    updated += 1
        return updated

    def delete_jargon_sync(self, jargon_id: int) -> bool:
        with self._db.session() as session:
            rec = session.get(JargonRecord, jargon_id)
            if rec is None:
                return False
            session.delete(rec)
        self._invalidate_jargon_delivery_cache(clear_all=True)
        return True

    def batch_delete_jargons_sync(self, ids: List[int]) -> int:
        deleted = 0
        with self._db.session() as session:
            for jid in ids:
                rec = session.get(JargonRecord, jid)
                if rec is not None:
                    session.delete(rec)
                    deleted += 1
        if deleted:
            self._invalidate_jargon_delivery_cache(clear_all=True)
        return deleted

    def export_jargons_sync(
        self,
        *,
        ids: Optional[List[int]] = None,
        session_id: str = "",
        sharing_group_id: str = "",
    ) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            all_rows = list(session.exec(select(JargonRecord)).all())
            group_members = (
                self._sharing_group_member_session_ids(session, sharing_group_id, "jargon")
                if sharing_group_id
                else None
            )
        id_set = set(ids) if ids else None
        selected: List[JargonRecord] = []
        for r in all_rows:
            if id_set is not None:
                if r.id in id_set:
                    selected.append(r)
            elif session_id:
                if r.session_id == session_id:
                    selected.append(r)
            elif group_members is not None:
                if r.is_global or r.session_id in group_members:
                    selected.append(r)
            else:
                selected.append(r)
        return {
            "type": "maibot.jargon.export",
            "version": 1,
            "exported_at": time.time(),
            "jargons": [
                {
                    "content": r.content,
                    "meaning": r.meaning,
                    "is_jargon": bool(r.is_jargon),
                    "is_global": bool(r.is_global),
                    "auto_update_paused": bool(r.auto_update_paused),
                    "created_by": r.created_by or "MANUAL",
                    "count": r.count,
                }
                for r in selected
            ],
        }

    def import_jargons_sync(
        self,
        *,
        jargons: List[Dict[str, Any]],
        session_ids: Optional[List[str]] = None,
        is_global: bool = False,
        conflict_strategy: str = "skip",
    ) -> Dict[str, int]:
        targets = [""] if is_global else [s.strip() for s in (session_ids or []) if s.strip()]
        if not targets:
            raise ValueError("请指定目标聊天或勾选全局导入")
        imported = 0
        skipped = 0
        now = time.time()
        with self._db.session() as session:
            for target_sid in targets:
                scope_rows = list(
                    session.exec(
                        select(JargonRecord).where(
                            JargonRecord.session_id == target_sid,
                            JargonRecord.is_global == is_global,
                        )
                    ).all()
                )
                by_norm: Dict[str, JargonRecord] = {
                    self._normalize_jargon_key(r.content): r for r in scope_rows
                }
                for item in jargons:
                    if not isinstance(item, dict):
                        continue
                    content = str(item.get("content") or item.get("title") or "").strip()[:80]
                    meaning = str(item.get("meaning") or item.get("description") or "").strip()[:300]
                    if not content:
                        skipped += 1
                        continue
                    norm_k = self._normalize_jargon_key(content)
                    existing = by_norm.get(norm_k)
                    if existing is not None:
                        if conflict_strategy == "overwrite":
                            existing.meaning = meaning
                            existing.is_jargon = bool(item.get("is_jargon", bool(meaning)))
                            existing.is_complete = bool(meaning)
                            existing.auto_update_paused = bool(
                                item.get("auto_update_paused", existing.auto_update_paused)
                            )
                            existing.created_by = "MANUAL"
                            existing.updated_at = now
                            session.add(existing)
                            imported += 1
                        elif conflict_strategy == "merge" and meaning:
                            cur_m = existing.meaning.strip()
                            if not cur_m:
                                existing.meaning = meaning
                            elif meaning not in cur_m:
                                existing.meaning = f"{cur_m}；{meaning}"[:300]
                            existing.is_jargon = bool(existing.is_jargon or item.get("is_jargon", True))
                            existing.is_complete = True
                            if item.get("auto_update_paused"):
                                existing.auto_update_paused = True
                            existing.updated_at = now
                            session.add(existing)
                            imported += 1
                        else:
                            skipped += 1
                        continue
                    new_rec = JargonRecord(
                        session_id=target_sid,
                        content=content,
                        meaning=meaning,
                        is_jargon=bool(item.get("is_jargon", bool(meaning))),
                        is_complete=bool(meaning),
                        is_global=is_global,
                        auto_update_paused=bool(item.get("auto_update_paused", False)),
                        created_by="MANUAL",
                        count=int(item.get("count") or 1),
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(new_rec)
                    by_norm[norm_k] = new_rec
                    imported += 1
        if imported:
            self._invalidate_jargon_delivery_cache(clear_all=True)
        return {"imported": imported, "skipped": skipped}

    # --- Text Learning Import (Antigravity Queue + Optional Direct API) ---

    async def submit_text_learning_job(
        self,
        *,
        kind: str,
        text: str,
        mode: str = "queue",
    ) -> Dict[str, Any]:
        """Submit raw text for expression/jargon candidate extraction via Antigravity queue or learner API."""
        clean_kind = kind.strip().lower()
        if clean_kind not in ("expression", "jargon"):
            raise ValueError("kind 必须是 expression 或 jargon")
        if len(text) > 200_000:
            raise ValueError("单次输入文本不能超过 200,000 字")
        chunks = split_learning_text(text)
        if not chunks:
            raise ValueError("输入文本不能为空")

        job_id = f"tl_{uuid4().hex[:12]}"
        now = time.time()

        if mode == "api":
            has_fallback = self._quota_fallback.is_enabled()
            if not self._llm.is_task_configured("learner") and not has_fallback:
                raise RuntimeError(
                    "当前未配置 learner 后台对话模型；请切换到 Antigravity 队列模式或先在模型管理中配置 learner"
                )
            all_candidates: List[Dict[str, str]] = []
            errors: List[str] = []
            for idx, chunk in enumerate(chunks):
                try:
                    extracted = await self._extract_text_chunk_via_api(clean_kind, chunk, use_quota_fallback=True)
                    all_candidates.extend(extracted)
                except Exception as exc:
                    errors.append(f"第 {idx + 1} 段失败: {exc}")
            deduped = self._merge_candidates(clean_kind, [], all_candidates)
            status = "READY" if (deduped or not errors) else "FAILED"
            rec = TextLearningJobRecord(
                job_id=job_id,
                kind=clean_kind,
                mode="api",
                status=status,
                chunks_total=len(chunks),
                chunks_done=len(chunks),
                candidates_json=json.dumps(deduped, ensure_ascii=False),
                error_message="; ".join(errors),
                created_at=now,
                updated_at=time.time(),
            )
            await asyncio.to_thread(self._save_text_job_sync, rec)
            return self._serialize_text_job(rec)

        # Default: queue mode -> Antigravity Worker claims `text_learn` tasks
        rec = TextLearningJobRecord(
            job_id=job_id,
            kind=clean_kind,
            mode="queue",
            status="PENDING",
            chunks_total=len(chunks),
            chunks_done=0,
            candidates_json="[]",
            error_message="",
            created_at=now,
            updated_at=now,
        )
        await asyncio.to_thread(self._save_text_job_sync, rec)
        for idx, chunk in enumerate(chunks):
            await asyncio.to_thread(
                self._enqueue_task_sync,
                task_type="text_learn",
                session_id="",
                dedup_key=f"text_learn:{job_id}:{idx}",
                payload={
                    "job_id": job_id,
                    "kind": clean_kind,
                    "chunk_index": idx,
                    "chunks_total": len(chunks),
                    "text": chunk,
                },
            )
        return self._serialize_text_job(rec)

    async def _extract_text_chunk_via_api(
        self,
        kind: str,
        chunk: str,
        *,
        task_name: str = "learner",
        use_quota_fallback: bool = False,
        pool: CodexPool | None = None,
    ) -> List[Dict[str, str]]:
        if kind == "expression":
            prompt = (
                "请从以下文本中提取值得学习的口语表达风格，返回 JSON 对象："
                '{"candidates":[{"title":"适用语境 situation","description":"说话风格 style","evidence":"原文依据"}]}。'
                "宁缺毋滥，最多 20 条。"
            )
        else:
            prompt = (
                "请从以下文本中提取黑话、梗或专有词条及其含义，返回 JSON 对象："
                '{"candidates":[{"title":"词条 content","description":"释义 meaning","evidence":"原文依据"}]}。'
                "宁缺毋滥，最多 20 条。"
            )
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": chunk}]
        if use_quota_fallback:
            raw, _exec_label = await self._quota_fallback.chat_completion_with_fallback(
                self._llm,
                task_name,
                messages,
                temperature=0.2,
                max_tokens=2048,
            )
        else:
            raw = await (pool or self._llm).chat_completion(
                task_name,
                messages,
                temperature=0.2,
                max_tokens=2048,
            )
        parsed = self._parse_json_object(raw)
        return self._normalize_candidates(parsed.get("candidates") or [])

    @staticmethod
    def _parse_json_object(raw: str) -> Dict[str, Any]:
        cleaned = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.DOTALL | re.IGNORECASE).strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            cleaned = "\n".join(lines[1:-1] if len(lines) >= 3 and lines[-1].strip().startswith("```") else lines[1:]).strip()
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        candidate = cleaned[start : end + 1] if (start >= 0 and end > start) else cleaned
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        repaired = json_repair.loads(candidate)
        if isinstance(repaired, dict):
            return repaired
        raise ValueError("模型响应未能解析为合法 JSON 对象")

    @staticmethod
    def _normalize_candidates(raw_items: Any) -> List[Dict[str, str]]:
        if not isinstance(raw_items, list):
            return []
        out: List[Dict[str, str]] = []
        for item in raw_items[:30]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("situation") or item.get("content") or "").strip()[:200]
            desc = str(item.get("description") or item.get("style") or item.get("meaning") or "").strip()[:500]
            ev = str(item.get("evidence") or "").strip()[:300]
            if title and desc:
                out.append({"title": title, "description": desc, "evidence": ev})
        return out

    @staticmethod
    def _merge_candidates(
        kind: str, existing: List[Dict[str, str]], incoming: List[Dict[str, str]]
    ) -> List[Dict[str, str]]:
        merged = list(existing)
        seen = {
            (c["title"].lower() if kind == "jargon" else f"{c['title'].lower()}||{c['description'].lower()}")
            for c in merged
        }
        for c in incoming:
            key = c["title"].lower() if kind == "jargon" else f"{c['title'].lower()}||{c['description'].lower()}"
            if key not in seen:
                seen.add(key)
                merged.append(c)
        return merged

    def _save_text_job_sync(self, rec: TextLearningJobRecord) -> None:
        with self._db.session() as session:
            session.add(rec)

    def _append_text_learning_candidates_sync(self, job_id: str, raw_candidates: Any) -> Dict[str, Any]:
        normalized = self._normalize_candidates(raw_candidates)
        with self._db.session() as session:
            job = session.get(TextLearningJobRecord, job_id)
            if job is None:
                raise ValueError(f"文本学习任务 {job_id!r} 不存在")
            existing = json.loads(job.candidates_json or "[]")
            merged = self._merge_candidates(job.kind, existing, normalized)
            job.candidates_json = json.dumps(merged, ensure_ascii=False)
            job.chunks_done = min(job.chunks_total, job.chunks_done + 1)
            job.status = "READY" if job.chunks_done >= job.chunks_total else "PROCESSING"
            job.updated_at = time.time()
            session.add(job)
            return {
                "job_id": job_id,
                "chunks_done": job.chunks_done,
                "chunks_total": job.chunks_total,
                "candidates_count": len(merged),
                "status": job.status,
            }

    @staticmethod
    def _serialize_text_job(r: TextLearningJobRecord) -> Dict[str, Any]:
        return {
            "job_id": r.job_id,
            "kind": r.kind,
            "mode": r.mode,
            "status": r.status,
            "chunks_total": r.chunks_total,
            "chunks_done": r.chunks_done,
            "candidates": json.loads(r.candidates_json or "[]"),
            "error_message": r.error_message,
            "created_at": r.created_at,
            "updated_at": r.updated_at,
        }

    def list_text_learning_jobs_sync(self, *, limit: int = 20) -> List[Dict[str, Any]]:
        with self._db.session(auto_commit=False) as session:
            stmt = (
                select(TextLearningJobRecord)
                .order_by(TextLearningJobRecord.updated_at.desc())  # type: ignore[union-attr]
                .limit(max(1, min(limit, 100)))
            )
            return [self._serialize_text_job(r) for r in session.exec(stmt).all()]

    def get_text_learning_job_sync(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._db.session(auto_commit=False) as session:
            rec = session.get(TextLearningJobRecord, job_id)
            return self._serialize_text_job(rec) if rec is not None else None

    def import_text_learning_candidates_sync(
        self,
        *,
        job_id: str,
        candidates: List[Dict[str, Any]],
        session_ids: Optional[List[str]] = None,
        is_global: bool = False,
    ) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            job = session.get(TextLearningJobRecord, job_id)
            if job is None:
                raise ValueError(f"文本学习任务 {job_id!r} 不存在")
            kind = job.kind
        if kind == "expression":
            res = self.import_expressions_sync(expressions=candidates, session_ids=session_ids, is_global=is_global)
        else:
            res = self.import_jargons_sync(jargons=candidates, session_ids=session_ids, is_global=is_global)
        with self._db.session() as session:
            job = session.get(TextLearningJobRecord, job_id)
            if job is not None:
                job.status = "IMPORTED"
                job.updated_at = time.time()
                session.add(job)
        return {"ok": True, "kind": kind, **res}

    def delete_text_learning_job_sync(self, job_id: str) -> bool:
        with self._db.session() as session:
            rec = session.get(TextLearningJobRecord, job_id)
            if rec is None:
                return False
            session.delete(rec)
            return True

    @staticmethod
    def _session_name_map(session: Any, session_ids: set[str]) -> Dict[str, str]:
        if not session_ids:
            return {}
        stmt = select(ChatSessionRecord).where(ChatSessionRecord.session_id.in_(session_ids))  # type: ignore[union-attr]
        return {c.session_id: c.display_name or c.session_id for c in session.exec(stmt).all()}
