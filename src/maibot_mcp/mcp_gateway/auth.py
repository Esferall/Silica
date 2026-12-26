"""Bearer token grant management backed by SQLite."""

from __future__ import annotations

from hashlib import sha256
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple
from uuid import uuid4

from sqlmodel import select

import json
import secrets
import time

from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import McpGrantRecord
from maibot_mcp.onebot.models import parse_session_id


class AccessDeniedError(PermissionError):
    """Raised when an MCP Bearer token is missing, invalid, or revoked."""


def _hash_token(plaintext: str) -> str:
    return sha256(plaintext.encode("utf-8")).hexdigest()


def _generate_token() -> str:
    return f"mbmcp_{secrets.token_urlsafe(32)}"


def normalize_session_id_list(raw: str | Sequence[str] | None) -> List[str]:
    if raw is None:
        return []
    items: List[str] = []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    items = [str(x).strip() for x in parsed if str(x).strip()]
            except ValueError:
                items = [part.strip() for part in text.split(",") if part.strip()]
        else:
            items = [part.strip() for part in text.split(",") if part.strip()]
    else:
        items = [str(x).strip() for x in raw if str(x).strip()]
    seen: set[str] = set()
    deduped: List[str] = []
    for sid in items:
        if sid not in seen:
            seen.add(sid)
            deduped.append(sid)
    return deduped


def _validate_grant_scope(allowed_chat_type: str, allowed_sids: Sequence[str]) -> None:
    if allowed_chat_type not in ("", "group", "private"):
        raise ValueError(f"无效的 allowed_chat_type: {allowed_chat_type!r}")
    for sid in allowed_sids:
        _, ct, _ = parse_session_id(sid)
        if allowed_chat_type and ct != allowed_chat_type:
            raise ValueError(f"会话 {sid!r} 类型为 {ct!r}，与 allowed_chat_type={allowed_chat_type!r} 冲突")


def parse_grant_allowed_sids(grant: McpGrantRecord) -> FrozenSet[str]:
    return frozenset(normalize_session_id_list(grant.allowed_session_ids))


