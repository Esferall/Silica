"""MaiBot-aligned A_Memorix WebUI Admin facade (query, profiles, images, timeline, bundles, 2-phase erase, runtime)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlmodel import select

import asyncio
import base64
import json
import os
import re
import time

from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import ChatSessionRecord, PersonRecord
from maibot_mcp.memory.a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from maibot_mcp.memory.service import (
    MemoryService,
    _extract_snapshot_primary_name,
    _is_valid_person_scope_id,
)

logger = get_logger("memory.admin")

VALID_RECORD_TYPES = ("paragraph", "entity", "relation", "episode", "fact")
_INTERNAL_FACT_KEY_PREFIXES = ("statement:",)


def _readable_fact_key(fact_key: Any) -> str:
    token = str(fact_key or "").strip()
    if not token:
        return ""
    lowered = token.lower()
    if any(lowered.startswith(prefix) for prefix in _INTERNAL_FACT_KEY_PREFIXES):
        return ""
    return token


def _parse_json_obj(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return dict(parsed) if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _parse_json_list(raw: Any) -> List[Any]:
    if isinstance(raw, list):
        return list(raw)
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        return list(parsed) if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _like_escape(keyword: str) -> str:
    escaped = keyword.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _extract_chat_id(source: str, meta: Dict[str, Any]) -> str:
    for key in ("chat_id", "session_id", "stream_id"):
        val = str(meta.get(key) or "").strip()
        if val:
            return val
    src = str(source or "").strip()
    if src.startswith("qq:group:") or src.startswith("qq:private:"):
        return src
    m = re.search(r"(qq:(?:group|private):[A-Za-z0-9_-]+)", src)
    if m:
        return m.group(1)
    return ""


class MemoryAdminFacade:
    """High-level WebUI Admin service wrapping vendored A_Memorix SDKMemoryKernel."""

    def __init__(self, *, memory_service: MemoryService, db: DatabaseManager) -> None:
        self._memory = memory_service
        self._db = db

    def _require_kernel(self) -> SDKMemoryKernel:
        kernel = self._memory.kernel
        if kernel is None:
            raise RuntimeError("A_Memorix 长期记忆内核尚未就绪或未启用")
        return kernel

    def _chat_name_map_sync(self) -> Dict[str, str]:
        with self._db.session(auto_commit=False) as session:
            rows = list(session.exec(select(ChatSessionRecord)).all())
        return {r.session_id: (r.display_name or r.session_id) for r in rows}

    def _person_map_sync(self) -> Dict[str, Dict[str, str]]:
        with self._db.session(auto_commit=False) as session:
            rows = list(session.exec(select(PersonRecord)).all())
        return {
            r.person_id: {
                "person_id": r.person_id,
                "user_id": r.user_id,
                "nickname": r.nickname or r.user_id,
                "cardname": r.cardname or "",
                "profile_summary": r.profile_summary or "",
            }
            for r in rows
        }

    # ------------------------------------------------------------------
    # 1. Records Search & Right-Drawer Context Detail
    # ------------------------------------------------------------------

    def search_records_sync(
        self,
        *,
        query: str = "",
        record_types: Sequence[str] = (),
        chat_id: str = "",
        include_inactive: bool = False,
        limit: int = 60,
    ) -> Dict[str, Any]:
        kernel = self._require_kernel()
        ms = kernel.metadata_store
        if ms is None:
            raise RuntimeError("A_Memorix metadata_store 未初始化")

        selected = [t for t in record_types if t in VALID_RECORD_TYPES]
        if not selected:
            selected = list(VALID_RECORD_TYPES)
        keyword = query.strip()
        pattern = _like_escape(keyword)
        bounded = max(1, min(int(limit), 200))
        chat_filter = chat_id.strip()
        chat_names = self._chat_name_map_sync()
        items: List[Dict[str, Any]] = []
        counts_by_type: Dict[str, int] = {t: 0 for t in VALID_RECORD_TYPES}

        if "paragraph" in selected:
            rows = ms.query(
                """
                SELECT hash, content, source, knowledge_type, word_count, created_at, updated_at, metadata, is_deleted
                FROM paragraphs
                WHERE (? = 1 OR COALESCE(is_deleted, 0) = 0)
                  AND (? = '' OR LOWER(COALESCE(content, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(hash, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(source, '')) LIKE ? ESCAPE '\\')
                ORDER BY COALESCE(updated_at, created_at, 0) DESC
                LIMIT ?
                """,
                (int(include_inactive), keyword, pattern, pattern, pattern, bounded * 2 if chat_filter else bounded),
            )
            for row in rows:
                meta = _parse_json_obj(row.get("metadata"))
                source = str(row.get("source") or "")
                cid = _extract_chat_id(source, meta)
                if chat_filter and cid != chat_filter and chat_filter not in source:
                    continue
                content = str(row.get("content") or "")
                items.append(
                    {
                        "record_type": "paragraph",
                        "record_id": str(row.get("hash") or ""),
                        "title": content[:60] + ("…" if len(content) > 60 else ""),
                        "summary": content[:260],
                        "content": content,
                        "source": source,
                        "chat_id": cid,
                        "chat_name": chat_names.get(cid, cid or "全局"),
                        "knowledge_type": str(row.get("knowledge_type") or "paragraph"),
                        "created_at": float(row.get("created_at") or 0.0),
                        "updated_at": float(row.get("updated_at") or row.get("created_at") or 0.0),
                        "is_deleted": bool(row.get("is_deleted", 0)),
                        "metadata": meta,
                    }
                )
                counts_by_type["paragraph"] += 1
                if counts_by_type["paragraph"] >= bounded:
                    break

        if "entity" in selected and not chat_filter:
            rows = ms.query(
                """
                SELECT e.hash, e.name, e.appearance_count, e.created_at, e.metadata, e.is_deleted
                FROM entities e
                WHERE (? = 1 OR COALESCE(e.is_deleted, 0) = 0)
                  AND (? = '' OR LOWER(COALESCE(e.name, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(e.hash, '')) LIKE ? ESCAPE '\\')
                ORDER BY COALESCE(e.appearance_count, 0) DESC, COALESCE(e.created_at, 0) DESC
                LIMIT ?
                """,
                (int(include_inactive), keyword, pattern, pattern, bounded),
            )
            for row in rows:
                name = str(row.get("name") or "")
                items.append(
                    {
                        "record_type": "entity",
                        "record_id": str(row.get("hash") or ""),
                        "title": name,
                        "summary": f"出现次数：{int(row.get('appearance_count') or 0)}",
                        "content": name,
                        "source": "",
                        "chat_id": "",
                        "chat_name": "知识图谱实体",
                        "knowledge_type": "entity",
                        "created_at": float(row.get("created_at") or 0.0),
                        "updated_at": float(row.get("created_at") or 0.0),
                        "is_deleted": bool(row.get("is_deleted", 0)),
                        "metadata": _parse_json_obj(row.get("metadata")),
                        "extra": {"appearance_count": int(row.get("appearance_count") or 0)},
                    }
                )
                counts_by_type["entity"] += 1

        if "relation" in selected:
            rows = ms.query(
                """
                SELECT r.hash, r.subject, r.predicate, r.object, r.confidence, r.created_at,
                       r.source_paragraph, r.metadata, r.is_inactive, r.retention_strength,
                       p.source AS paragraph_source
                FROM relations r
                LEFT JOIN paragraphs p ON p.hash = r.source_paragraph
                WHERE (? = 1 OR COALESCE(r.is_inactive, 0) = 0)
                  AND (? = '' OR LOWER(COALESCE(r.subject, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(r.predicate, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(r.object, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(r.hash, '')) LIKE ? ESCAPE '\\')
                ORDER BY COALESCE(r.created_at, 0) DESC
                LIMIT ?
                """,
                (int(include_inactive), keyword, pattern, pattern, pattern, pattern, bounded * 2 if chat_filter else bounded),
            )
            for row in rows:
                meta = _parse_json_obj(row.get("metadata"))
                source = str(row.get("paragraph_source") or "")
                cid = _extract_chat_id(source, meta)
                if chat_filter and cid != chat_filter and chat_filter not in source:
                    continue
                triple = f"{row.get('subject') or ''} — {row.get('predicate') or ''} → {row.get('object') or ''}"
                items.append(
                    {
                        "record_type": "relation",
                        "record_id": str(row.get("hash") or ""),
                        "title": triple,
                        "summary": f"置信度 {float(row.get('confidence') or 0.0):.2f} · 保持强度 {float(row.get('retention_strength') or 1.0):.2f}",
                        "content": triple,
                        "source": source,
                        "chat_id": cid,
                        "chat_name": chat_names.get(cid, cid or "关系三元组"),
                        "knowledge_type": "relation",
                        "created_at": float(row.get("created_at") or 0.0),
                        "updated_at": float(row.get("created_at") or 0.0),
                        "is_deleted": bool(row.get("is_inactive", 0)),
                        "metadata": meta,
                        "extra": {
                            "subject": str(row.get("subject") or ""),
                            "predicate": str(row.get("predicate") or ""),
                            "object": str(row.get("object") or ""),
                            "confidence": float(row.get("confidence") or 0.0),
                            "retention_strength": float(row.get("retention_strength") or 1.0),
                            "source_paragraph": str(row.get("source_paragraph") or ""),
                        },
                    }
                )
                counts_by_type["relation"] += 1
                if counts_by_type["relation"] >= bounded:
                    break

        if "episode" in selected:
            rows = ms.query(
                """
                SELECT episode_id, source, title, summary, event_time_start, event_time_end,
                       participants_json, keywords_json, paragraph_count, created_at, updated_at
                FROM episodes
                WHERE (? = '' OR LOWER(COALESCE(title, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(summary, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(source, '')) LIKE ? ESCAPE '\\')
                ORDER BY COALESCE(event_time_end, updated_at, created_at, 0) DESC
                LIMIT ?
                """,
                (keyword, pattern, pattern, pattern, bounded * 2 if chat_filter else bounded),
            )
            for row in rows:
                source = str(row.get("source") or "")
                cid = _extract_chat_id(source, {})
                if chat_filter and cid != chat_filter and chat_filter not in source:
                    continue
                items.append(
                    {
                        "record_type": "episode",
                        "record_id": str(row.get("episode_id") or ""),
                        "title": str(row.get("title") or "未命名情景"),
                        "summary": str(row.get("summary") or "")[:260],
                        "content": str(row.get("summary") or ""),
                        "source": source,
                        "chat_id": cid,
                        "chat_name": chat_names.get(cid, cid or "情景记忆"),
                        "knowledge_type": "episode",
                        "created_at": float(row.get("created_at") or 0.0),
                        "updated_at": float(row.get("updated_at") or row.get("created_at") or 0.0),
                        "is_deleted": False,
                        "metadata": {
                            "participants": _parse_json_list(row.get("participants_json")),
                            "keywords": _parse_json_list(row.get("keywords_json")),
                            "paragraph_count": int(row.get("paragraph_count") or 0),
                            "event_time_start": row.get("event_time_start"),
                            "event_time_end": row.get("event_time_end"),
                        },
                    }
                )
                counts_by_type["episode"] += 1
                if counts_by_type["episode"] >= bounded:
                    break

        if "fact" in selected:
            rows = ms.query(
                """
                SELECT claim_id, scope_type, scope_id, fact_key, value_text, polarity, cardinality,
                       stability, profile_section, authority, status, confidence, created_at, updated_at
                FROM fact_claims
                WHERE (? = 1 OR status = 'active')
                  AND (? = '' OR LOWER(COALESCE(fact_key, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(value_text, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(scope_id, '')) LIKE ? ESCAPE '\\')
                ORDER BY COALESCE(updated_at, created_at, 0) DESC
                LIMIT ?
                """,
                (int(include_inactive), keyword, pattern, pattern, pattern, bounded),
            )
            for row in rows:
                scope_id = str(row.get("scope_id") or "")
                if chat_filter and chat_filter != scope_id:
                    continue
                fkey = str(row.get("fact_key") or "")
                readable_key = _readable_fact_key(fkey)
                vtext = str(row.get("value_text") or "")
                status = str(row.get("status") or "active")
                fact_title = (
                    f"[{row.get('scope_type')}:{scope_id}] {readable_key}"
                    if readable_key
                    else (vtext[:64] or f"[{row.get('scope_type')}:{scope_id}] 事实")
                )
                items.append(
                    {
                        "record_type": "fact",
                        "record_id": str(row.get("claim_id") or ""),
                        "title": fact_title,
                        "summary": vtext,
                        "content": vtext,
                        "source": f"{row.get('scope_type')}:{scope_id}",
                        "chat_id": scope_id if row.get("scope_type") == "chat" else "",
                        "chat_name": chat_names.get(scope_id, scope_id),
                        "knowledge_type": str(row.get("profile_section") or "fact"),
                        "created_at": float(row.get("created_at") or 0.0),
                        "updated_at": float(row.get("updated_at") or row.get("created_at") or 0.0),
                        "is_deleted": status != "active",
                        "metadata": {
                            "scope_type": row.get("scope_type"),
                            "scope_id": scope_id,
                            "fact_key": fkey,
                            "polarity": row.get("polarity"),
                            "stability": row.get("stability"),
                            "authority": row.get("authority"),
                            "status": status,
                            "confidence": float(row.get("confidence") or 1.0),
                        },
                    }
                )
                counts_by_type["fact"] += 1

        items.sort(key=lambda it: float(it.get("updated_at") or it.get("created_at") or 0.0), reverse=True)
        return {
            "ok": True,
            "items": items[: bounded * 2],
            "total": len(items),
            "counts_by_type": counts_by_type,
        }

    def get_record_detail_sync(self, record_type: str, record_id: str, limit: int = 30) -> Dict[str, Any]:
        kernel = self._require_kernel()
        ms = kernel.metadata_store
        if ms is None:
            raise RuntimeError("A_Memorix metadata_store 未初始化")

        rtype = record_type.strip().lower()
        rid = record_id.strip()
        if rtype not in VALID_RECORD_TYPES:
            raise ValueError(f"不支持的记录类型: {record_type}")

        chat_names = self._chat_name_map_sync()
        record: Optional[Dict[str, Any]] = None
        related_paragraph_hashes: List[str] = []

        if rtype == "paragraph":
            row = ms.get_paragraph(rid)
            if row is not None:
                meta = _parse_json_obj(row.get("metadata"))
                source = str(row.get("source") or "")
                cid = _extract_chat_id(source, meta)
                record = {
                    "record_type": "paragraph",
                    "record_id": rid,
                    "title": str(row.get("content") or "")[:64],
                    "content": str(row.get("content") or ""),
                    "source": source,
                    "chat_id": cid,
                    "chat_name": chat_names.get(cid, cid or "全局"),
                    "knowledge_type": str(row.get("knowledge_type") or "paragraph"),
                    "created_at": float(row.get("created_at") or 0.0),
                    "updated_at": float(row.get("updated_at") or row.get("created_at") or 0.0),
                    "is_deleted": bool(row.get("is_deleted", 0)),
                    "metadata": meta,
                }
                related_paragraph_hashes = [rid]

        elif rtype == "entity":
            rows = ms.query("SELECT * FROM entities WHERE hash = ?", (rid,))
            if rows:
                row = rows[0]
                record = {
                    "record_type": "entity",
                    "record_id": rid,
                    "title": str(row.get("name") or ""),
                    "content": str(row.get("name") or ""),
                    "source": "",
                    "chat_id": "",
                    "chat_name": "知识图谱实体",
                    "knowledge_type": "entity",
                    "created_at": float(row.get("created_at") or 0.0),
                    "updated_at": float(row.get("created_at") or 0.0),
                    "is_deleted": bool(row.get("is_deleted", 0)),
                    "metadata": _parse_json_obj(row.get("metadata")),
                    "extra": {"appearance_count": int(row.get("appearance_count") or 0)},
                }
                p_rows = ms.query(
                    "SELECT paragraph_hash FROM paragraph_entities WHERE entity_hash = ? LIMIT ?",
                    (rid, limit),
                )
                related_paragraph_hashes = [str(r["paragraph_hash"]) for r in p_rows if r.get("paragraph_hash")]

        elif rtype == "relation":
            row = ms.get_relation(rid)
            if row is not None:
                triple = f"{row.get('subject') or ''} — {row.get('predicate') or ''} → {row.get('object') or ''}"
                record = {
                    "record_type": "relation",
                    "record_id": rid,
                    "title": triple,
                    "content": triple,
                    "source": str(row.get("source_paragraph") or ""),
                    "chat_id": "",
                    "chat_name": "关系三元组",
                    "knowledge_type": "relation",
                    "created_at": float(row.get("created_at") or 0.0),
                    "updated_at": float(row.get("created_at") or 0.0),
                    "is_deleted": bool(row.get("is_inactive", 0)),
                    "metadata": _parse_json_obj(row.get("metadata")),
                    "extra": {
                        "subject": str(row.get("subject") or ""),
                        "predicate": str(row.get("predicate") or ""),
                        "object": str(row.get("object") or ""),
                        "confidence": float(row.get("confidence") or 0.0),
                        "retention_strength": float(row.get("retention_strength") or 1.0),
                    },
                }
                p_rows = ms.query(
                    "SELECT paragraph_hash FROM paragraph_relations WHERE relation_hash = ? LIMIT ?",
                    (rid, limit),
                )
                related_paragraph_hashes = [str(r["paragraph_hash"]) for r in p_rows if r.get("paragraph_hash")]
                if row.get("source_paragraph") and str(row["source_paragraph"]) not in related_paragraph_hashes:
                    related_paragraph_hashes.insert(0, str(row["source_paragraph"]))

        elif rtype == "episode":
            rows = ms.query("SELECT * FROM episodes WHERE episode_id = ?", (rid,))
            if rows:
                row = rows[0]
                source = str(row.get("source") or "")
                cid = _extract_chat_id(source, {})
                record = {
                    "record_type": "episode",
                    "record_id": rid,
                    "title": str(row.get("title") or "未命名情景"),
                    "content": str(row.get("summary") or ""),
                    "source": source,
                    "chat_id": cid,
                    "chat_name": chat_names.get(cid, cid or "情景记忆"),
                    "knowledge_type": "episode",
                    "created_at": float(row.get("created_at") or 0.0),
                    "updated_at": float(row.get("updated_at") or row.get("created_at") or 0.0),
                    "is_deleted": False,
                    "metadata": {
                        "participants": _parse_json_list(row.get("participants_json")),
                        "keywords": _parse_json_list(row.get("keywords_json")),
                        "event_time_start": row.get("event_time_start"),
                        "event_time_end": row.get("event_time_end"),
                    },
                }
                p_rows = ms.query(
                    "SELECT paragraph_hash FROM episode_paragraphs WHERE episode_id = ? LIMIT ?",
                    (rid, limit),
                )
                related_paragraph_hashes = [str(r["paragraph_hash"]) for r in p_rows if r.get("paragraph_hash")]

        elif rtype == "fact":
            claim = ms.get_fact_claim(rid)
            if claim is not None:
                scope_id = str(claim.get("scope_id") or "")
                readable_key = _readable_fact_key(claim.get("fact_key"))
                vtext = str(claim.get("value_text") or "")
                fact_title = (
                    f"[{claim.get('scope_type')}:{scope_id}] {readable_key}"
                    if readable_key
                    else (vtext[:64] or f"[{claim.get('scope_type')}:{scope_id}] 事实")
                )
                record = {
                    "record_type": "fact",
                    "record_id": rid,
                    "title": fact_title,
                    "content": vtext,
                    "source": f"{claim.get('scope_type')}:{scope_id}",
                    "chat_id": scope_id if claim.get("scope_type") == "chat" else "",
                    "chat_name": chat_names.get(scope_id, scope_id),
                    "knowledge_type": str(claim.get("profile_section") or "fact"),
                    "created_at": float(claim.get("created_at") or 0.0),
                    "updated_at": float(claim.get("updated_at") or claim.get("created_at") or 0.0),
                    "is_deleted": str(claim.get("status") or "active") != "active",
                    "metadata": dict(claim),
                }

        if record is None:
            raise LookupError(f"未找到 {rtype} 记录: {rid}")

        paragraphs: List[Dict[str, Any]] = []
        entities: List[Dict[str, Any]] = []
        relations: List[Dict[str, Any]] = []
        if related_paragraph_hashes:
            placeholders = ",".join("?" for _ in related_paragraph_hashes)
            p_rows = ms.query(
                f"SELECT hash, content, source, knowledge_type, created_at, is_deleted FROM paragraphs WHERE hash IN ({placeholders}) LIMIT ?",
                (*related_paragraph_hashes, limit),
            )
            paragraphs = [
                {
                    "record_type": "paragraph",
                    "record_id": str(r.get("hash") or ""),
                    "content": str(r.get("content") or ""),
                    "source": str(r.get("source") or ""),
                    "knowledge_type": str(r.get("knowledge_type") or "paragraph"),
                    "created_at": float(r.get("created_at") or 0.0),
                    "is_deleted": bool(r.get("is_deleted", 0)),
                }
                for r in p_rows
            ]
            e_rows = ms.query(
                f"""
                SELECT DISTINCT e.hash, e.name, e.appearance_count
                FROM paragraph_entities pe
                JOIN entities e ON e.hash = pe.entity_hash
                WHERE pe.paragraph_hash IN ({placeholders}) AND COALESCE(e.is_deleted, 0) = 0
                LIMIT ?
                """,
                (*related_paragraph_hashes, limit),
            )
            entities = [
                {
                    "record_type": "entity",
                    "record_id": str(r.get("hash") or ""),
                    "name": str(r.get("name") or ""),
                    "appearance_count": int(r.get("appearance_count") or 0),
                }
                for r in e_rows
            ]
            r_rows = ms.query(
                f"""
                SELECT DISTINCT r.hash, r.subject, r.predicate, r.object, r.confidence, r.is_inactive
                FROM paragraph_relations pr
                JOIN relations r ON r.hash = pr.relation_hash
                WHERE pr.paragraph_hash IN ({placeholders})
                LIMIT ?
                """,
                (*related_paragraph_hashes, limit),
            )
            relations = [
                {
                    "record_type": "relation",
                    "record_id": str(r.get("hash") or ""),
                    "subject": str(r.get("subject") or ""),
                    "predicate": str(r.get("predicate") or ""),
                    "object": str(r.get("object") or ""),
                    "confidence": float(r.get("confidence") or 0.0),
                    "is_inactive": bool(r.get("is_inactive", 0)),
                }
                for r in r_rows
            ]

        return {
            "ok": True,
            "record": record,
            "related": {
                "paragraphs": paragraphs,
                "entities": entities,
                "relations": relations,
            },
        }

    # ------------------------------------------------------------------
    # 2. Person Profiles & Structured Facts
    # ------------------------------------------------------------------

    async def list_profiles(self, *, query: str = "", limit: int = 80) -> Dict[str, Any]:
        kernel = self._require_kernel()
        local_people = await asyncio.to_thread(self._person_map_sync)
        primary_owners: Dict[str, set[str]] = {}
        for lpid, linfo in local_people.items():
            lnick = linfo["nickname"].strip()
            if lnick and lnick != linfo["user_id"]:
                primary_owners.setdefault(lnick, set()).add(lpid)

        raw = await kernel.memory_profile_admin(action="list", limit=max(1, min(limit, 300)))
        items_by_pid: Dict[str, Dict[str, Any]] = {}

        for row in raw.get("items") or raw.get("profiles") or []:
            if not isinstance(row, dict):
                continue
            pid = str(row.get("person_id") or "").strip()
            if not _is_valid_person_scope_id(pid):
                continue
            local = local_people.get(pid, {})
            summary = str(row.get("profile_text") or row.get("summary") or local.get("profile_summary") or "")
            uid = local.get("user_id", "")
            nick = local.get("nickname", "")
            raw_card = local.get("cardname", "").strip()
            safe_card = raw_card if (raw_card and not (raw_card in primary_owners and pid not in primary_owners[raw_card])) else ""
            snap_main = _extract_snapshot_primary_name(summary, pid)
            row_name = str(row.get("person_name") or "").strip()
            non_num_nick = nick if (nick and nick != uid) else ""
            non_num_snap = snap_main if (snap_main and snap_main != uid) else ""
            name = str(row_name or safe_card or non_num_nick or non_num_snap or nick or snap_main or pid)
            items_by_pid[pid] = {
                "person_id": pid,
                "person_name": name,
                "nickname": nick or snap_main or name,
                "cardname": safe_card,
                "summary": summary,
                "updated_at": float(row.get("updated_at") or 0.0),
                "has_manual_override": bool(row.get("has_manual_override", False)),
                "profile_source": str(row.get("profile_source") or "auto_snapshot"),
            }

        for pid, info in local_people.items():
            if not _is_valid_person_scope_id(pid):
                continue
            if pid not in items_by_pid and info["profile_summary"]:
                raw_card = info["cardname"].strip()
                safe_card = raw_card if (raw_card and not (raw_card in primary_owners and pid not in primary_owners[raw_card])) else ""
                items_by_pid[pid] = {
                    "person_id": pid,
                    "person_name": safe_card or info["nickname"] or pid,
                    "nickname": info["nickname"],
                    "cardname": safe_card,
                    "summary": info["profile_summary"],
                    "updated_at": 0.0,
                    "has_manual_override": False,
                    "profile_source": "local_facts",
                }

        if kernel.metadata_store is not None:
            pending = await asyncio.to_thread(
                kernel.metadata_store.query,
                """SELECT c.scope_id, MAX(c.updated_at) AS updated_at FROM fact_claims c
                   WHERE c.scope_type='person' AND c.status='active' AND c.stability='uncertain'
                     AND c.authority='summary_derived' AND c.profile_section='uncertain_notes'
                     AND (c.valid_from IS NULL OR c.valid_from<=unixepoch())
                     AND (c.valid_to IS NULL OR c.valid_to>unixepoch())
                   GROUP BY c.scope_id ORDER BY updated_at DESC LIMIT ?""", (max(1, min(limit, 300)),),
            )
            for row in pending:
                pid = row["scope_id"]
                if pid not in items_by_pid and _is_valid_person_scope_id(pid):
                    nick = local_people.get(pid, {}).get("nickname") or pid
                    items_by_pid[pid] = {
                        "person_id": pid, "person_name": nick, "nickname": nick, "cardname": "",
                        "summary": "存在未确认信息，请在详情核对来源", "updated_at": row["updated_at"],
                        "has_manual_override": False, "profile_source": "uncertain_notes",
                    }

        kw = query.strip().lower()
        filtered = [
            item
            for item in items_by_pid.values()
            if not kw
            or kw in item["person_id"].lower()
            or kw in item["person_name"].lower()
            or kw in item["nickname"].lower()
            or kw in item["summary"].lower()
        ]
        filtered.sort(key=lambda x: (x["updated_at"], len(x["summary"])), reverse=True)
        return {"ok": True, "items": filtered[:limit], "total": len(filtered)}

    async def get_profile_detail(self, person_id: str, *, force_refresh: bool = False) -> Dict[str, Any]:
        kernel = self._require_kernel()
        pid = person_id.strip()
        if force_refresh:
            await kernel.refresh_person_profile(person_id=pid)
        prof = await self._memory.get_person_profile(pid)
        facts_res = await kernel.memory_fact_admin(
            action="list",
            scope_type="person",
            scope_id=pid,
            statuses=["active", "retracted"],
            limit=100,
        )
        if kernel.metadata_store is not None and not prof.get("has_manual_override"):
            pending = await asyncio.to_thread(kernel.metadata_store.list_uncertain_person_fact_claims, pid, limit=12)
            if pending:
                texts = list(dict.fromkeys(c["value_text"] for c in pending))
                prof["summary"] = (str(prof.get("summary") or "") + "\n\n## 不确定信息（未确认，请核对来源）\n- "
                                   + "\n- ".join(texts)).strip()
        return {
            "ok": True,
            "profile": prof,
            "facts": facts_res.get("items") or [],
        }

    async def list_facts(
        self,
        *,
        scope_type: str = "person",
        scope_id: str = "",
        statuses: Sequence[str] = ("active",),
        limit: int = 200,
    ) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_fact_admin(
            action="list",
            scope_type=scope_type,
            scope_id=scope_id,
            statuses=list(statuses),
            limit=limit,
        )

    async def create_fact(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_fact_admin(action="create", **payload)

    async def update_fact(self, claim_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_fact_admin(action="update", claim_id=claim_id, **payload)

    async def change_fact_status(self, action: str, claim_id: str, reason: str = "") -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_fact_admin(action=action, claim_id=claim_id, reason=reason)

    # ------------------------------------------------------------------
    # 3. Image Memory Admin
    # ------------------------------------------------------------------

    async def image_status(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        if kernel.image_memory_runtime is None:
            return {"success": True, "status": "disabled", "enabled": False, "message": "图片记忆未启用或未配置图片向量模型"}
        return await kernel.image_memory(action="status")

    async def list_images(self, *, chat_id: str = "", limit: int = 48, offset: int = 0) -> Dict[str, Any]:
        kernel = self._require_kernel()
        if kernel.image_memory_runtime is None:
            return {"success": True, "enabled": False, "items": [], "status": "disabled"}
        raw = await kernel.image_memory(action="list", chat_id=chat_id, limit=limit, offset=offset)
        chat_names = await asyncio.to_thread(self._chat_name_map_sync)
        for item in raw.get("items") or []:
            if isinstance(item, dict):
                cid = str(item.get("chat_id") or "")
                item["chat_name"] = chat_names.get(cid, cid or "未知会话")
        return raw

    async def list_image_chats(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        if kernel.image_memory_runtime is None:
            return {"success": True, "items": []}
        raw = await kernel.image_memory(action="list_chats")
        chat_names = await asyncio.to_thread(self._chat_name_map_sync)
        items = []
        for item in raw.get("items") or []:
            if isinstance(item, dict):
                cid = str(item.get("chat_id") or "")
                items.append({**item, "chat_name": chat_names.get(cid, cid or "未归属会话")})
        return {"success": True, "items": items}

    async def get_image_detail(self, asset_id: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        if kernel.image_memory_runtime is None:
            raise RuntimeError("图片记忆未启用")
        raw = await kernel.image_memory(action="get", asset_id=asset_id)
        chat_names = await asyncio.to_thread(self._chat_name_map_sync)
        for occ in raw.get("occurrences") or []:
            if isinstance(occ, dict):
                cid = str(occ.get("chat_id") or "")
                occ["chat_name"] = chat_names.get(cid, cid or "未知会话")
        return raw

    def resolve_image_content_sync(self, asset_id: str) -> Tuple[Path, str]:
        kernel = self._require_kernel()
        runtime = kernel.image_memory_runtime
        if runtime is None:
            raise RuntimeError("图片记忆未启用")
        asset = runtime.metadata_store.get_image_asset(asset_id)
        if asset is None or asset.get("status") != "active":
            raise LookupError("图片资产不存在")
        path = runtime.asset_store.path_for_read(str(asset["storage_key"]))
        return Path(path), str(asset.get("mime_type") or "image/jpeg")

    async def save_image_observation(
        self,
        *,
        occurrence_id: str,
        text: str,
        confirm_status: str = "confirmed",
    ) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.image_memory(
            action="observe",
            occurrence_id=occurrence_id,
            text=text.strip(),
            source_kind="manual",
            confirm_status=confirm_status,
        )

    async def search_similar_images(
        self,
        *,
        asset_id: str,
        candidate_limit: int = 8,
        similarity_threshold: Optional[float] = None,
    ) -> Dict[str, Any]:
        kernel = self._require_kernel()
        path, _ = await asyncio.to_thread(self.resolve_image_content_sync, asset_id)
        raw_bytes = await asyncio.to_thread(path.read_bytes)
        kwargs: Dict[str, Any] = {
            "action": "search",
            "image_bytes": raw_bytes,
            "candidate_limit": max(1, min(int(candidate_limit), 24)),
        }
        if similarity_threshold is not None:
            kwargs["similarity_threshold"] = float(similarity_threshold)
        return await kernel.image_memory(**kwargs)

    async def delete_image_occurrence(self, occurrence_id: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.image_memory(action="delete_occurrence", occurrence_id=occurrence_id)

    async def unlink_image_memory(self, link_id: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.image_memory(action="unlink", link_id=link_id)

    async def reindex_images(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.image_memory(action="process_jobs")

    async def retry_failed_image_jobs(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.image_memory(action="retry_failed_jobs")

    # ------------------------------------------------------------------
    # 4. Chronological Memory Timeline
    # ------------------------------------------------------------------

    def get_timeline_sync(
        self,
        *,
        chat_id: str = "",
        event_types: Sequence[str] = (),
        time_start: Optional[float] = None,
        time_end: Optional[float] = None,
        limit: int = 120,
    ) -> Dict[str, Any]:
        kernel = self._require_kernel()
        ms = kernel.metadata_store
        if ms is None:
            raise RuntimeError("A_Memorix metadata_store 未初始化")

        accepted = set(event_types) if event_types else {"paragraph", "episode", "fact", "profile", "delete"}
        bounded = max(1, min(int(limit), 400))
        cid_filter = chat_id.strip()
        chat_names = self._chat_name_map_sync()
        events: List[Dict[str, Any]] = []

        def _in_window(ts: float) -> bool:
            if time_start is not None and ts < time_start:
                return False
            if time_end is not None and ts > time_end:
                return False
            return True

        if "paragraph" in accepted:
            rows = ms.query(
                """
                SELECT hash, content, source, knowledge_type, created_at, updated_at, metadata
                FROM paragraphs
                WHERE COALESCE(is_deleted, 0) = 0
                ORDER BY COALESCE(updated_at, created_at, 0) DESC
                LIMIT ?
                """,
                (bounded * 2,),
            )
            for row in rows:
                meta = _parse_json_obj(row.get("metadata"))
                source = str(row.get("source") or "")
                cid = _extract_chat_id(source, meta)
                if cid_filter and cid != cid_filter and cid_filter not in source:
                    continue
                ts = float(row.get("updated_at") or row.get("created_at") or 0.0)
                if not _in_window(ts):
                    continue
                text = str(row.get("content") or "")
                ktype = str(row.get("knowledge_type") or "paragraph")
                events.append(
                    {
                        "event_id": f"p:{row['hash']}",
                        "event_type": "paragraph",
                        "record_type": "paragraph",
                        "record_id": str(row["hash"]),
                        "subtype": ktype,
                        "title": text[:60] + ("…" if len(text) > 60 else ""),
                        "summary": text[:240],
                        "chat_id": cid,
                        "chat_name": chat_names.get(cid, cid or "全局记忆"),
                        "source": source,
                        "timestamp": ts,
                    }
                )

        if "episode" in accepted:
            rows = ms.query(
                """
                SELECT episode_id, source, title, summary, event_time_end, created_at, updated_at
                FROM episodes
                ORDER BY COALESCE(event_time_end, updated_at, created_at, 0) DESC
                LIMIT ?
                """,
                (bounded,),
            )
            for row in rows:
                source = str(row.get("source") or "")
                cid = _extract_chat_id(source, {})
                if cid_filter and cid != cid_filter and cid_filter not in source:
                    continue
                ts = float(row.get("event_time_end") or row.get("updated_at") or row.get("created_at") or 0.0)
                if not _in_window(ts):
                    continue
                events.append(
                    {
                        "event_id": f"ep:{row['episode_id']}",
                        "event_type": "episode",
                        "record_type": "episode",
                        "record_id": str(row["episode_id"]),
                        "subtype": "episode",
                        "title": str(row.get("title") or "情景记忆"),
                        "summary": str(row.get("summary") or "")[:240],
                        "chat_id": cid,
                        "chat_name": chat_names.get(cid, cid or "情景记忆"),
                        "source": source,
                        "timestamp": ts,
                    }
                )

        if "fact" in accepted:
            rows = ms.query(
                """
                SELECT claim_id, scope_type, scope_id, fact_key, value_text, status, updated_at, created_at
                FROM fact_claims
                ORDER BY COALESCE(updated_at, created_at, 0) DESC
                LIMIT ?
                """,
                (bounded,),
            )
            for row in rows:
                scope_id = str(row.get("scope_id") or "")
                if cid_filter and cid_filter != scope_id:
                    continue
                ts = float(row.get("updated_at") or row.get("created_at") or 0.0)
                if not _in_window(ts):
                    continue
                readable_key = _readable_fact_key(row.get("fact_key"))
                events.append(
                    {
                        "event_id": f"fc:{row['claim_id']}",
                        "event_type": "fact",
                        "record_type": "fact",
                        "record_id": str(row["claim_id"]),
                        "subtype": str(row.get("status") or "active"),
                        "title": f"{readable_key or '事实'} ({scope_id})",
                        "summary": str(row.get("value_text") or "")[:240],
                        "chat_id": scope_id if row.get("scope_type") == "chat" else "",
                        "chat_name": chat_names.get(scope_id, scope_id),
                        "source": f"{row.get('scope_type')}:{scope_id}",
                        "timestamp": ts,
                    }
                )

        if "profile" in accepted and not cid_filter:
            rows = ms.query(
                """
                SELECT snapshot_id, person_id, profile_text, updated_at, source_note
                FROM person_profile_snapshots
                ORDER BY COALESCE(updated_at, 0) DESC
                LIMIT ?
                """,
                (min(60, bounded),),
            )
            for row in rows:
                ts = float(row.get("updated_at") or 0.0)
                if not _in_window(ts):
                    continue
                pid = str(row.get("person_id") or "")
                events.append(
                    {
                        "event_id": f"pf:{row['snapshot_id']}",
                        "event_type": "profile",
                        "record_type": "",
                        "record_id": pid,
                        "subtype": str(row.get("source_note") or "snapshot"),
                        "title": f"人物画像更新：{pid}",
                        "summary": str(row.get("profile_text") or "")[:240],
                        "chat_id": "",
                        "chat_name": "人物画像",
                        "source": pid,
                        "timestamp": ts,
                    }
                )

        if "delete" in accepted and not cid_filter:
            rows = ms.query(
                """
                SELECT operation_id, mode, reason, status, created_at, summary_json
                FROM delete_operations
                ORDER BY COALESCE(created_at, 0) DESC
                LIMIT ?
                """,
                (min(60, bounded),),
            )
            for row in rows:
                ts = float(row.get("created_at") or 0.0)
                if not _in_window(ts):
                    continue
                summary_obj = _parse_json_obj(row.get("summary_json"))
                events.append(
                    {
                        "event_id": f"del:{row['operation_id']}",
                        "event_type": "delete",
                        "record_type": "",
                        "record_id": str(row["operation_id"]),
                        "subtype": str(row.get("status") or ""),
                        "title": f"记忆抹除 ({row.get('mode') or ''}) · {row.get('status') or ''}",
                        "summary": str(row.get("reason") or json.dumps(summary_obj.get("counts") or {}, ensure_ascii=False)),
                        "chat_id": "",
                        "chat_name": "审计记录",
                        "source": str(row["operation_id"]),
                        "timestamp": ts,
                    }
                )

        events.sort(key=lambda e: float(e.get("timestamp") or 0.0), reverse=True)
        return {
            "ok": True,
            "items": events[:bounded],
            "total": len(events),
        }

    # ------------------------------------------------------------------
    # 5. Bundles (.amembundle) Export / Inspect / Import / Uninstall
    # ------------------------------------------------------------------

    async def list_bundles(self, limit: int = 50) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_bundle_admin(action="list", limit=limit)

    async def export_bundle(
        self,
        *,
        name: str = "Silica 记忆导出",
        content_level: str = "knowledge",
        selector: Optional[Dict[str, Any]] = None,
        description: str = "",
        version: str = "1.0.0",
    ) -> Dict[str, Any]:
        kernel = self._require_kernel()
        pkg_id = re.sub(r"[^0-9a-zA-Z._-]+", "-", name.strip()).strip("-").lower() or f"bundle-{int(time.time())}"
        return await kernel.memory_bundle_admin(
            action="export",
            content_level=content_level,
            selector=selector or {"type": "all"},
            package={
                "id": pkg_id[:60],
                "name": name.strip() or "Silica 记忆导出",
                "version": version.strip() or "1.0.0",
                "description": description.strip(),
            },
        )

    async def resolve_bundle_file(self, file_name: str) -> Path:
        kernel = self._require_kernel()
        res = await kernel.memory_bundle_admin(action="resolve_file", file_name=file_name)
        if not res.get("success") or not res.get("path"):
            raise LookupError(str(res.get("error") or "记忆包文件不存在"))
        return Path(str(res["path"]))

    async def import_or_inspect_bundle_base64(
        self,
        *,
        file_name: str = "",
        data_base64: str = "",
        staged_file_name: str = "",
        inspect_only: bool = False,
        scope_type: str = "global",
        chat_id: str = "",
        mode: str = "merge",
    ) -> Dict[str, Any]:
        kernel = self._require_kernel()
        if staged_file_name.strip() and not data_base64.strip():
            dest_path = await self.resolve_bundle_file(staged_file_name.strip())
        else:
            raw_b64 = data_base64.strip()
            if "," in raw_b64 and raw_b64.lower().startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            raw_bytes = base64.b64decode(raw_b64)
            if not raw_bytes:
                raise ValueError("上传的记忆包为空")
            safe_stem = (
                re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", Path(file_name or "upload.amembundle").stem)[:64]
                or "upload"
            )
            bundles_dir = (self._memory.data_dir / "imports" / "bundles").resolve()

            def _write_sync() -> Path:
                bundles_dir.mkdir(parents=True, exist_ok=True)
                dest = bundles_dir / f"{safe_stem}_{int(time.time())}.amembundle"
                tmp = dest.with_suffix(".tmp")
                tmp.write_bytes(raw_bytes)
                os.replace(tmp, dest)
                return dest

            dest_path = await asyncio.to_thread(_write_sync)
        if inspect_only:
            res = await kernel.memory_bundle_admin(action="inspect", path=str(dest_path))
            res["staged_file_name"] = dest_path.name
            return res
        return await kernel.memory_bundle_admin(
            action="import",
            path=str(dest_path),
            scope_type=scope_type,
            chat_id=chat_id,
            mode=mode,
        )

    async def uninstall_bundle(self, installation_id: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_bundle_admin(action="uninstall", installation_id=installation_id)

    # ------------------------------------------------------------------
    # 6. Two-Phase Safe Delete (Preview -> Execute -> Restore + Audit)
    # ------------------------------------------------------------------

    async def list_sources(self, *, query: str = "", limit: int = 100) -> Dict[str, Any]:
        kernel = self._require_kernel()
        raw = await kernel.memory_source_admin(action="list", query=query, limit=limit)
        chat_names = await asyncio.to_thread(self._chat_name_map_sync)
        for item in raw.get("items") or raw.get("sources") or []:
            if isinstance(item, dict):
                src = str(item.get("source") or "")
                cid = _extract_chat_id(src, {})
                item["chat_name"] = chat_names.get(cid, cid or "")
        return raw

    async def preview_delete(self, *, mode: str, selector: Dict[str, Any]) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_delete_admin(action="preview", mode=mode, selector=selector)

    def _extract_person_fact_pairs_from_operation_sync(self, operation_id: str) -> List[Tuple[str, str]]:
        op_id = str(operation_id or "").strip()
        kernel = self._memory.kernel
        if not op_id or kernel is None or kernel.metadata_store is None:
            return []
        rows = kernel.metadata_store.query(
            "SELECT payload_json FROM delete_operation_items WHERE operation_id = ? AND item_type = 'paragraph'",
            (op_id,),
        )
        pairs: List[Tuple[str, str]] = []
        for row in rows:
            payload = _parse_json_obj(row.get("payload_json"))
            para = _parse_json_obj(payload.get("paragraph"))
            content = str(para.get("content") or "").strip()
            if not content:
                continue
            meta = _parse_json_obj(para.get("metadata"))
            source = str(para.get("source") or meta.get("source") or "").strip()
            source_type = str(meta.get("source_type") or "").strip()
            if (
                source_type != "person_fact"
                and not source.startswith("person_fact:")
                and not content.startswith("[人物事实]")
            ):
                continue
            pid = str(meta.get("person_id") or "").strip()
            if not pid:
                pids = _parse_json_list(meta.get("person_ids"))
                pid = str(pids[0]).strip() if pids else ""
            if not pid and source.startswith("person_fact:"):
                pid = source[len("person_fact:") :].strip()
            pairs.append((pid, content))
        return pairs

    def _sync_deleted_person_facts_from_operation_sync(self, operation_id: str) -> int:
        pairs = self._extract_person_fact_pairs_from_operation_sync(operation_id)
        if not pairs:
            return 0
        return self._memory.prune_person_facts_from_local_summary_sync(pairs)

    def _sync_restored_person_facts_from_operation_sync(self, operation_id: str) -> int:
        pairs = self._extract_person_fact_pairs_from_operation_sync(operation_id)
        if not pairs:
            return 0
        return self._memory.restore_person_facts_to_local_summary_sync(pairs)

    async def execute_delete(self, *, mode: str, selector: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
        kernel = self._require_kernel()
        res = await kernel.memory_delete_admin(
            action="execute",
            mode=mode,
            selector=selector,
            requested_by="webui",
            reason=reason.strip() or "WebUI 记忆抹除",
        )
        if res.get("success") and res.get("operation_id"):
            pruned = await asyncio.to_thread(
                self._sync_deleted_person_facts_from_operation_sync, str(res["operation_id"])
            )
            if pruned:
                res = {**res, "local_profile_summary_pruned": pruned}
        return res

    async def restore_delete(self, *, operation_id: str, reason: str = "") -> Dict[str, Any]:
        kernel = self._require_kernel()
        clean_op_id = operation_id.strip()
        res = await kernel.memory_delete_admin(
            action="restore",
            operation_id=clean_op_id,
            requested_by="webui",
            reason=reason.strip() or "WebUI 记忆恢复",
        )
        if res.get("success") and clean_op_id:
            restored = await asyncio.to_thread(
                self._sync_restored_person_facts_from_operation_sync, clean_op_id
            )
            if restored:
                res = {**res, "local_profile_summary_restored": restored}
        return res

    async def list_delete_operations(self, *, limit: int = 50) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_delete_admin(action="list_operations", limit=limit)

    # ------------------------------------------------------------------
    # 7. Runtime Status, Self-Check, Vector Spaces & Rebuild
    # ------------------------------------------------------------------

    async def runtime_status(self) -> Dict[str, Any]:
        base = self._memory.status()
        kernel = self._memory.kernel
        if kernel is None or base.get("state") != "ready":
            return {"ok": True, "ready": False, "base": base, "runtime": {}, "vector_spaces": [], "image_status": {}}
        rt_cfg = await kernel.memory_runtime_admin(action="get_config")
        spaces = await kernel.memory_runtime_admin(action="list_vector_spaces")
        img_st = await self.image_status()
        return {
            "ok": True,
            "ready": True,
            "base": base,
            "runtime": rt_cfg,
            "vector_spaces": spaces.get("spaces") or spaces.get("items") or [],
            "image_status": img_st,
        }

    async def runtime_self_check(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_runtime_admin(action="refresh_self_check")

    async def runtime_save(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_runtime_admin(action="save")

    async def runtime_rebuild_vectors(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_runtime_admin(action="rebuild_all_vectors")

    async def runtime_backfill_once(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_runtime_admin(action="paragraph_backfill_once")

    async def delete_vector_space(self, space_id: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_runtime_admin(action="delete_vector_space", space_id=space_id.strip())

    # ------------------------------------------------------------------
    # 8. Knowledge Graph Admin (Phase 4A)
    # ------------------------------------------------------------------

    async def get_graph(self, *, limit: int = 180) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(action="get_graph", limit=max(10, min(int(limit), 1000)))

    async def search_graph(self, *, query: str, limit: int = 60) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(action="search", query=query.strip(), limit=max(1, min(int(limit), 200)))

    async def get_graph_node_detail(self, *, node_id: str, relation_limit: int = 25, paragraph_limit: int = 20) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(
            action="node_detail",
            node_id=node_id.strip(),
            relation_limit=relation_limit,
            paragraph_limit=paragraph_limit,
        )

    async def create_graph_node(self, *, name: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(action="create_node", name=name.strip(), updated_by="webui")

    async def rename_graph_node(self, *, name: str, new_name: str, reason: str = "") -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(
            action="rename_node",
            name=name.strip(),
            new_name=new_name.strip(),
            reason=reason.strip() or "webui_graph_rename",
            updated_by="webui",
        )

    async def delete_graph_node(self, *, name: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(action="delete_node", name=name.strip(), updated_by="webui")

    async def create_graph_edge(self, *, subject: str, predicate: str, obj: str, confidence: float = 0.9) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(
            action="create_edge",
            subject=subject.strip(),
            predicate=predicate.strip(),
            object=obj.strip(),
            confidence=float(confidence),
            updated_by="webui",
        )

    async def delete_graph_edge(self, *, relation_hash: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(action="delete_edge", hash=relation_hash.strip(), updated_by="webui")

    async def update_graph_edge_weight(self, *, relation_hash: str, weight: float) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_graph_admin(
            action="update_edge_weight",
            hash=relation_hash.strip(),
            weight=max(0.0, min(1.0, float(weight))),
            updated_by="webui",
        )

    # ------------------------------------------------------------------
    # 9. Memory Maintenance (Profile / V5 Lifecycle / Episodes / Feedback)
    # ------------------------------------------------------------------

    async def get_profile_evidence(self, person_id: str, limit: int = 30) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_profile_admin(action="evidence", person_id=person_id.strip(), limit=limit)

    async def correct_profile_evidence(
        self, *, person_id: str, evidence_type: str, hash_value: str, reason: str = ""
    ) -> Dict[str, Any]:
        kernel = self._require_kernel()
        res = await kernel.memory_profile_admin(
            action="correct_evidence",
            person_id=person_id.strip(),
            evidence_type=evidence_type.strip(),
            hash=hash_value.strip(),
            requested_by="webui",
            reason=reason.strip() or "webui_profile_evidence_correction",
        )
        if res.get("success") and res.get("operation_id"):
            await asyncio.to_thread(
                self._sync_deleted_person_facts_from_operation_sync, str(res["operation_id"])
            )
        return res

    async def get_profile_aliases(self, person_id: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_profile_admin(action="get_aliases", person_id=person_id.strip())

    async def set_profile_aliases(self, person_id: str, aliases: List[str]) -> Dict[str, Any]:
        kernel = self._require_kernel()
        clean = [a.strip() for a in aliases if a.strip()]
        return await kernel.memory_profile_admin(
            action="set_aliases",
            person_id=person_id.strip(),
            aliases=clean,
            updated_by="webui",
        )

    async def delete_profile_aliases(self, person_id: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_profile_admin(action="delete_aliases", person_id=person_id.strip())

    async def set_profile_override(self, person_id: str, profile_text: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_profile_admin(
            action="set_override",
            person_id=person_id.strip(),
            override_text=profile_text.strip(),
            updated_by="webui",
        )

    async def delete_profile_override(self, person_id: str) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_profile_admin(action="delete_override", person_id=person_id.strip())

    async def v5_status(self, *, target: str = "", limit: int = 60) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_v5_admin(action="status", target=target.strip(), limit=limit)

    async def v5_recycle_bin(self, *, limit: int = 60) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_v5_admin(action="recycle_bin", limit=limit)

    async def v5_relation_action(self, *, action: str, target: str, reason: str = "") -> Dict[str, Any]:
        kernel = self._require_kernel()
        allowed = {"reinforce", "weaken", "remember_forever", "forget", "freeze", "restore"}
        act = action.strip().lower()
        if act not in allowed:
            raise ValueError(f"不支持的关系维护动作: {action}")
        return await kernel.memory_v5_admin(
            action=act,
            target=target.strip(),
            reason=reason.strip() or f"webui_{act}",
            updated_by="webui",
        )

    async def v5_maintain_once(self) -> Dict[str, Any]:
        kernel = self._require_kernel()
        await kernel._run_memory_maintenance_cycle(interval_hours=1.0)
        status = await kernel.memory_v5_admin(action="status", target="", limit=20)
        return {"success": True, "maintained": True, **status}

    async def list_episodes(self, *, query: str = "", source: str = "", limit: int = 40) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_episode_admin(action="list", query=query.strip(), source=source.strip(), limit=limit)

    async def episode_status(self, *, limit: int = 20) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_episode_admin(action="status", limit=limit)

    async def rebuild_episodes(self, *, sources: Optional[List[str]] = None, rebuild_all: bool = False) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_episode_admin(action="rebuild", sources=sources or [], all=rebuild_all)

    async def process_pending_episodes(self, *, limit: int = 20) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_episode_admin(action="process_sources", limit=limit)

    async def list_feedback_corrections(self, *, query: str = "", limit: int = 50) -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_feedback_admin(action="list", query=query.strip(), limit=limit)

    async def rollback_feedback_correction(self, *, task_id: int, reason: str = "") -> Dict[str, Any]:
        kernel = self._require_kernel()
        return await kernel.memory_feedback_admin(
            action="rollback",
            task_id=int(task_id),
            requested_by="webui",
            reason=reason.strip() or "webui_rollback",
        )
