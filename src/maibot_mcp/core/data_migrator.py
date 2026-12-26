"""Read-only data migrator from MaiBot into Silica.

Guarantees:
- Strictly READ-ONLY access to the source MaiBot directory (SQLite opened on isolated snapshots,
  snapshots taken via SQLite Online Backup API so live WAL databases are read consistently
  without writing a single byte to the source).
- Copies A_Memorix completely (metadata.db, graph, text/graph/image FAISS vectors, image
  memory assets, artifacts, imports) and remaps legacy MD5 chat_id/person_id hashes inside
  the COPIED metadata.db to Silica canonical IDs (`qq:group:<id>`, `qq:private:<id>`,
  `qq:<user_id>`) while keeping 100% of content hashes and vector indices intact.
- Migrates chat_sessions, person_info, expressions, jargons, emojis (+ files + precomputed
  FAISS semantic index), and sharing groups idempotently.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import func, insert
from sqlmodel import select

import argparse
import faiss
import json
import mimetypes
import numpy as np
import os
import re
import shutil
import sqlite3
import time

from maibot_mcp.core.sqlite_snapshot import open_snapshot as _open_sqlite_ro
from maibot_mcp.core.config import (
    AppConfig,
    ConfigManager,
    FocusTargetRule,
    SharingGroupConfig,
    _deep_merge,
)
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.maibot_importer import parse_maibot_bot_config_toml
from maibot_mcp.core.models import (
    ChatFileRecord,
    ChatSessionRecord,
    EmojiRecord,
    ExpressionRecord,
    JargonRecord,
    MessageRecord,
    PersonRecord,
)
from maibot_mcp.plugin_runtime.native import bundled_modules

logger = get_logger("core.data_migrator")

_SKIP_FILENAMES = frozenset({".a_memorix_runtime_writer.lock"})
_SKIP_SUFFIXES = ("-wal", "-shm", "-journal")


@dataclass
class MigrationOptions:
    include_bot_config: bool = True
    include_a_memorix: bool = True
    include_learning: bool = True
    include_emojis: bool = True
    include_sharing_groups: bool = True
    include_messages: bool = True
    excluded_plugins: tuple[str, ...] = ()
    include_chat_files: bool = True
    sync_embedding_dimension: bool = True
    backup_existing: bool = True
    dry_run: bool = False


@dataclass
class MigrationReport:
    ok: bool = True
    dry_run: bool = False
    source_root: str = ""
    target_root: str = ""
    elapsed_seconds: float = 0.0
    backup_dir: str = ""
    bot_config_imported_items: List[str] = field(default_factory=list)
    sessions_migrated: int = 0
    persons_migrated: int = 0
    messages_added: int = 0
    messages_skipped: int = 0
    expressions_added: int = 0
    expressions_skipped: int = 0
    jargons_added: int = 0
    jargons_skipped: int = 0
    emojis_upserted: int = 0
    emoji_files_copied: int = 0
    emoji_vectors_indexed: int = 0
    sharing_groups_merged: int = 0
    plugin_results: Dict[str, Any] = field(default_factory=dict)
    chat_files_upserted: int = 0
    chat_file_blobs_copied: int = 0
    a_memorix_files_copied: int = 0
    a_memorix_bytes_copied: int = 0
    a_memorix_remap_counts: Dict[str, int] = field(default_factory=dict)
    a_memorix_counts: Dict[str, int] = field(default_factory=dict)
    active_vector_space: Dict[str, Any] = field(default_factory=dict)
    config_updates: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            **self.plugin_results,
            "ok": self.ok,
            "dry_run": self.dry_run,
            "source_root": self.source_root,
            "target_root": self.target_root,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "backup_dir": self.backup_dir,
            "bot_config_imported_items": self.bot_config_imported_items,
            "sessions_migrated": self.sessions_migrated,
            "persons_migrated": self.persons_migrated,
            "messages_added": self.messages_added,
            "messages_skipped": self.messages_skipped,
            "expressions_added": self.expressions_added,
            "expressions_skipped": self.expressions_skipped,
            "jargons_added": self.jargons_added,
            "jargons_skipped": self.jargons_skipped,
            "emojis_upserted": self.emojis_upserted,
            "emoji_files_copied": self.emoji_files_copied,
            "emoji_vectors_indexed": self.emoji_vectors_indexed,
            "sharing_groups_merged": self.sharing_groups_merged,
            "chat_files_upserted": self.chat_files_upserted,
            "chat_file_blobs_copied": self.chat_file_blobs_copied,
            "a_memorix_files_copied": self.a_memorix_files_copied,
            "a_memorix_bytes_copied": self.a_memorix_bytes_copied,
            "a_memorix_remap_counts": self.a_memorix_remap_counts,
            "a_memorix_counts": self.a_memorix_counts,
            "active_vector_space": self.active_vector_space,
            "config_updates": self.config_updates,
            "warnings": self.warnings,
        }


def _resolve_source_paths(source_root: Path) -> Tuple[Path, Path]:
    """Allow passing either `d:\\MaiBot` or `d:\\MaiBot\\data` cleanly."""
    root = source_root.expanduser().resolve()
    if (root / "data").is_dir() and ((root / "data" / "MaiBot.db").is_file() or (root / "data" / "a-memorix").is_dir()):
        return root, root / "data"
    if (root / "MaiBot.db").is_file() or (root / "a-memorix").is_dir():
        return root.parent, root
    raise FileNotFoundError(f"在 {root} 下未找到 MaiBot.db 或 data/a-memorix 目录")


def _backup_sqlite_ro(src: Path, dst: Path) -> None:
    """Create a consistent standalone copy from a potentially WAL-active source DB without writing to src."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp")
    if tmp.exists():
        tmp.unlink()
    src_conn = _open_sqlite_ro(src)
    dst_conn = sqlite3.connect(str(tmp))
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    os.replace(tmp, dst)


def _parse_ts(value: Any, default: Optional[float] = None) -> float:
    if value is None or value == "":
        return default if default is not None else time.time()
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return default if default is not None else time.time()