class GrantManager:
    """Creates, validates, updates, rotates, and revokes per-Agent MCP Bearer grants."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db
        self._revoke_listeners: List[Callable[[str], None]] = []

    def add_revoke_listener(self, listener: Callable[[str], None]) -> None:
        """Register a callback invoked synchronously whenever a grant is disabled, narrowed, rotated, or deleted."""
        if listener not in self._revoke_listeners:
            self._revoke_listeners.append(listener)

    def _notify_revoked(self, grant_id: str) -> None:
        for cb in list(self._revoke_listeners):
            try:
                cb(grant_id)
            except Exception:
                pass

    def create_grant_sync(
        self,
        *,
        name: str = "Antigravity",
        focus_group_id: str = "default",
        allowed_chat_type: str = "",
        allowed_session_ids: str | Sequence[str] | None = None,
        allow_send: bool = True,
        allow_images: bool = True,
        allow_reactions: bool = True,
        allow_poke: bool = True,
        allow_files: bool = True,
        allow_background_tasks: bool = False,
    ) -> Tuple[McpGrantRecord, str]:
        plaintext = _generate_token()
        chat_type_clean = allowed_chat_type.strip().lower()
        norm_sids = normalize_session_id_list(allowed_session_ids)
        _validate_grant_scope(chat_type_clean, norm_sids)
        grant = McpGrantRecord(
            grant_id=f"gr_{uuid4().hex[:10]}",
            name=name.strip() or "Antigravity",
            token_hash=_hash_token(plaintext),
            token_prefix=plaintext[:12],
            focus_group_id=focus_group_id.strip() or "default",
            allowed_chat_type=chat_type_clean,
            allowed_session_ids=json.dumps(norm_sids, ensure_ascii=False) if norm_sids else "",
            enabled=True,
            allow_send=allow_send,
            allow_images=allow_images,
            allow_reactions=allow_reactions,
            allow_poke=allow_poke,
            allow_files=allow_files,
            allow_background_tasks=allow_background_tasks,
            created_at=time.time(),
        )
        with self._db.session() as session:
            session.add(grant)
            session.flush()
            session.refresh(grant)
        return grant, plaintext

    def verify_token_sync(self, token: str) -> McpGrantRecord:
        cleaned = token.strip()
        if not cleaned:
            raise AccessDeniedError("缺少 Bearer Token")
        digest = _hash_token(cleaned)
        with self._db.session() as session:
            stmt = select(McpGrantRecord).where(McpGrantRecord.token_hash == digest)
            grant = session.exec(stmt).first()
            if grant is None or not grant.enabled:
                raise AccessDeniedError("Bearer Token 无效或已被停用")
            grant.last_used_at = time.time()
            session.add(grant)
            session.flush()
            session.refresh(grant)
            return grant

    def list_grants_sync(self) -> List[Dict[str, Any]]:
        with self._db.session(auto_commit=False) as session:
            stmt = select(McpGrantRecord).order_by(McpGrantRecord.created_at.desc())  # type: ignore[union-attr]
            records = list(session.exec(stmt).all())
        return [self.to_public_dict(rec) for rec in records]

    def get_grant_sync(self, grant_id: str) -> Optional[McpGrantRecord]:
        with self._db.session(auto_commit=False) as session:
            return session.get(McpGrantRecord, grant_id)

    def update_grant_sync(self, grant_id: str, patch: Dict[str, Any]) -> Optional[McpGrantRecord]:
        allowed_fields = {
            "name",
            "focus_group_id",
            "allowed_chat_type",
            "allowed_session_ids",
            "enabled",
            "allow_send",
            "allow_images",
            "allow_reactions",
            "allow_poke",
            "allow_files",
            "allow_background_tasks",
        }
        narrowed = False
        with self._db.session() as session:
            grant = session.get(McpGrantRecord, grant_id)
            if grant is None:
                return None
            old_enabled = grant.enabled
            old_send = grant.allow_send
            old_images = grant.allow_images
            old_reactions = grant.allow_reactions
            old_poke = grant.allow_poke
            old_files = grant.allow_files
            old_bg = grant.allow_background_tasks
            old_fg = grant.focus_group_id
            old_ct = grant.allowed_chat_type
            old_sids = set(normalize_session_id_list(grant.allowed_session_ids))
            for key, value in patch.items():
                if key not in allowed_fields:
                    continue
                if key == "name" and isinstance(value, str):
                    grant.name = value.strip() or grant.name
                elif key == "focus_group_id" and isinstance(value, str):
                    grant.focus_group_id = value.strip() or grant.focus_group_id
                elif key == "allowed_chat_type" and isinstance(value, str):
                    ct = value.strip().lower()
                    if ct not in ("", "group", "private"):
                        raise ValueError(f"无效的 allowed_chat_type: {value!r}")
                    grant.allowed_chat_type = ct
                elif key == "allowed_session_ids":
                    norm = normalize_session_id_list(value)
                    grant.allowed_session_ids = json.dumps(norm, ensure_ascii=False) if norm else ""
                elif key == "enabled":
                    grant.enabled = bool(value)
                elif key == "allow_send":
                    grant.allow_send = bool(value)
                elif key == "allow_images":
                    grant.allow_images = bool(value)
                elif key == "allow_reactions":
                    grant.allow_reactions = bool(value)
                elif key == "allow_poke":
                    grant.allow_poke = bool(value)
                elif key == "allow_files":
                    grant.allow_files = bool(value)
                elif key == "allow_background_tasks":
                    grant.allow_background_tasks = bool(value)
            new_sids = set(normalize_session_id_list(grant.allowed_session_ids))
            _validate_grant_scope(grant.allowed_chat_type, list(new_sids))
            narrowed = (
                (old_enabled and not grant.enabled)
                or (not grant.enabled)
                or (old_send and not grant.allow_send)
                or (old_images and not grant.allow_images)
                or (old_reactions and not grant.allow_reactions)
                or (old_poke and not grant.allow_poke)
                or (old_files and not grant.allow_files)
                or (old_bg and not grant.allow_background_tasks)
                or (old_fg != grant.focus_group_id)
                or (old_ct != grant.allowed_chat_type and grant.allowed_chat_type != "")
                or (not old_sids and bool(new_sids))
                or bool(old_sids - new_sids)
            )
            session.add(grant)
            session.flush()
            session.refresh(grant)
        if narrowed:
            self._notify_revoked(grant_id)
        return grant

    def rotate_grant_sync(self, grant_id: str) -> Optional[Tuple[McpGrantRecord, str]]:
        plaintext = _generate_token()
        with self._db.session() as session:
            grant = session.get(McpGrantRecord, grant_id)
            if grant is None:
                return None
            grant.token_hash = _hash_token(plaintext)
            grant.token_prefix = plaintext[:12]
            session.add(grant)
            session.flush()
            session.refresh(grant)
        self._notify_revoked(grant_id)
        return grant, plaintext

    def delete_grant_sync(self, grant_id: str) -> bool:
        with self._db.session() as session:
            grant = session.get(McpGrantRecord, grant_id)
            if grant is None:
                return False
            session.delete(grant)
        self._notify_revoked(grant_id)
        return True

    @staticmethod
    def to_public_dict(grant: McpGrantRecord) -> Dict[str, Any]:
        return {
            "grant_id": grant.grant_id,
            "name": grant.name,
            "token_prefix": grant.token_prefix,
            "focus_group_id": grant.focus_group_id,
            "allowed_chat_type": grant.allowed_chat_type,
            "allowed_session_ids": normalize_session_id_list(grant.allowed_session_ids),
            "enabled": grant.enabled,
            "allow_send": grant.allow_send,
            "allow_images": grant.allow_images,
            "allow_reactions": grant.allow_reactions,
            "allow_poke": grant.allow_poke,
            "allow_files": grant.allow_files,
            "allow_background_tasks": grant.allow_background_tasks,
            "created_at": grant.created_at,
            "last_used_at": grant.last_used_at,
        }