def _parse_ts_opt(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    return _parse_ts(value)


def _dir_stats(root: Path) -> Tuple[int, int]:
    if not root.is_dir():
        return 0, 0
    files = 0
    total_bytes = 0
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if p.name in _SKIP_FILENAMES or p.name.endswith(_SKIP_SUFFIXES):
            continue
        files += 1
        try:
            total_bytes += p.stat().st_size
        except OSError:
            pass
    return files, total_bytes


def _read_active_vector_space(amem_dir: Path) -> Dict[str, Any]:
    active_file = amem_dir / "vectors" / "active.json"
    if not active_file.is_file():
        return {}
    try:
        active = json.loads(active_file.read_text(encoding="utf-8"))
        space_id = str(active.get("space_id") or "").strip()
        if not space_id:
            return {}
        space_file = amem_dir / "vectors" / "spaces" / space_id / "space.json"
        if not space_file.is_file():
            return {"space_id": space_id}
        space = json.loads(space_file.read_text(encoding="utf-8"))
        fp = space.get("embedding_fingerprint") or {}
        dual_file = amem_dir / "vectors" / "spaces" / space_id / "dual_ready.json"
        dual = json.loads(dual_file.read_text(encoding="utf-8")) if dual_file.is_file() else {}
        return {
            "space_id": space_id,
            "model": str(fp.get("model") or ""),
            "model_identifier": str(fp.get("model_identifier") or fp.get("model") or ""),
            "provider": str(fp.get("provider") or ""),
            "base_url": str(fp.get("base_url") or ""),
            "dimension": int(fp.get("dimension") or 0),
            "dimension_request_mode": str(fp.get("dimension_request_mode") or "explicit"),
            "fingerprint_hash": str(fp.get("hash") or ""),
            "paragraph_vectors": int(dual.get("paragraph_vectors") or 0),
            "graph_vectors": int(dual.get("graph_vectors") or 0),
        }
    except Exception as exc:
        logger.warning("解析 A_Memorix active vector space 失败: %s", exc)
        return {}


def _build_id_maps(
    maibot_db: Optional[Path],
    amem_db: Optional[Path],
) -> Tuple[Dict[str, str], Dict[str, Dict[str, Any]], Dict[str, str], Dict[str, Dict[str, Any]]]:
    """Build deterministic old-hash -> canonical ID maps from MaiBot.db and metadata.db (read-only)."""
    sid_map: Dict[str, str] = {}
    session_meta: Dict[str, Dict[str, Any]] = {}
    pid_map: Dict[str, str] = {}
    person_meta: Dict[str, Dict[str, Any]] = {}

    if maibot_db is not None and maibot_db.is_file():
        conn = _open_sqlite_ro(maibot_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "chat_sessions" in tables:
                for row in conn.execute("SELECT * FROM chat_sessions"):
                    old_sid = str(row["session_id"] or "").strip()
                    if not old_sid:
                        continue
                    platform = str(row["platform"] or "qq").strip().lower() or "qq"
                    group_id = str(row["group_id"] or "").strip()
                    user_id = str(row["user_id"] or "").strip()
                    if group_id:
                        new_sid = f"{platform}:group:{group_id}"
                        chat_type = "group"
                        target_id = group_id
                        display = str(row["group_name"] or "").strip() or f"群 {group_id}"
                    elif user_id:
                        new_sid = f"{platform}:private:{user_id}"
                        chat_type = "private"
                        target_id = user_id
                        nick = str(row["user_nickname"] or row["user_cardname"] or "").strip()
                        display = f"{nick}的私聊" if (nick and platform == "qq") else (nick or f"私聊 {user_id}")
                    else:
                        continue
                    sid_map[old_sid] = new_sid
                    session_meta[new_sid] = {
                        "session_id": new_sid,
                        "old_session_id": old_sid,
                        "platform": platform,
                        "chat_type": chat_type,
                        "target_id": target_id,
                        "display_name": display,
                        "account_id": str(row["account_id"] or ""),
                        "created_at": _parse_ts(row["created_timestamp"]),
                        "last_active_at": _parse_ts(row["last_active_timestamp"], default=_parse_ts(row["created_timestamp"])),
                    }

            if "person_info" in tables:
                for row in conn.execute("SELECT * FROM person_info"):
                    old_pid = str(row["person_id"] or "").strip()
                    user_id = str(row["user_id"] or "").strip()
                    if not old_pid or not user_id:
                        continue
                    platform = str(row["platform"] or "qq").strip().lower() or "qq"
                    new_pid = f"{platform}:{user_id}"
                    pid_map[old_pid] = new_pid
                    nickname = str(row["user_nickname"] or row["person_name"] or "").strip()
                    cardname = ""
                    aliases: List[str] = []
                    if nickname:
                        aliases.append(nickname)
                    pname = str(row["person_name"] or "").strip()
                    if pname and pname not in aliases:
                        aliases.append(pname)
                    raw_cards = str(row["group_cardname"] or "").strip()
                    if raw_cards:
                        try:
                            cards = json.loads(raw_cards)
                            if isinstance(cards, list):
                                for item in cards:
                                    if isinstance(item, dict):
                                        cn = str(item.get("group_cardname") or "").strip()
                                        if cn:
                                            if not cardname:
                                                cardname = cn
                                            if cn not in aliases:
                                                aliases.append(cn)
                        except json.JSONDecodeError:
                            cardname = raw_cards
                    summary = ""
                    raw_mp = str(row["memory_points"] or "").strip()
                    if raw_mp and raw_mp != "[]":
                        summary = raw_mp
                    person_meta[new_pid] = {
                        "person_id": new_pid,
                        "old_person_id": old_pid,
                        "platform": platform,
                        "user_id": user_id,
                        "nickname": nickname,
                        "cardname": cardname,
                        "aliases": aliases,
                        "profile_summary": summary,
                        "updated_at": _parse_ts(row["last_known_time"], default=_parse_ts(row["first_known_time"])),
                    }
        finally:
            conn.close()

    if amem_db is not None and amem_db.is_file():
        conn = _open_sqlite_ro(amem_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "person_identities" in tables:
                for row in conn.execute("SELECT person_id, platform, user_id, canonical_name, updated_at FROM person_identities"):
                    old_pid = str(row["person_id"] or "").strip()
                    user_id = str(row["user_id"] or "").strip()
                    if not old_pid or not user_id:
                        continue
                    platform = str(row["platform"] or "qq").strip().lower() or "qq"
                    new_pid = f"{platform}:{user_id}"
                    pid_map.setdefault(old_pid, new_pid)
                    if new_pid not in person_meta:
                        cname = str(row["canonical_name"] or "").strip()
                        person_meta[new_pid] = {
                            "person_id": new_pid,
                            "old_person_id": old_pid,
                            "platform": platform,
                            "user_id": user_id,
                            "nickname": cname,
                            "cardname": "",
                            "aliases": [cname] if cname else [],
                            "profile_summary": "",
                            "updated_at": _parse_ts(row["updated_at"]),
                        }
        finally:
            conn.close()

    return sid_map, session_meta, pid_map, person_meta


def inspect_maibot_source(source_root: Path) -> Dict[str, Any]:
    """Read-only inspection of a MaiBot installation's memory & learning data."""
    root, data_dir = _resolve_source_paths(source_root)
    maibot_db = data_dir / "MaiBot.db"
    amem_dir = data_dir / "a-memorix"
    amem_db = amem_dir / "metadata" / "metadata.db"
    emoji_vec_db = data_dir / "emoji_semantic_index.sqlite3"

    sid_map, session_meta, pid_map, _ = _build_id_maps(
        maibot_db if maibot_db.is_file() else None,
        amem_db if amem_db.is_file() else None,
    )

    amem_counts: Dict[str, int] = {}
    if amem_db.is_file():
        conn = _open_sqlite_ro(amem_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for tbl in (
                "paragraphs",
                "entities",
                "relations",
                "episodes",
                "fact_claims",
                "fact_evidence",
                "person_identities",
                "person_profile_snapshots",
                "image_assets",
                "image_occurrences",
                "image_observations",
                "image_embeddings",
                "image_memory_links",
            ):
                if tbl in tables:
                    amem_counts[tbl] = int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
        finally:
            conn.close()

    maibot_counts: Dict[str, int] = {}
    if maibot_db.is_file():
        conn = _open_sqlite_ro(maibot_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for tbl in ("chat_sessions", "person_info", "mai_messages", "expressions", "jargons", "sharing_groups", "file_assets"):
                if tbl in tables:
                    maibot_counts[tbl] = int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
            if "images" in tables:
                maibot_counts["emojis_total"] = int(
                    conn.execute("SELECT COUNT(*) FROM images WHERE UPPER(image_type) = 'EMOJI'").fetchone()[0]
                )
                maibot_counts["emojis_registered"] = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM images WHERE UPPER(image_type) = 'EMOJI' AND is_registered = 1 AND COALESCE(is_banned, 0) = 0"
                    ).fetchone()[0]
                )
        finally:
            conn.close()

    emoji_index_counts: Dict[str, int] = {}
    if emoji_vec_db.is_file():
        conn = _open_sqlite_ro(emoji_vec_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "emoji_tags" in tables:
                emoji_index_counts["emoji_tags"] = int(conn.execute("SELECT COUNT(*) FROM emoji_tags").fetchone()[0])
            if "vectors" in tables:
                emoji_index_counts["vectors"] = int(conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0])
        finally:
            conn.close()

    amem_files, amem_bytes = _dir_stats(amem_dir)
    emoji_files, emoji_bytes = _dir_stats(data_dir / "emoji")
    active_space = _read_active_vector_space(amem_dir)
    extensions: Dict[str, Any] = {}
    for module in bundled_modules():
        if inspect_source := getattr(module, "inspect_import", None):
            extensions.update(inspect_source(data_dir))

    return {
        **extensions,
        "ok": True,
        "source_root": str(root),
        "data_dir": str(data_dir),
        "has_bot_config": (root / "config" / "bot_config.toml").is_file(),
        "has_a_memorix": amem_db.is_file(),
        "has_maibot_db": maibot_db.is_file(),
        "has_emoji_semantic_index": emoji_vec_db.is_file(),
        "a_memorix_counts": amem_counts,
        "a_memorix_files": amem_files,
        "a_memorix_size_mib": round(amem_bytes / (1024 * 1024), 1),
        "emoji_files": emoji_files,
        "emoji_size_mib": round(emoji_bytes / (1024 * 1024), 1),
        "active_vector_space": active_space,
        "maibot_db_counts": maibot_counts,
        "emoji_index_counts": emoji_index_counts,
        "session_mappings": [
            {
                "old_session_id": meta["old_session_id"],
                "new_session_id": meta["session_id"],
                "display_name": meta["display_name"],
                "platform": meta["platform"],
                "chat_type": meta["chat_type"],
            }
            for meta in session_meta.values()
        ],
        "person_mapping_count": len(pid_map),
        "session_mapping_count": len(sid_map),
    }


def _remap_source_string(value: str, sid_map: Dict[str, str], pid_map: Dict[str, str]) -> str:
    if not value:
        return value
    if value.startswith("chat_summary:"):
        tail = value.split(":", 1)[1]
        if tail in sid_map:
            return f"chat_summary:{sid_map[tail]}"
    if value.startswith("person_fact:"):
        tail = value.split(":", 1)[1]
        if tail in pid_map:
            return f"person_fact:{pid_map[tail]}"
    if value in sid_map:
        return sid_map[value]
    if value in pid_map:
        return pid_map[value]
    return value


def _remap_external_ref(value: str, sid_map: Dict[str, str], pid_map: Dict[str, str]) -> str:
    if not value:
        return value
    parts = value.split(":")
    if len(parts) >= 2:
        if parts[0] in ("chat", "chat_summary", "chat_auto_summary") and parts[1] in sid_map:
            parts[1] = sid_map[parts[1]]
            return ":".join(parts)
        if parts[0] == "person_fact" and parts[1] in pid_map:
            parts[1] = pid_map[parts[1]]
            return ":".join(parts)
    return value


def _remap_json_obj(obj: Any, sid_map: Dict[str, str], pid_map: Dict[str, str]) -> Tuple[Any, bool]:
    changed = False
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if k in ("chat_id", "stream_id", "target_chat_id", "scope_key") and isinstance(v, str) and v in sid_map:
                out[k] = sid_map[v]
                changed = True
            elif k == "chat_ids" and isinstance(v, list):
                nl = []
                for item in v:
                    if isinstance(item, str) and item in sid_map:
                        nl.append(sid_map[item])
                        changed = True
                    else:
                        nl.append(item)
                out[k] = nl
            elif k in ("person_id", "target_person_id") and isinstance(v, str) and v in pid_map:
                out[k] = pid_map[v]
                changed = True
            elif k == "person_ids" and isinstance(v, list):
                nl = []
                for item in v:
                    if isinstance(item, str) and item in pid_map:
                        nl.append(pid_map[item])
                        changed = True
                    else:
                        nl.append(item)
                out[k] = nl
            elif k == "external_id" and isinstance(v, str):
                nv = _remap_external_ref(v, sid_map, pid_map)
                out[k] = nv
                if nv != v:
                    changed = True
            elif k == "source" and isinstance(v, str):
                nv = _remap_source_string(v, sid_map, pid_map)
                out[k] = nv
                if nv != v:
                    changed = True
            elif isinstance(v, (dict, list)):
                nv, sub_ch = _remap_json_obj(v, sid_map, pid_map)
                out[k] = nv
                if sub_ch:
                    changed = True
            else:
                out[k] = v
        return out, changed
    if isinstance(obj, list):
        out_list = []
        for item in obj:
            nv, sub_ch = _remap_json_obj(item, sid_map, pid_map)
            out_list.append(nv)
            if sub_ch:
                changed = True
        return out_list, changed
    return obj, False


def _remap_metadata_db(db_path: Path, sid_map: Dict[str, str], pid_map: Dict[str, str]) -> Dict[str, int]:
    """Remap legacy MaiBot MD5 chat_id/person_id hashes inside a copied A_Memorix metadata.db."""
    counts: Dict[str, int] = {}
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def _update_row_safe(sql: str, params: Tuple[Any, ...], delete_on_conflict_sql: Optional[str] = None, delete_params: Tuple[Any, ...] = ()) -> bool:
            try:
                cur = conn.execute(sql, params)
                return cur.rowcount > 0
            except sqlite3.IntegrityError:
                if delete_on_conflict_sql:
                    conn.execute(delete_on_conflict_sql, delete_params)
                    return True
                return False

        with conn:
            # 1. paragraphs: source & metadata
            if "paragraphs" in tables:
                n = 0
                for row in conn.execute("SELECT hash, source, metadata FROM paragraphs").fetchall():
                    old_src = str(row["source"] or "")
                    new_src = _remap_source_string(old_src, sid_map, pid_map)
                    old_meta = str(row["metadata"] or "")
                    new_meta = old_meta
                    meta_changed = False
                    if old_meta:
                        try:
                            parsed = json.loads(old_meta)
                            remapped, meta_changed = _remap_json_obj(parsed, sid_map, pid_map)
                            if meta_changed:
                                new_meta = json.dumps(remapped, ensure_ascii=False)
                        except json.JSONDecodeError:
                            pass
                    if new_src != old_src or meta_changed:
                        conn.execute(
                            "UPDATE paragraphs SET source = ?, metadata = ? WHERE hash = ?",
                            (new_src, new_meta, row["hash"]),
                        )
                        n += 1
                counts["paragraphs"] = n

            # 2. episodes: source
            if "episodes" in tables:
                n = 0
                for row in conn.execute("SELECT episode_id, source FROM episodes").fetchall():
                    old_src = str(row["source"] or "")
                    new_src = _remap_source_string(old_src, sid_map, pid_map)
                    if new_src != old_src:
                        conn.execute("UPDATE episodes SET source = ? WHERE episode_id = ?", (new_src, row["episode_id"]))
                        n += 1
                counts["episodes"] = n

            # 3. episode_rebuild_sources: source (PK)
            if "episode_rebuild_sources" in tables:
                n = 0
                for row in conn.execute("SELECT source FROM episode_rebuild_sources").fetchall():
                    old_src = str(row["source"] or "")
                    new_src = _remap_source_string(old_src, sid_map, pid_map)
                    if new_src != old_src:
                        if _update_row_safe(
                            "UPDATE episode_rebuild_sources SET source = ? WHERE source = ?",
                            (new_src, old_src),
                            "DELETE FROM episode_rebuild_sources WHERE source = ?",
                            (old_src,),
                        ):
                            n += 1
                counts["episode_rebuild_sources"] = n

            # 4. chat_summary_checkpoints: chat_id, external_id
            if "chat_summary_checkpoints" in tables:
                n = 0
                for row in conn.execute("SELECT external_id, chat_id FROM chat_summary_checkpoints").fetchall():
                    old_eid = str(row["external_id"] or "")
                    old_cid = str(row["chat_id"] or "")
                    new_eid = _remap_external_ref(old_eid, sid_map, pid_map)
                    new_cid = sid_map.get(old_cid, old_cid)
                    if new_eid != old_eid or new_cid != old_cid:
                        if _update_row_safe(
                            "UPDATE chat_summary_checkpoints SET external_id = ?, chat_id = ? WHERE external_id = ?",
                            (new_eid, new_cid, old_eid),
                            "DELETE FROM chat_summary_checkpoints WHERE external_id = ?",
                            (old_eid,),
                        ):
                            n += 1
                counts["chat_summary_checkpoints"] = n

            # 5. image_occurrences: chat_id, external_ref
            if "image_occurrences" in tables:
                n = 0
                for row in conn.execute("SELECT occurrence_id, chat_id, external_ref FROM image_occurrences").fetchall():
                    old_cid = str(row["chat_id"] or "")
                    old_ref = str(row["external_ref"] or "")
                    new_cid = sid_map.get(old_cid, old_cid)
                    new_ref = _remap_external_ref(old_ref, sid_map, pid_map)
                    if new_cid != old_cid or new_ref != old_ref:
                        if _update_row_safe(
                            "UPDATE image_occurrences SET chat_id = ?, external_ref = ? WHERE occurrence_id = ?",
                            (new_cid, new_ref, row["occurrence_id"]),
                        ):
                            n += 1
                counts["image_occurrences"] = n

            # 6. fact_claims: scope_id
            if "fact_claims" in tables:
                n = 0
                for row in conn.execute("SELECT claim_id, scope_type, scope_id FROM fact_claims").fetchall():
                    stype = str(row["scope_type"] or "")
                    old_id = str(row["scope_id"] or "")
                    new_id = pid_map.get(old_id, old_id) if stype == "person" else (
                        sid_map.get(old_id, old_id) if stype == "chat" else old_id
                    )
                    if new_id != old_id:
                        conn.execute("UPDATE fact_claims SET scope_id = ? WHERE claim_id = ?", (new_id, row["claim_id"]))
                        n += 1
                counts["fact_claims"] = n

            # 7. person_identities: person_id (PK)
            if "person_identities" in tables:
                n = 0
                for row in conn.execute("SELECT person_id FROM person_identities").fetchall():
                    old_pid = str(row["person_id"] or "")
                    new_pid = pid_map.get(old_pid, old_pid)
                    if new_pid != old_pid:
                        if _update_row_safe(
                            "UPDATE person_identities SET person_id = ? WHERE person_id = ?",
                            (new_pid, old_pid),
                            "DELETE FROM person_identities WHERE person_id = ?",
                            (old_pid,),
                        ):
                            n += 1
                counts["person_identities"] = n

            # 8. person_identity_aliases: person_id
            if "person_identity_aliases" in tables:
                n = 0
                for row in conn.execute("SELECT rowid, person_id FROM person_identity_aliases").fetchall():
                    old_pid = str(row["person_id"] or "")
                    new_pid = pid_map.get(old_pid, old_pid)
                    if new_pid != old_pid:
                        if _update_row_safe(
                            "UPDATE person_identity_aliases SET person_id = ? WHERE rowid = ?",
                            (new_pid, row["rowid"]),
                            "DELETE FROM person_identity_aliases WHERE rowid = ?",
                            (row["rowid"],),
                        ):
                            n += 1
                counts["person_identity_aliases"] = n

            # 9. person_profile_snapshots: person_id, profile_text, vector_evidence_json
            if "person_profile_snapshots" in tables:
                n = 0
                for row in conn.execute(
                    "SELECT snapshot_id, person_id, profile_text, vector_evidence_json FROM person_profile_snapshots"
                ).fetchall():
                    old_pid = str(row["person_id"] or "")
                    new_pid = pid_map.get(old_pid, old_pid)
                    old_text = str(row["profile_text"] or "")
                    new_text = old_text.replace(f"人物ID: {old_pid}", f"人物ID: {new_pid}") if new_pid != old_pid else old_text
                    old_ve = str(row["vector_evidence_json"] or "")
                    new_ve = old_ve
                    ve_ch = False
                    if old_ve:
                        try:
                            parsed = json.loads(old_ve)
                            remapped, ve_ch = _remap_json_obj(parsed, sid_map, pid_map)
                            if ve_ch:
                                new_ve = json.dumps(remapped, ensure_ascii=False)
                        except json.JSONDecodeError:
                            pass
                    if new_pid != old_pid or ve_ch:
                        if _update_row_safe(
                            "UPDATE person_profile_snapshots SET person_id = ?, profile_text = ?, vector_evidence_json = ? WHERE snapshot_id = ?",
                            (new_pid, new_text, new_ve, row["snapshot_id"]),
                            "DELETE FROM person_profile_snapshots WHERE snapshot_id = ?",
                            (row["snapshot_id"],),
                        ):
                            n += 1
                counts["person_profile_snapshots"] = n

            # 10. person_profile_refresh_queue / overrides / alias_overrides
            if "person_profile_overrides" in tables:
                n = 0
                for row in conn.execute("SELECT person_id, override_text FROM person_profile_overrides").fetchall():
                    old_pid = str(row["person_id"] or "")
                    new_pid = pid_map.get(old_pid, old_pid)
                    if new_pid != old_pid:
                        old_text = str(row["override_text"] or "")
                        new_text = old_text.replace(f"人物ID: {old_pid}", f"人物ID: {new_pid}")
                        if _update_row_safe(
                            "UPDATE person_profile_overrides SET person_id = ?, override_text = ? WHERE person_id = ?",
                            (new_pid, new_text, old_pid),
                            "DELETE FROM person_profile_overrides WHERE person_id = ?",
                            (old_pid,),
                        ):
                            n += 1
                if n:
                    counts["person_profile_overrides"] = n

            for tbl in ("person_profile_refresh_queue", "person_profile_alias_overrides"):
                if tbl in tables:
                    n = 0
                    for row in conn.execute(f'SELECT person_id FROM "{tbl}"').fetchall():
                        old_pid = str(row["person_id"] or "")
                        new_pid = pid_map.get(old_pid, old_pid)
                        if new_pid != old_pid:
                            if _update_row_safe(
                                f'UPDATE "{tbl}" SET person_id = ? WHERE person_id = ?',
                                (new_pid, old_pid),
                                f'DELETE FROM "{tbl}" WHERE person_id = ?',
                                (old_pid,),
                            ):
                                n += 1
                    if n:
                        counts[tbl] = n

            # 11. person_profile_active_persons (stream_id, person_id) & person_profile_switches (stream_id)
            if "person_profile_active_persons" in tables:
                n = 0
                for row in conn.execute("SELECT rowid, stream_id, person_id FROM person_profile_active_persons").fetchall():
                    old_sid = str(row["stream_id"] or "")
                    old_pid = str(row["person_id"] or "")
                    new_sid = sid_map.get(old_sid, old_sid)
                    new_pid = pid_map.get(old_pid, old_pid)
                    if new_sid != old_sid or new_pid != old_pid:
                        if _update_row_safe(
                            "UPDATE person_profile_active_persons SET stream_id = ?, person_id = ? WHERE rowid = ?",
                            (new_sid, new_pid, row["rowid"]),
                            "DELETE FROM person_profile_active_persons WHERE rowid = ?",
                            (row["rowid"],),
                        ):
                            n += 1
                if n:
                    counts["person_profile_active_persons"] = n

            if "person_profile_switches" in tables:
                n = 0
                for row in conn.execute("SELECT rowid, stream_id FROM person_profile_switches").fetchall():
                    old_sid = str(row["stream_id"] or "")
                    new_sid = sid_map.get(old_sid, old_sid)
                    if new_sid != old_sid:
                        if _update_row_safe(
                            "UPDATE person_profile_switches SET stream_id = ? WHERE rowid = ?",
                            (new_sid, row["rowid"]),
                            "DELETE FROM person_profile_switches WHERE rowid = ?",
                            (row["rowid"],),
                        ):
                            n += 1
                if n:
                    counts["person_profile_switches"] = n

            # 12. external_memory_refs
            if "external_memory_refs" in tables:
                n = 0
                for row in conn.execute("SELECT rowid, external_id, metadata_json FROM external_memory_refs").fetchall():
                    old_eid = str(row["external_id"] or "")
                    new_eid = _remap_external_ref(old_eid, sid_map, pid_map)
                    old_mj = str(row["metadata_json"] or "")
                    new_mj = old_mj
                    mj_ch = False
                    if old_mj:
                        try:
                            parsed = json.loads(old_mj)
                            remapped, mj_ch = _remap_json_obj(parsed, sid_map, pid_map)
                            if mj_ch:
                                new_mj = json.dumps(remapped, ensure_ascii=False)
                        except json.JSONDecodeError:
                            pass
                    if new_eid != old_eid or mj_ch:
                        if _update_row_safe(
                            "UPDATE external_memory_refs SET external_id = ?, metadata_json = ? WHERE rowid = ?",
                            (new_eid, new_mj, row["rowid"]),
                            "DELETE FROM external_memory_refs WHERE rowid = ?",
                            (row["rowid"],),
                        ):
                            n += 1
                counts["external_memory_refs"] = n

            # 13. memory_fuzzy_modify_plans
            if "memory_fuzzy_modify_plans" in tables:
                n = 0
                for row in conn.execute("SELECT plan_id, target_person_id, target_chat_id FROM memory_fuzzy_modify_plans").fetchall():
                    old_pid = str(row["target_person_id"] or "")
                    old_cid = str(row["target_chat_id"] or "")
                    new_pid = pid_map.get(old_pid, old_pid)
                    new_cid = sid_map.get(old_cid, old_cid)
                    if new_pid != old_pid or new_cid != old_cid:
                        conn.execute(
                            "UPDATE memory_fuzzy_modify_plans SET target_person_id = ?, target_chat_id = ? WHERE plan_id = ?",
                            (new_pid, new_cid, row["plan_id"]),
                        )
                        n += 1
                if n:
                    counts["memory_fuzzy_modify_plans"] = n

            # 14. knowledge_packages
            if "knowledge_packages" in tables:
                n = 0
                for row in conn.execute("SELECT installation_id, chat_id, scope_key FROM knowledge_packages").fetchall():
                    old_cid = str(row["chat_id"] or "")
                    old_sk = str(row["scope_key"] or "")
                    new_cid = sid_map.get(old_cid, old_cid)
                    new_sk = sid_map.get(old_sk, pid_map.get(old_sk, old_sk))
                    if new_cid != old_cid or new_sk != old_sk:
                        conn.execute(
                            "UPDATE knowledge_packages SET chat_id = ?, scope_key = ? WHERE installation_id = ?",
                            (new_cid, new_sk, row["installation_id"]),
                        )
                        n += 1
                if n:
                    counts["knowledge_packages"] = n

        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if str(integrity).lower() != "ok":
            raise RuntimeError(f"迁移后 metadata.db 完整性检查失败: {integrity}")
    finally:
        conn.close()
    return counts


def _copy_a_memorix_tree(
    src_amem: Path,
    target_data_dir: Path,
    *,
    sid_map: Dict[str, str],
    pid_map: Dict[str, str],
    backup_existing: bool,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[int, int, Dict[str, int], str]:
    """Copy entire a-memorix directory atomically with SQLite online backup + ID remapping."""
    ts = time.strftime("%Y%m%d-%H%M%S")
    staging = target_data_dir / f".a-memorix.migrating-{ts}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)

    files_copied = 0
    bytes_copied = 0
    try:
        for item in sorted(src_amem.rglob("*")):
            rel = item.relative_to(src_amem)
            if item.is_dir():
                (staging / rel).mkdir(parents=True, exist_ok=True)
                continue
            if item.name in _SKIP_FILENAMES or item.name.endswith(_SKIP_SUFFIXES):
                continue
            dst = staging / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if item.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
                if progress_cb:
                    progress_cb(f"在线备份 SQLite: {rel.as_posix()}")
                _backup_sqlite_ro(item, dst)
            else:
                shutil.copy2(item, dst)
            files_copied += 1
            bytes_copied += dst.stat().st_size

        staged_meta = staging / "metadata" / "metadata.db"
        remap_counts: Dict[str, int] = {}
        if staged_meta.is_file():
            if progress_cb:
                progress_cb("映射 A_Memorix metadata.db 会话与人物 ID ...")
            remap_counts = _remap_metadata_db(staged_meta, sid_map, pid_map)

        target_amem = target_data_dir / "a-memorix"
        backup_dir = ""
        if target_amem.exists():
            if backup_existing:
                bdir = target_data_dir / "backups" / f"a-memorix-pre-migrate-{ts}"
                bdir.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target_amem), str(bdir))
                backup_dir = str(bdir)
            else:
                shutil.rmtree(target_amem)

        shutil.move(str(staging), str(target_amem))
        return files_copied, bytes_copied, remap_counts, backup_dir
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise


def _migrate_sessions_and_persons(
    db: DatabaseManager,
    session_meta: Dict[str, Dict[str, Any]],
    person_meta: Dict[str, Dict[str, Any]],
) -> Tuple[int, int]:
    sessions_count = 0
    persons_count = 0
    with db.session() as session:
        for meta in session_meta.values():
            rec = session.get(ChatSessionRecord, meta["session_id"])
            if rec is None:
                rec = ChatSessionRecord(
                    session_id=meta["session_id"],
                    platform=meta["platform"],
                    chat_type=meta["chat_type"],
                    target_id=meta["target_id"],
                    display_name=meta["display_name"],
                    account_id=meta["account_id"],
                    last_active_at=meta["last_active_at"],
                    created_at=meta["created_at"],
                )
            else:
                if meta["display_name"] and (not rec.display_name or rec.display_name == rec.session_id):
                    rec.display_name = meta["display_name"]
                if meta["last_active_at"] > rec.last_active_at:
                    rec.last_active_at = meta["last_active_at"]
            session.add(rec)
            sessions_count += 1

        for meta in person_meta.values():
            prec = session.get(PersonRecord, meta["person_id"])
            if prec is None:
                prec = PersonRecord(
                    person_id=meta["person_id"],
                    platform=meta["platform"],
                    user_id=meta["user_id"],
                    nickname=meta["nickname"],
                    cardname=meta["cardname"],
                    aliases_json=json.dumps(meta["aliases"], ensure_ascii=False),
                    profile_summary=meta["profile_summary"],
                    updated_at=meta["updated_at"],
                )
            else:
                if meta["nickname"] and not prec.nickname:
                    prec.nickname = meta["nickname"]
                if meta["cardname"] and not prec.cardname:
                    prec.cardname = meta["cardname"]
                existing_aliases = json.loads(prec.aliases_json or "[]")
                merged_aliases = list(dict.fromkeys([*existing_aliases, *meta["aliases"]]))
                prec.aliases_json = json.dumps(merged_aliases, ensure_ascii=False)
                if meta["profile_summary"] and not prec.profile_summary:
                    prec.profile_summary = meta["profile_summary"]
            session.add(prec)
            persons_count += 1
    return sessions_count, persons_count


def _migrate_learning(
    maibot_db: Path,
    db: DatabaseManager,
    sid_map: Dict[str, str],
) -> Tuple[int, int, int, int]:
    expr_added = 0
    expr_skipped = 0
    jargon_added = 0
    jargon_skipped = 0

    src = _open_sqlite_ro(maibot_db)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with db.session() as session:
            if "expressions" in tables:
                existing_exprs = {
                    (r.session_id, r.situation, r.style)
                    for r in session.exec(select(ExpressionRecord)).all()
                }
                for row in src.execute("SELECT * FROM expressions"):
                    situation = str(row["situation"] or "").strip()
                    style = str(row["style"] or "").strip()
                    if not situation or not style:
                        expr_skipped += 1
                        continue
                    old_sid = str(row["session_id"] or "").strip()
                    new_sid = sid_map.get(old_sid, old_sid)
                    key = (new_sid, situation, style)
                    if key in existing_exprs:
                        expr_skipped += 1
                        continue
                    existing_exprs.add(key)
                    mod_by = str(row["modified_by"] or "").strip()
                    session.add(
                        ExpressionRecord(
                            session_id=new_sid,
                            situation=situation,
                            style=style,
                            count=float(row["count"] or 1.0),
                            checked=bool(row["checked"]),
                            rejected=False,
                            modified_by="user" if mod_by.lower() == "user" else "",
                            is_global=not bool(new_sid),
                            created_at=_parse_ts(row["create_time"]),
                            last_active_time=_parse_ts(row["last_active_time"], default=_parse_ts(row["create_time"])),
                        )
                    )
                    expr_added += 1

            if "jargons" in tables:
                existing_jargons = {
                    (r.session_id, r.content)
                    for r in session.exec(select(JargonRecord)).all()
                }
                for row in src.execute("SELECT * FROM jargons"):
                    content = str(row["content"] or "").strip()
                    if not content:
                        jargon_skipped += 1
                        continue
                    is_global = bool(row["is_global"])
                    sid_dict_raw = str(row["session_id_dict"] or "").strip()
                    mapped_counts: Dict[str, int] = {}
                    if sid_dict_raw:
                        try:
                            parsed_dict = json.loads(sid_dict_raw)
                            if isinstance(parsed_dict, dict):
                                for old_s, cnt in parsed_dict.items():
                                    ns = sid_map.get(str(old_s).strip(), str(old_s).strip())
                                    if ns:
                                        mapped_counts[ns] = mapped_counts.get(ns, 0) + int(cnt or 1)
                        except json.JSONDecodeError:
                            pass
                    primary_sid = ""
                    if not is_global and mapped_counts:
                        primary_sid = max(mapped_counts.items(), key=lambda kv: kv[1])[0]
                    key = (primary_sid, content)
                    if key in existing_jargons:
                        jargon_skipped += 1
                        continue
                    existing_jargons.add(key)
                    created_by = str(row["created_by"] or "AI").strip().upper()
                    if created_by not in ("AI", "MANUAL"):
                        created_by = "AI"
                    raw_ev = str(row["evidence_messages"] or "").strip()
                    raw_content_json = raw_ev if (raw_ev.startswith("[") and raw_ev.endswith("]")) else "[]"
                    session.add(
                        JargonRecord(
                            session_id=primary_sid,
                            content=content,
                            meaning=str(row["meaning"] or "").strip(),
                            is_jargon=bool(row["is_jargon"]),
                            is_complete=bool(row["is_complete"]),
                            is_global=is_global,
                            created_by=created_by,
                            count=int(row["count"] or 1),
                            raw_content_json=raw_content_json,
                            created_at=_parse_ts(row["created_timestamp"]),
                            updated_at=_parse_ts(row["updated_timestamp"], default=_parse_ts(row["created_timestamp"])),
                        )
                    )
                    jargon_added += 1
    finally:
        src.close()

    return expr_added, expr_skipped, jargon_added, jargon_skipped


def _migrate_emojis(
    source_root: Path,
    data_dir: Path,
    target_data_dir: Path,
    db: DatabaseManager,
) -> Tuple[int, int, int]:
    maibot_db = data_dir / "MaiBot.db"
    emoji_vec_db = data_dir / "emoji_semantic_index.sqlite3"
    target_emoji_dir = (target_data_dir / "emojis").resolve()
    target_emoji_dir.mkdir(parents=True, exist_ok=True)

    tags_by_hash: Dict[str, Tuple[List[str], List[str]]] = {}
    vectors_by_desc: Dict[str, np.ndarray] = {}
    if emoji_vec_db.is_file():
        vconn = _open_sqlite_ro(emoji_vec_db)
        try:
            vtables = {r[0] for r in vconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "emoji_tags" in vtables:
                for row in vconn.execute("SELECT image_hash, tags FROM emoji_tags"):
                    h = str(row["image_hash"] or "").strip()
                    if not h:
                        continue
                    try:
                        parsed = json.loads(str(row["tags"] or "{}"))
                        emo = [str(x).strip() for x in (parsed.get("emotion_tags") or []) if str(x).strip()]
                        cnt = [str(x).strip() for x in (parsed.get("content_tags") or []) if str(x).strip()]
                        tags_by_hash[h] = (emo, cnt)
                    except json.JSONDecodeError:
                        continue
            if "vectors" in vtables:
                for row in vconn.execute("SELECT description, vector FROM vectors"):
                    desc = str(row["description"] or "").strip()
                    raw_v = row["vector"]
                    if not desc or not raw_v:
                        continue
                    try:
                        arr = np.asarray(json.loads(raw_v) if isinstance(raw_v, str) else raw_v, dtype=np.float32)
                        if arr.ndim == 1 and arr.size > 0 and np.isfinite(arr).all():
                            norm = float(np.linalg.norm(arr))
                            if norm > 0:
                                vectors_by_desc[desc] = arr / norm
                    except Exception:
                        continue
        finally:
            vconn.close()

    upserted = 0
    files_copied = 0
    registered_for_faiss: List[Tuple[str, List[str], List[str], str]] = []

    src = _open_sqlite_ro(maibot_db)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "images" not in tables:
            return 0, 0, 0
        rows = src.execute("SELECT * FROM images WHERE UPPER(image_type) = 'EMOJI'").fetchall()
    finally:
        src.close()

    with db.session() as session:
        for row in rows:
            ehash = str(row["image_hash"] or "").strip()
            if not ehash:
                continue
            rel_path = str(row["full_path"] or "").strip()
            src_file: Optional[Path] = None
            if rel_path:
                cand1 = (source_root / rel_path).resolve()
                cand2 = (data_dir / "emoji" / Path(rel_path).name).resolve()
                if cand1.is_file():
                    src_file = cand1
                elif cand2.is_file():
                    src_file = cand2
            if src_file is None:
                # Try direct hash glob inside data/emoji
                for ext in (".gif", ".png", ".jpg", ".jpeg", ".webp"):
                    cand = data_dir / "emoji" / f"{ehash}{ext}"
                    if cand.is_file():
                        src_file = cand
                        break

            dst_path_str = ""
            if src_file is not None and src_file.is_file():
                ext = src_file.suffix.lower() or ".png"
                dst_file = target_emoji_dir / f"{ehash}{ext}"
                if not dst_file.is_file() or dst_file.stat().st_size != src_file.stat().st_size:
                    shutil.copy2(src_file, dst_file)
                    files_copied += 1
                dst_path_str = str(dst_file)

            desc = str(row["description"] or "").strip()
            emo_tags, cnt_tags = tags_by_hash.get(ehash, ([], []))
            if not emo_tags and desc:
                emo_tags = [t.strip() for t in desc.replace("，", ",").split(",") if t.strip()][:8]

            is_reg = bool(row["is_registered"])
            is_ban = bool(row["is_banned"])
            rec = session.get(EmojiRecord, ehash)
            if rec is None:
                rec = EmojiRecord(
                    emoji_hash=ehash,
                    file_path=dst_path_str,
                    description=desc,
                    emotion_tags_json=json.dumps(emo_tags, ensure_ascii=False),
                    content_tags_json=json.dumps(cnt_tags, ensure_ascii=False),
                    is_registered=is_reg,
                    is_banned=is_ban,
                    usage_count=int(row["query_count"] or 0),
                    last_used_at=_parse_ts_opt(row["last_used_time"]),
                    registered_at=_parse_ts_opt(row["register_time"]),
                    created_at=_parse_ts(row["record_time"]),
                )
            else:
                if dst_path_str:
                    rec.file_path = dst_path_str
                if desc and not rec.description:
                    rec.description = desc
                if emo_tags:
                    rec.emotion_tags_json = json.dumps(emo_tags, ensure_ascii=False)
                if cnt_tags:
                    rec.content_tags_json = json.dumps(cnt_tags, ensure_ascii=False)
                rec.is_registered = rec.is_registered or is_reg
                rec.is_banned = rec.is_banned or is_ban
                rec.usage_count = max(rec.usage_count, int(row["query_count"] or 0))
            session.add(rec)
            upserted += 1
            if is_reg and not is_ban and dst_path_str:
                registered_for_faiss.append((ehash, emo_tags, cnt_tags, desc))

    # Build FAISS index directly from precomputed emoji_semantic_index vectors (zero API calls!)
    vectors_indexed = 0
    if vectors_by_desc and registered_for_faiss:
        matched_hashes: List[str] = []
        matched_vecs: List[np.ndarray] = []
        target_dim = 0
        for ehash, emo_tags, cnt_tags, desc in registered_for_faiss:
            parts: List[np.ndarray] = []
            for key in (
                "、".join(emo_tags) if emo_tags else "",
                "、".join(cnt_tags) if cnt_tags else "",
                desc,
            ):
                if key and key in vectors_by_desc:
                    parts.append(vectors_by_desc[key])
            if not parts:
                continue
            if target_dim == 0:
                target_dim = int(parts[0].size)
            same_dim = [v for v in parts if int(v.size) == target_dim]
            if not same_dim:
                continue
            avg = np.mean(same_dim, axis=0).astype(np.float32)
            norm = float(np.linalg.norm(avg))
            if norm > 0:
                matched_hashes.append(ehash)
                matched_vecs.append(avg / norm)

        if matched_vecs and target_dim > 0:
            mat = np.vstack(matched_vecs).astype(np.float32)
            index = faiss.IndexFlatIP(target_dim)
            index.add(mat)
            faiss.write_index(index, str(target_emoji_dir / "emoji_index.faiss"))
            (target_emoji_dir / "emoji_index_meta.json").write_text(
                json.dumps({"dimension": target_dim, "hashes": matched_hashes}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            vectors_indexed = len(matched_hashes)

    return upserted, files_copied, vectors_indexed


def _migrate_sharing_groups(maibot_db: Path, config_manager: ConfigManager) -> int:
    src = _open_sqlite_ro(maibot_db)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "sharing_groups" not in tables:
            return 0
        groups = list(src.execute("SELECT * FROM sharing_groups").fetchall())
        rules_by_gid: Dict[str, List[FocusTargetRule]] = {}
        if "sharing_group_rules" in tables:
            for r in src.execute("SELECT * FROM sharing_group_rules").fetchall():
                gid = str(r["group_id"] or "").strip()
                plat = str(r["platform"] or "*").strip().lower() or "*"
                rtype = str(r["rule_type"] or "all").strip().lower()
                item_id = str(r["item_id"] or "*").strip() or "*"
                if rtype in ("group", "private"):
                    rules_by_gid.setdefault(gid, []).append(
                        FocusTargetRule(platform=plat, chat_type=rtype, item_id=item_id)  # type: ignore[arg-type]
                    )
                else:
                    # Expand MaiBot's `rule_type='all'` into both group and private wildcard targets.
                    rules_by_gid.setdefault(gid, []).extend(
                        [
                            FocusTargetRule(platform=plat, chat_type="group", item_id=item_id),
                            FocusTargetRule(platform=plat, chat_type="private", item_id=item_id),
                        ]
                    )
        caps_by_gid: Dict[str, Dict[str, bool]] = {}
        if "sharing_group_capabilities" in tables:
            for c in src.execute("SELECT * FROM sharing_group_capabilities").fetchall():
                gid = str(c["group_id"] or "").strip()
                cap = str(c["capability"] or "").strip().lower()
                caps_by_gid.setdefault(gid, {})[cap] = bool(c["enabled"])
    finally:
        src.close()

    if not groups:
        return 0

    cfg = config_manager.config.model_copy(deep=True)
    existing_ids = {g.id for g in cfg.sharing_groups}
    existing_names = {g.name for g in cfg.sharing_groups}
    added = 0
    for g in groups:
        gid = str(g["id"] or "").strip()
        name = str(g["name"] or "").strip()
        if not gid or not name or gid in existing_ids or name in existing_names:
            continue
        caps = caps_by_gid.get(gid, {})
        cfg.sharing_groups.append(
            SharingGroupConfig(
                id=gid,
                name=name,
                enabled=bool(g["enabled"]),
                color=str(g["color"] or "#5b8cff"),
                notes=str(g["note"] or ""),
                targets=rules_by_gid.get(gid, []),
                share_memory=bool(caps.get("memory", False)),
                share_expression=bool(caps.get("expression", False)),
                share_jargon=bool(caps.get("jargon", False)),
            )
        )
        existing_ids.add(gid)
        existing_names.add(name)
        added += 1

    if added > 0:
        config_manager.save_sync(cfg)
    return added


def _migrate_bot_config_toml(
    root: Path,
    config_manager: ConfigManager,
    *,
    has_db_sharing_groups: bool,
) -> List[str]:
    bot_toml = root / "config" / "bot_config.toml"
    if not bot_toml.is_file():
        return []
    toml_text = bot_toml.read_text(encoding="utf-8")
    patch, imported_items, _ = parse_maibot_bot_config_toml(toml_text, base_config=config_manager.config)
    if has_db_sharing_groups and "sharing_groups" in patch:
        patch.pop("sharing_groups", None)
        imported_items = [item for item in imported_items if not item.startswith("相通组")]
    if not patch:
        return imported_items
    merged = config_manager.config.model_dump(mode="json")
    _deep_merge(merged, patch)
    validated = AppConfig.model_validate(merged)
    config_manager.save_sync(validated)
    return imported_items


def _save_json_cursors_atomic(path: Path, updates: Dict[str, int]) -> None:
    if not updates:
        return
    existing: Dict[str, int] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                existing = {str(k): int(v) for k, v in raw.items()}
        except Exception:
            existing = {}
    for sid, max_id in updates.items():
        if max_id > existing.get(sid, 0):
            existing[sid] = max_id
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _migrate_messages_and_advance_cursors(
    maibot_db: Path,
    db: DatabaseManager,
    config_manager: ConfigManager,
    sid_map: Dict[str, str],
) -> Tuple[int, int]:
    src = _open_sqlite_ro(maibot_db)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "mai_messages" not in tables:
            return 0, 0
        rows = src.execute("SELECT * FROM mai_messages ORDER BY timestamp ASC, id ASC").fetchall()
    finally:
        src.close()

    if not rows:
        return 0, 0

    added = 0
    skipped = 0
    max_ts_by_sid: Dict[str, float] = {}

    with db.session() as session:
        existing_keys: set[Tuple[Any, ...]] = set()
        for existing_row in session.exec(
            select(
                MessageRecord.session_id,
                MessageRecord.platform_msg_id,
                MessageRecord.sender_id,
                MessageRecord.timestamp,
                MessageRecord.plain_text,
            )
        ).all():
            ex_sid, ex_pmid, ex_sender, ex_ts, ex_txt = existing_row
            if ex_pmid:
                existing_keys.add(("pmid", ex_sid, ex_pmid))
            else:
                existing_keys.add(("txt", ex_sid, ex_sender, round(float(ex_ts), 1), (ex_txt or "")[:64]))

        batch_dicts: List[Dict[str, Any]] = []
        for row in rows:
            old_sid = str(row["session_id"] or "").strip()
            new_sid = sid_map.get(old_sid, "")
            if not new_sid:
                plat = str(row["platform"] or "qq").strip().lower() or "qq"
                gid = str(row["group_id"] or "").strip()
                uid = str(row["user_id"] or "").strip()
                if gid:
                    new_sid = f"{plat}:group:{gid}"
                elif uid:
                    new_sid = f"{plat}:private:{uid}"
                else:
                    skipped += 1
                    continue

            pmid = str(row["message_id"] or "").strip()
            sender_id = str(row["user_id"] or "").strip()
            account_id = str(row["account_id"] or "").strip()
            ts = _parse_ts(row["timestamp"])
            recv_ts = _parse_ts(row["received_at"], default=ts)
            plain_text = str(row["processed_plain_text"] or "").strip()

            key: Tuple[Any, ...] = (
                ("pmid", new_sid, pmid)
                if pmid
                else ("txt", new_sid, sender_id, round(ts, 1), plain_text[:64])
            )
            if key in existing_keys:
                skipped += 1
                continue
            existing_keys.add(key)

            batch_dicts.append(
                {
                    "session_id": new_sid,
                    "platform_msg_id": pmid,
                    "sender_id": sender_id,
                    "sender_name": str(row["user_nickname"] or "").strip(),
                    "sender_card": str(row["user_cardname"] or "").strip(),
                    "is_self": bool(sender_id and account_id and sender_id == account_id),
                    "is_at_bot": bool(row["is_at"] or row["is_mentioned"]),
                    "reply_to_msg_id": str(row["reply_to"] or "").strip(),
                    "event_kind": "system" if bool(row["is_notify"]) else "message",
                    "plain_text": plain_text,
                    "segments_json": "[]",
                    "media_json": "[]",
                    "timestamp": ts,
                    "received_at": recv_ts,
                    "recalled": False,
                }
            )
            if ts > max_ts_by_sid.get(new_sid, 0.0):
                max_ts_by_sid[new_sid] = ts
            added += 1

            if len(batch_dicts) >= 3000:
                session.connection().execute(insert(MessageRecord), batch_dicts)
                batch_dicts.clear()

        if batch_dicts:
            session.connection().execute(insert(MessageRecord), batch_dicts)
            batch_dicts.clear()

        session.flush()

        # If target DB already had newer test messages with lower IDs, re-sequence `messages` chronologically
        if added > 0:
            raw_conn = session.connection().connection
            out_of_order = raw_conn.execute(
                """
                SELECT 1 FROM messages m1
                JOIN messages m2 ON m2.id = m1.id + 1
                WHERE m1.timestamp > m2.timestamp + 1.0
                LIMIT 1
                """
            ).fetchone()
            if out_of_order is not None:
                cols = (
                    "session_id, platform_msg_id, sender_id, sender_name, sender_card, "
                    "is_self, is_at_bot, reply_to_msg_id, event_kind, plain_text, "
                    "segments_json, media_json, timestamp, received_at, recalled"
                )
                raw_conn.executescript(
                    f"""
                    CREATE TEMP TABLE _msg_sorted AS
                        SELECT {cols} FROM messages ORDER BY timestamp ASC, id ASC;
                    DELETE FROM messages;
                    INSERT INTO messages ({cols}) SELECT {cols} FROM _msg_sorted;
                    DROP TABLE _msg_sorted;
                    """
                )

        # Update last_active_at on chat_sessions
        for sid, max_ts in max_ts_by_sid.items():
            cs = session.get(ChatSessionRecord, sid)
            if cs is not None and max_ts > cs.last_active_at:
                cs.last_active_at = max_ts
                session.add(cs)

        # Advance background learning & memory summary cursors so historical messages are not re-learned
        max_id_rows = session.exec(
            select(MessageRecord.session_id, func.max(MessageRecord.id)).group_by(MessageRecord.session_id)
        ).all()
        cursor_updates = {str(sid): int(max_id) for sid, max_id in max_id_rows if sid and max_id is not None}

    _save_json_cursors_atomic(config_manager.data_dir / "learning_cursors.json", cursor_updates)
    _save_json_cursors_atomic(config_manager.data_dir / "a-memorix" / "summary_cursors.json", cursor_updates)
    return added, skipped


def _migrate_chat_files(
    maibot_db: Path,
    data_dir: Path,
    config_manager: ConfigManager,
    db: DatabaseManager,
    sid_map: Dict[str, str],
) -> Tuple[int, int]:
    src = _open_sqlite_ro(maibot_db)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "file_assets" not in tables:
            return 0, 0
        assets = {str(r["file_ref"]): r for r in src.execute("SELECT * FROM file_assets").fetchall() if r["file_ref"]}
        bindings = list(src.execute("SELECT * FROM file_bindings").fetchall()) if "file_bindings" in tables else []
    finally:
        src.close()

    if not assets:
        return 0, 0

    sid_by_ref: Dict[str, str] = {}
    for b in bindings:
        fref = str(b["file_ref"] or "").strip()
        old_sid = str(b["session_id"] or "").strip()
        if fref and old_sid:
            sid_by_ref[fref] = sid_map.get(old_sid, old_sid)

    target_files_dir = (config_manager.data_dir / "chat_files").resolve()
    target_files_dir.mkdir(parents=True, exist_ok=True)
    upserted = 0
    blobs_copied = 0

    with db.session() as session:
        for fref, row in assets.items():
            raw_name = str(row["name"] or f"{fref}.bin").strip()
            safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw_name).strip(" .")[:120] or "file.bin"
            digest = str(row["sha256"] or "").strip()
            src_blob = data_dir / "files" / f"{fref}.blob"
            local_path = ""
            if src_blob.is_file():
                if not digest:
                    digest = sha256(src_blob.read_bytes()).hexdigest()
                dst_file = target_files_dir / f"{digest[:16]}_{safe_name}"
                if not dst_file.is_file() or dst_file.stat().st_size != src_blob.stat().st_size:
                    shutil.copy2(src_blob, dst_file)
                    blobs_copied += 1
                local_path = str(dst_file)

            file_id = f"fil_{fref[:16]}"
            mime = str(row["mime_type"] or "").strip()
            if not mime or mime == "application/octet-stream":
                mime = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            sid = sid_by_ref.get(fref, "")
            rec = session.get(ChatFileRecord, file_id)
            if rec is None:
                rec = ChatFileRecord(
                    file_id=file_id,
                    session_id=sid,
                    platform_file_id=fref,
                    file_name=safe_name,
                    mime_type=mime,
                    byte_size=int(row["size"] or 0),
                    sha256=digest,
                    local_path=local_path,
                    direction="inbound",
                    created_at=_parse_ts(row["created_at"]),
                )
            else:
                if sid and not rec.session_id:
                    rec.session_id = sid
                if local_path:
                    rec.local_path = local_path
            session.add(rec)
            upserted += 1

    return upserted, blobs_copied


def migrate_from_maibot_sync(
    *,
    source_root: Path,
    config_manager: ConfigManager,
    db: DatabaseManager,
    options: Optional[MigrationOptions] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> MigrationReport:
    """Execute full or partial read-only migration from MaiBot into Silica."""
    opts = options or MigrationOptions()
    t0 = time.perf_counter()
    root, data_dir = _resolve_source_paths(source_root)
    report = MigrationReport(
        dry_run=opts.dry_run,
        source_root=str(root),
        target_root=str(config_manager.root_dir),
    )

    maibot_db = data_dir / "MaiBot.db"
    amem_dir = data_dir / "a-memorix"
    amem_db = amem_dir / "metadata" / "metadata.db"

    preview = inspect_maibot_source(root)
    report.a_memorix_counts = dict(preview.get("a_memorix_counts") or {})
    report.active_vector_space = dict(preview.get("active_vector_space") or {})

    if opts.dry_run:
        report.elapsed_seconds = time.perf_counter() - t0
        return report

    sid_map, session_meta, pid_map, person_meta = _build_id_maps(
        maibot_db if maibot_db.is_file() else None,
        amem_db if amem_db.is_file() else None,
    )

    has_db_sharing = bool((preview.get("maibot_db_counts") or {}).get("sharing_groups", 0) > 0)

    # 0. Bot Config TOML (personality, reply_timing, visual, files, post_process, learning, memory params)
    if opts.include_bot_config and (root / "config" / "bot_config.toml").is_file():
        if progress_cb:
            progress_cb("导入原版 bot_config.toml 人设与全局配置...")
        report.bot_config_imported_items = _migrate_bot_config_toml(
            root, config_manager, has_db_sharing_groups=has_db_sharing
        )

    # 1. Sessions & Persons (always sync so real display names and PersonInfo host port work)
    if progress_cb:
        progress_cb("同步聊天会话名称与人物基础信息...")
    report.sessions_migrated, report.persons_migrated = _migrate_sessions_and_persons(db, session_meta, person_meta)

    # 2. A_Memorix Full Copy + ID Remap
    if opts.include_a_memorix:
        if amem_dir.is_dir() and amem_db.is_file():
            if progress_cb:
                progress_cb("完整拷贝 A_Memorix（元数据、图谱、文本/图片向量索引与图记资源）...")
            files_c, bytes_c, remap_c, bdir = _copy_a_memorix_tree(
                amem_dir,
                config_manager.data_dir,
                sid_map=sid_map,
                pid_map=pid_map,
                backup_existing=opts.backup_existing,
                progress_cb=progress_cb,
            )
            report.a_memorix_files_copied = files_c
            report.a_memorix_bytes_copied = bytes_c
            report.a_memorix_remap_counts = remap_c
            report.backup_dir = bdir

            # Auto-align embedding dimension & request mode when model matches active copied space
            active_space = _read_active_vector_space(config_manager.data_dir / "a-memorix")
            report.active_vector_space = active_space
            if opts.sync_embedding_dimension and active_space.get("dimension"):
                cfg = config_manager.config.model_copy(deep=True)
                space_dim = int(active_space["dimension"])
                space_model = str(active_space.get("model_identifier") or "")
                cur_model = cfg.models.embedding.model.strip()
                if not cur_model or cur_model == space_model:
                    changed: Dict[str, Any] = {}
                    if cfg.memory.embedding_dimension != space_dim:
                        cfg.memory.embedding_dimension = space_dim
                        changed["memory.embedding_dimension"] = space_dim
                    space_mode = str(active_space.get("dimension_request_mode") or "explicit")
                    if space_mode in ("explicit", "always", "never") and cfg.memory.embedding_dimension_request_mode != space_mode:
                        cfg.memory.embedding_dimension_request_mode = space_mode  # type: ignore[assignment]
                        changed["memory.embedding_dimension_request_mode"] = space_mode
                    if not cfg.memory.enabled:
                        cfg.memory.enabled = True
                        changed["memory.enabled"] = True
                    if not cfg.memory.image_memory_enabled:
                        cfg.memory.image_memory_enabled = True
                        changed["memory.image_memory_enabled"] = True
                    if changed:
                        config_manager.save_sync(cfg)
                        report.config_updates.update(changed)
                else:
                    report.warnings.append(
                        f"当前文本向量模型 ({cur_model}) 与源 A_Memorix 活跃向量空间模型 ({space_model}, {space_dim}d) 不同，未自动改写维度。"
                    )
        else:
            report.warnings.append(f"源目录未找到 {amem_db}，跳过 A_Memorix 拷贝。")

    # 3. Full Chat History (mai_messages -> messages + cursor advancement)
    if opts.include_messages and maibot_db.is_file():
        if progress_cb:
            progress_cb("迁移全部历史聊天记录并对齐学习/摘要游标...")
        ma, ms = _migrate_messages_and_advance_cursors(maibot_db, db, config_manager, sid_map)
        report.messages_added = ma
        report.messages_skipped = ms

    # 4. Learning (Expressions & Jargons)
    if opts.include_learning:
        if maibot_db.is_file():
            if progress_cb:
                progress_cb("迁移表达方式与黑话词条...")
            ea, es, ja, js = _migrate_learning(maibot_db, db, sid_map)
            report.expressions_added = ea
            report.expressions_skipped = es
            report.jargons_added = ja
            report.jargons_skipped = js
        else:
            report.warnings.append("源目录未找到 MaiBot.db，跳过表达与黑话迁移。")

    # 5. Emojis (+ files + precomputed FAISS index)
    if opts.include_emojis:
        if maibot_db.is_file():
            if progress_cb:
                progress_cb("拷贝表情包原图、标签并生成语义索引...")
            eu, ef, ev = _migrate_emojis(root, data_dir, config_manager.data_dir, db)
            report.emojis_upserted = eu
            report.emoji_files_copied = ef
            report.emoji_vectors_indexed = ev
        else:
            report.warnings.append("源目录未找到 MaiBot.db，跳过表情包迁移。")

    # 6. Sharing Groups
    if opts.include_sharing_groups and maibot_db.is_file():
        if progress_cb:
            progress_cb("合并相通共享组配置...")
        report.sharing_groups_merged = _migrate_sharing_groups(maibot_db, config_manager)

    # Installed plugins own their import schema and migration logic.
    for module in bundled_modules():
        migrate = getattr(module, "import_data", None)
        if migrate and module.__name__ not in opts.excluded_plugins:
            if progress_cb:
                progress_cb(f"正在导入插件数据 {module.__name__.split('.')[-1]}")
            report.plugin_results.update(migrate(root, data_dir, config_manager, db))

    if opts.include_chat_files and maibot_db.is_file():
        if progress_cb:
            progress_cb("迁移历史聊天文件附件...")
        fu, fb = _migrate_chat_files(maibot_db, data_dir, config_manager, db, sid_map)
        report.chat_files_upserted = fu
        report.chat_file_blobs_copied = fb

    report.elapsed_seconds = time.perf_counter() - t0
    return report


def cli_migrate_main() -> None:
    parser = argparse.ArgumentParser(
        description="Read-only migrator copying MaiBot config, A_Memorix, messages, learning, emojis, installed plugin data, and files into Silica."
    )
    parser.add_argument("--source", type=Path, required=True, help="Source MaiBot root directory")
    parser.add_argument("--target", type=Path, default=Path.cwd(), help="Target Silica root directory (default: cwd)")
    parser.add_argument("--dry-run", action="store_true", help="Read-only inspect source without writing anything")
    parser.add_argument("--no-bot-config", action="store_true", help="Skip bot_config.toml import")
    parser.add_argument("--no-a-memorix", action="store_true", help="Skip A_Memorix memory & image memory copy")
    parser.add_argument("--no-messages", action="store_true", help="Skip historical chat messages migration")
    parser.add_argument("--no-learning", action="store_true", help="Skip expressions and jargons migration")
    parser.add_argument("--no-emojis", action="store_true", help="Skip emojis migration")
    parser.add_argument("--no-sharing-groups", action="store_true", help="Skip sharing groups migration")
    for module in bundled_modules():
        if flag := getattr(module, "IMPORT_SKIP_FLAG", None):
            parser.add_argument(flag, action="append_const", dest="excluded_plugins", const=module.__name__)
    parser.add_argument("--no-files", action="store_true", help="Skip chat file attachments migration")
    parser.add_argument("--no-backup", action="store_true", help="Do not back up existing target a-memorix directory")
    args = parser.parse_args()

    if args.dry_run:
        info = inspect_maibot_source(args.source)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    cm = ConfigManager(args.target.resolve())
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    try:
        opts = MigrationOptions(
            include_bot_config=not args.no_bot_config,
            include_a_memorix=not args.no_a_memorix,
            include_messages=not args.no_messages,
            include_learning=not args.no_learning,
            include_emojis=not args.no_emojis,
            include_sharing_groups=not args.no_sharing_groups,
            excluded_plugins=tuple(getattr(args, "excluded_plugins", None) or ()),
            include_chat_files=not args.no_files,
            backup_existing=not args.no_backup,
        )
        rep = migrate_from_maibot_sync(
            source_root=args.source,
            config_manager=cm,
            db=db,
            options=opts,
            progress_cb=lambda msg: print(f"[migrate] {msg}"),
        )
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    cli_migrate_main()
