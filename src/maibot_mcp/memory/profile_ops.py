"""Person profile lookup, identity alias sanitization, and local person_fact summary sync."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from hashlib import sha256

from sqlmodel import select

import asyncio
import json
import re
import time

from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import PersonRecord

from .a_memorix.core.storage.metadata_identity import is_valid_identity_alias
from .a_memorix.core.storage.person_verification import source_for_writeback
from .a_memorix.core.utils.profile_text import build_profile_injection_text, build_structured_profile_text

if TYPE_CHECKING:
    from maibot_mcp.core.database import DatabaseManager

    from .a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel

logger = get_logger("memory.profile_ops")

_PROFILE_PRE_INJECT_MAX_CHARS = 520
_PERSON_FACT_PREFIX_RE = re.compile(r"^\[人物事实\]\s*.*?\(([^()]+)\)[：:]\s*(.+)$", re.DOTALL)
_SNAPSHOT_PRIMARY_NAME_RE = re.compile(r"^主称呼:\s*(.+)$", re.MULTILINE)
_PROFILE_SECTION_DROP = frozenset({"维护备注", "不确定信息"})
_PROFILE_EMPTY_VALUES = frozenset({"暂无", "无", "未知", "none", "n/a", "-"})
_PROFILE_SECTION_PRIORITY = (
    "关系设定",
    "相处偏好",
    "身份设定",
    "稳定了解",
    "近期互动",
)
_NUMERIC_ALIAS_RE = re.compile(r"^\d{5,}$")


def _is_valid_person_scope_id(token: str) -> bool:
    val = str(token or "").strip()
    if not val or any(ch.isspace() for ch in val):
        return False
    low = val.lower()
    if ":private:" in low or ":group:" in low or low.startswith(("global:", "chat_summary:", "person_fact:")):
        return False
    if ":" in val:
        prefix, rest = val.split(":", 1)
        return bool(prefix.strip() and rest.strip())
    return len(val) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in val)


def _extract_snapshot_primary_name(summary_text: str, person_id: str = "") -> str:
    match = _SNAPSHOT_PRIMARY_NAME_RE.search(str(summary_text or ""))
    if not match:
        return ""
    candidate = match.group(1).strip()
    if not candidate or candidate == person_id:
        return ""
    low = candidate.lower()
    if ":private:" in low or ":group:" in low:
        return ""
    return candidate


def _clean_profile_bullet(line: str) -> str:
    txt = line.strip()
    if txt.startswith(("- ", "• ", "* ")):
        txt = txt[2:].strip()
    elif txt.startswith("-"):
        txt = txt[1:].strip()
    return txt


def _clean_alias_line(raw_aliases: str, primary_name: str) -> str:
    tokens = [tok.strip() for tok in re.split(r"[、,，/]+", raw_aliases) if tok.strip()]
    kept: List[str] = []
    seen: set[str] = set()
    p_low = primary_name.strip().lower()
    for tok in tokens:
        t_low = tok.lower()
        if t_low == p_low or t_low in seen:
            continue
        if _NUMERIC_ALIAS_RE.fullmatch(tok) or ":" in tok:
            continue
        seen.add(t_low)
        kept.append(tok)
    return "、".join(kept[:4])


def format_canonical_person_card(
    summary_text: str,
    max_chars: int = _PROFILE_PRE_INJECT_MAX_CHARS,
) -> str:
    """Format a structured A_Memorix profile snapshot into a dense, boilerplate-free person card."""
    normalized = summary_text.strip()
    if not normalized:
        return ""

    confirmed_marker = "\n\n## 已确认人物事实\n"
    confirmed_lines: List[str] = []
    body = normalized
    if confirmed_marker in normalized:
        body, confirmed_raw = normalized.split(confirmed_marker, 1)
        confirmed_lines = [ln.strip() for ln in confirmed_raw.splitlines() if ln.strip()]

    is_structured = body.startswith("# 人物画像") or "\n## " in body or body.startswith("## ")
    if not is_structured:
        if len(normalized) <= max_chars:
            return normalized
        # Pure newline-separated local facts (no structured headings): preserve identity header + newest tail lines.
        lines = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
        if len(lines) <= 1:
            return normalized[: max_chars - 1].rstrip() + "…"
        identity_prefixes = ("主称呼:", "主称呼：", "昵称:", "昵称：", "身份:", "身份：")
        head_line = ""
        tail_pool = lines
        if lines[0].startswith(identity_prefixes) and len(lines[0]) <= max_chars // 2:
            head_line = lines[0]
            tail_pool = lines[1:]
        budget = max_chars - (len(head_line) + 1 if head_line else 0)
        kept_tail: List[str] = []
        used = 0
        for ln in reversed(tail_pool):
            need = len(ln) + (1 if kept_tail else 0)
            if used + need > budget:
                if not kept_tail:
                    kept_tail.append(ln[: max(1, budget - 1)].rstrip() + "…")
                break
            kept_tail.append(ln)
            used += need
        parts = ([head_line] if head_line else []) + list(reversed(kept_tail))
        return "\n".join(parts)[:max_chars]

    primary_name = ""
    raw_aliases = ""
    intro_lines: List[str] = []
    sections: Dict[str, List[str]] = {}
    section_order: List[str] = []
    cur_section: Optional[str] = None

    for raw_ln in body.splitlines():
        ln = raw_ln.strip()
        if not ln or ln == "# 人物画像":
            continue
        if ln.startswith("## "):
            sec_name = ln[3:].strip()
            cur_section = sec_name
            if sec_name not in sections:
                sections[sec_name] = []
                section_order.append(sec_name)
            continue
        if cur_section is None:
            if ln.startswith(("人物ID:", "人物ID：")):
                continue
            if ln.startswith(("主称呼:", "主称呼：")):
                primary_name = ln.split(":", 1)[1].strip() if ":" in ln else ln.split("：", 1)[1].strip()
                continue
            if ln.startswith(("别名:", "别名：")):
                raw_aliases = ln.split(":", 1)[1].strip() if ":" in ln else ln.split("：", 1)[1].strip()
                continue
            intro_lines.append(ln)
            continue
        if cur_section in _PROFILE_SECTION_DROP:
            continue
        cleaned_bullet = _clean_profile_bullet(ln)
        if not cleaned_bullet or cleaned_bullet.lower() in _PROFILE_EMPTY_VALUES:
            continue
        if cur_section == "已确认人物事实":
            confirmed_lines.append(f"- {cleaned_bullet}")
            continue
        sections[cur_section].append(cleaned_bullet)

    header_parts: List[str] = []
    if primary_name:
        header_parts.append(f"主称呼: {primary_name}")
    cleaned_alias = _clean_alias_line(raw_aliases, primary_name) if raw_aliases else ""
    if cleaned_alias:
        header_parts.append(f"别名: {cleaned_alias}")

    confirmed_block = ""
    if confirmed_lines:
        kept_confirmed: List[str] = []
        used_c = 0
        for ln in reversed(confirmed_lines):
            item_ln = ln if ln.startswith("- ") else f"- {_clean_profile_bullet(ln)}"
            if used_c + len(item_ln) + 1 > 260 and kept_confirmed:
                break
            kept_confirmed.append(item_ln[:240])
            used_c += len(item_ln) + 1
        confirmed_block = "## 已确认人物事实\n" + "\n".join(reversed(kept_confirmed))

    reserved_tail = (len(confirmed_block) + 2) if confirmed_block else 0
    front_budget = max(0, max_chars - reserved_tail)

    front_blocks: List[str] = []
    used_front = 0

    def _append_block(block: str) -> bool:
        nonlocal used_front
        if not block:
            return False
        sep_len = 2 if front_blocks else 0
        if used_front + sep_len + len(block) > front_budget:
            return False
        front_blocks.append(block)
        used_front += sep_len + len(block)
        return True

    if header_parts:
        _append_block("\n".join(header_parts))

    if intro_lines:
        intro_text = "\n".join(intro_lines)
        rem = front_budget - used_front - (2 if front_blocks else 0)
        if rem >= 32:
            if len(intro_text) > rem:
                intro_text = intro_text[: rem - 1].rstrip() + "…"
            _append_block(intro_text)

    ordered_secs: List[str] = []
    for name in _PROFILE_SECTION_PRIORITY:
        if name in sections and sections[name]:
            ordered_secs.append(name)
    for name in section_order:
        if name not in ordered_secs and name not in _PROFILE_SECTION_DROP and name != "已确认人物事实" and sections.get(name):
            ordered_secs.append(name)

    for sec_name in ordered_secs:
        bullets = sections[sec_name]
        if not bullets:
            continue
        rem = front_budget - used_front - (2 if front_blocks else 0)
        sec_header = f"## {sec_name}"
        if rem <= len(sec_header) + 8:
            break
        bullet_cap = 95 if sec_name == "近期互动" else 140
        sec_lines = [sec_header]
        sec_len = len(sec_header)
        for b in bullets:
            b_clean = " ".join(b.split()).strip()
            if len(b_clean) > bullet_cap:
                b_clean = b_clean[: bullet_cap - 1].rstrip() + "…"
            line_str = f"- {b_clean}"
            if sec_len + 1 + len(line_str) > rem:
                if len(sec_lines) == 1 and rem - sec_len >= 20:
                    avail = rem - sec_len - 4
                    sec_lines.append(f"- {b_clean[:avail].rstrip()}…")
                break
            sec_lines.append(line_str)
            sec_len += 1 + len(line_str)
        if len(sec_lines) > 1:
            _append_block("\n".join(sec_lines))

    if confirmed_block:
        if front_blocks:
            return ("\n\n".join(front_blocks) + "\n\n" + confirmed_block)[:max_chars]
        return confirmed_block[:max_chars]
    if front_blocks:
        return "\n\n".join(front_blocks)[:max_chars]
    return normalized[: max_chars - 1].rstrip() + "…" if len(normalized) > max_chars else normalized


def _compact_profile_summary_for_inject(summary_text: str, max_chars: int = _PROFILE_PRE_INJECT_MAX_CHARS) -> str:
    """Bound person profile injection length while preserving identity header and newest confirmed facts."""
    return format_canonical_person_card(summary_text, max_chars=max_chars)


class MemoryProfileOpsMixin:
    """Mixin for person identity cleanup, profile resolution, and local summary fact sync."""

    if TYPE_CHECKING:
        _db: DatabaseManager
        _kernel: Optional[SDKMemoryKernel]
        _state: str

        def is_chat_allowed_for_memory(self, session_id: str) -> bool: ...
        _delivered_profile_hashes: Dict[Tuple[str, str], str]

        async def ingest_text(
            self,
            *,
            text: str,
            session_id: str,
            external_id: str = "",
            source_type: str = "chat_note",
            person_ids: Optional[List[str]] = None,
            participants: Optional[List[str]] = None,
            tags: Optional[List[str]] = None,
            metadata: Optional[Dict[str, Any]] = None,
        ) -> Dict[str, Any]: ...

    @staticmethod
    def _sanitize_identity_aliases_sync(metadata_store: Any, db: Optional[DatabaseManager] = None) -> int:
        """Purge placeholder aliases, cross-person cosplayed aliases, and invalid session-scoped profile artifacts."""
        removed = 0
        dirty_pids: List[str] = []
        primary_owners: Dict[str, set[str]] = {}

        if db is not None:
            with db.session(auto_commit=False) as session:
                local_rows = list(session.exec(select(PersonRecord)).all())
            for rec in local_rows:
                nick = (rec.nickname or "").strip()
                if nick and nick != rec.user_id and is_valid_identity_alias(nick):
                    primary_owners.setdefault(nick, set()).add(rec.person_id)

        with metadata_store.transaction(immediate=True) as conn:
            ident_rows = conn.execute("SELECT person_id, user_id, canonical_name FROM person_identities").fetchall()
            for pid_raw, uid_raw, cname_raw in ident_rows:
                pid = str(pid_raw or "").strip()
                uid = str(uid_raw or "").strip()
                cname = str(cname_raw or "").strip()
                if pid and cname and cname != uid and not cname.endswith(f"[{pid}]") and is_valid_identity_alias(cname):
                    primary_owners.setdefault(cname, set()).add(pid)

            rows = conn.execute("SELECT rowid, person_id, alias FROM person_identity_aliases").fetchall()
            bad_rowids: List[int] = []
            for rowid, pid_raw, alias_raw in rows:
                pid = str(pid_raw or "").strip()
                alias = str(alias_raw or "").strip()
                if not is_valid_identity_alias(alias):
                    bad_rowids.append(int(rowid))
                    continue
                owners = primary_owners.get(alias)
                if owners and pid not in owners:
                    bad_rowids.append(int(rowid))
                    if pid and pid not in dirty_pids:
                        dirty_pids.append(pid)

            for rid in bad_rowids:
                conn.execute("DELETE FROM person_identity_aliases WHERE rowid = ?", (rid,))
                removed += 1

            # Repair any legacy session-scoped person_fact paragraphs and purge invalid profile scopes.
            bad_paras = conn.execute(
                "SELECT hash, source, content, metadata FROM paragraphs "
                "WHERE source LIKE 'person_fact:%:private:%' OR source LIKE 'person_fact:%:group:%'"
            ).fetchall()
            for phash, _psrc, pcontent, pmeta_raw in bad_paras:
                m = _PERSON_FACT_PREFIX_RE.match(str(pcontent or "").strip())
                if not m:
                    continue
                true_pid = m.group(1).strip()
                if ":" not in true_pid:
                    true_pid = f"qq:{true_pid}"
                if not _is_valid_person_scope_id(true_pid):
                    continue
                try:
                    meta_obj = json.loads(pmeta_raw) if pmeta_raw else {}
                    if not isinstance(meta_obj, dict):
                        meta_obj = {}
                except Exception:
                    meta_obj = {}
                meta_obj["person_id"] = true_pid
                meta_obj["person_ids"] = [true_pid]
                meta_obj["source"] = f"person_fact:{true_pid}"
                conn.execute(
                    "UPDATE paragraphs SET source = ?, metadata = ? WHERE hash = ?",
                    (f"person_fact:{true_pid}", json.dumps(meta_obj, ensure_ascii=False), str(phash)),
                )
                removed += 1
                if true_pid not in dirty_pids:
                    dirty_pids.append(true_pid)

            for table in (
                "person_profile_snapshots",
                "person_profile_overrides",
                "person_profile_alias_overrides",
                "person_profile_refresh_queue",
            ):
                pid_rows = conn.execute(f"SELECT DISTINCT person_id FROM {table}").fetchall()
                for (raw_pid,) in pid_rows:
                    pid_token = str(raw_pid or "").strip()
                    if not _is_valid_person_scope_id(pid_token):
                        cur = conn.execute(f"DELETE FROM {table} WHERE person_id = ?", (pid_token,))
                        removed += max(0, int(cur.rowcount or 0))

            for pid in dirty_pids:
                if _is_valid_person_scope_id(pid):
                    metadata_store.enqueue_person_profile_refresh(
                        person_id=pid,
                        reason="sanitize_cross_person_alias",
                        conn=conn,
                    )

        if db is not None and primary_owners:
            with db.session() as session:
                for rec in session.exec(select(PersonRecord)).all():
                    try:
                        cur_aliases = json.loads(rec.aliases_json or "[]")
                    except Exception:
                        cur_aliases = []
                    if not isinstance(cur_aliases, list):
                        continue
                    cleaned_aliases = [
                        a
                        for a in cur_aliases
                        if isinstance(a, str)
                        and a.strip()
                        and not (a.strip() in primary_owners and rec.person_id not in primary_owners[a.strip()])
                    ]
                    if cleaned_aliases != cur_aliases:
                        rec.aliases_json = json.dumps(cleaned_aliases, ensure_ascii=False)
                        session.add(rec)
                        removed += len(cur_aliases) - len(cleaned_aliases)

        return removed

    async def get_person_profile(
        self,
        person_query: str,
        *,
        session_id: str = "",
        allow_refresh: bool = True,
        context_text: str = "",
    ) -> Dict[str, Any]:
        if session_id and not self.is_chat_allowed_for_memory(session_id):
            return {"ok": False, "filtered": True}
        query = person_query.strip()
        if not query:
            return {"ok": False, "error": "person_query 不能为空"}

        local_info = await asyncio.to_thread(self._lookup_local_person_sync, query)
        resolved_person_id = local_info["person_id"] if local_info else query

        kernel_profile: Dict[str, Any] = {}
        if self._kernel is not None and self._state == "ready":
            try:
                if hasattr(self._kernel, "memory_profile_admin"):
                    raw = await self._kernel.memory_profile_admin(
                        action="query", person_id=resolved_person_id, chat_id=session_id,
                        allow_refresh=allow_refresh, context_text=context_text[:1000], limit=4,
                    )
                    if raw.get("disabled") or raw.get("person_id") != resolved_person_id:
                        return {"ok": False, "filtered": True}
                    if raw.get("success"):
                        candidates = [] if raw.get("has_manual_override") else [
                            c["text"] for c in raw.get("uncertain_candidates", []) if isinstance(c, dict)
                        ]
                        content = str(raw.get("profile_text") or "")
                        if candidates and not content:
                            content = build_structured_profile_text(person_id=resolved_person_id)
                        raw["summary"] = build_profile_injection_text(
                            content, uncertain_candidates=candidates, include_uncertain_fallback=False,
                        )
                    else:
                        raw = {}
                else:
                    raw = await self._kernel.get_person_profile(
                        person_id=resolved_person_id, chat_id=session_id, allow_refresh=allow_refresh,
                    )
                if isinstance(raw, dict):
                    kernel_profile = raw
            except Exception as exc:
                logger.warning("A_Memorix 读取人物画像失败（%s）", type(exc).__name__)

        kernel_summary = str(kernel_profile.get("summary") or "").strip()
        local_summary = str(local_info["profile_summary"]).strip() if local_info else ""
        if local_summary and local_summary not in kernel_summary:
            combined_summary = (
                f"{kernel_summary}\n\n## 已确认人物事实\n{local_summary}" if kernel_summary else local_summary
            )
        else:
            combined_summary = kernel_summary or local_summary

        if kernel_profile.get("legacy_context"):
            combined_summary += "\n\n## 同会话旧摘要（未核验归属，不能作为本人事实）\n" + "\n".join(
                kernel_profile["legacy_context"]
            )
        resolved_pid = str(kernel_profile.get("person_id") or resolved_person_id)
        local_uid = local_info["user_id"] if local_info else ""
        local_nick = local_info["nickname"] if local_info else ""
        safe_card = local_info["safe_cardname"] if local_info else ""
        kernel_name = str(kernel_profile.get("person_name") or "").strip()
        snap_main = _extract_snapshot_primary_name(kernel_summary, resolved_pid)
        non_num_nick = local_nick if (local_nick and local_nick != local_uid) else ""
        non_num_kernel = kernel_name if (kernel_name and kernel_name not in (local_uid, resolved_pid)) else ""
        non_num_snap = snap_main if (snap_main and snap_main != local_uid) else ""
        person_name = (
            safe_card
            or non_num_nick
            or non_num_kernel
            or non_num_snap
            or local_nick
            or kernel_name
            or snap_main
            or resolved_pid
        )

        return {
            "ok": True,
            "person_id": resolved_pid,
            "person_name": person_name,
            "nickname": local_nick if local_info else (kernel_name or snap_main or query),
            "cardname": safe_card,
            "summary": combined_summary,
            "has_manual_override": bool(kernel_profile.get("has_manual_override")),
            "traits": list(kernel_profile.get("traits") or []),
            "evidence": list(kernel_profile.get("evidence") or [])[:8],
        }

    def _lookup_local_person_sync(self, query: str) -> Optional[Dict[str, str]]:
        with self._db.session(auto_commit=False) as session:
            direct = session.get(PersonRecord, query)
            if direct is None and not query.startswith("qq:"):
                direct = session.get(PersonRecord, f"qq:{query}")
            if direct is None and ":" not in query:
                stmt = select(PersonRecord).where(
                    (PersonRecord.nickname == query) | (PersonRecord.cardname == query) | (PersonRecord.user_id == query)
                )
                candidates = list(session.exec(stmt).all())
                if candidates:
                    exact = [row for row in candidates if row.user_id == query]
                    named = [row for row in candidates if row.nickname == query]
                    if len(exact or named or candidates) != 1:
                        return None
                    candidates = exact or named or candidates
                    direct = candidates[0]
            if direct is None:
                return None
            raw_card = (direct.cardname or "").strip()
            safe_card = raw_card
            if raw_card and raw_card != (direct.nickname or "").strip():
                owner = session.exec(
                    select(PersonRecord.person_id).where(
                        PersonRecord.person_id != direct.person_id,
                        PersonRecord.nickname == raw_card,
                    )
                ).first()
                if owner is not None:
                    safe_card = ""
            return {
                "person_id": direct.person_id,
                "user_id": direct.user_id,
                "nickname": direct.nickname,
                "cardname": direct.cardname,
                "safe_cardname": safe_card,
                "profile_summary": direct.profile_summary,
            }

    async def save_person_fact(
        self,
        *,
        person_id: str,
        fact: str,
        session_id: str = "",
        nickname: str = "",
        source_rows: Optional[List[int]] = None,
        document_task_id: str = "",
        document_text: str = "",
        source_line: object = None,
    ) -> Dict[str, Any]:
        """手动事实沿用原本地记录。学习结果仅写证据账本，不抬升为已确认事实。"""
        cleaned_fact = " ".join(fact.split())
        cleaned_pid = person_id.strip()
        if not cleaned_fact or not cleaned_pid:
            return {"ok": False, "error": "person_id 和 fact 不能为空"}
        if ":" not in cleaned_pid:
            cleaned_pid = f"qq:{cleaned_pid}"
        if not _is_valid_person_scope_id(cleaned_pid):
            return {"ok": False, "error": f"无效的人物 ID（不能使用会话 ID）: {cleaned_pid}"}

        if source_rows is not None or document_task_id:
            if self._kernel is None or self._state != "ready" or self._kernel.metadata_store is None:
                return {"ok": False, "error": "memory_unavailable"}
            if not self.is_chat_allowed_for_memory(session_id):
                return {"ok": False, "filtered": True}
            if document_task_id:
                # 文档中的第三人称描述最多只能定位原句，无法替代本人消息。
                lines = document_text.splitlines()
                possible = [n for n, text in enumerate(lines, 1) if cleaned_fact in " ".join(text.split())]
                if source_line is None and len(possible) == 1:
                    source_line = possible[0]
                if type(source_line) is not int or source_line not in possible:
                    return {"ok": False, "error": "document_source_unverified"}
                evidence_type, evidence_id = "learning_task", document_task_id
                metadata = {"chat_id": session_id, "person_ids": [cleaned_pid], "source_line": source_line}
            else:
                metadata = await asyncio.to_thread(
                    source_for_writeback, cleaned_pid, session_id, cleaned_fact, source_rows or [],
                )
                if not metadata:
                    return {"ok": False, "error": "attribution_unverified"}
                evidence_type, evidence_id = "message", metadata["evidence_message_ids"][0]
            identity = json.dumps([session_id, evidence_type, evidence_id, cleaned_fact], ensure_ascii=False)
            claim = await asyncio.to_thread(
                self._kernel.metadata_store.upsert_fact_claim, scope_type="person", scope_id=cleaned_pid,
                fact_key="statement:" + sha256(identity.encode()).hexdigest(), value_text=cleaned_fact,
                authority="summary_derived", stability="uncertain", profile_section="uncertain_notes",
                evidence_type=evidence_type, evidence_id=evidence_id, evidence_metadata=metadata,
                reason="learned_person_fact",
            )
            return {"ok": True, "claim_id": claim["claim_id"], "confirmed": False}

        def _update_person_sync() -> str:
            with self._db.session() as session:
                rec = session.get(PersonRecord, cleaned_pid)
                if rec is None:
                    platform, uid = cleaned_pid.split(":", 1)
                    rec = PersonRecord(
                        person_id=cleaned_pid,
                        platform=platform,
                        user_id=uid,
                        nickname=nickname or uid,
                        profile_summary=cleaned_fact,
                        updated_at=time.time(),
                    )
                    session.add(rec)
                    return rec.nickname
                if nickname and not rec.nickname:
                    rec.nickname = nickname
                existing_lines = [line.strip() for line in (rec.profile_summary or "").splitlines() if line.strip()]
                if cleaned_fact not in existing_lines:
                    existing_lines.append(cleaned_fact)
                    rec.profile_summary = "\n".join(existing_lines[-30:])
                rec.updated_at = time.time()
                session.add(rec)
                return rec.nickname or nickname or rec.user_id

        display_nick = await asyncio.to_thread(_update_person_sync)
        if self._kernel is not None and self._state == "ready":
            await self.ingest_text(
                text=f"[人物事实] {display_nick}({cleaned_pid})：{cleaned_fact}",
                session_id=session_id or "global:person_facts",
                source_type="person_fact",
                person_ids=[cleaned_pid],
                participants=[display_nick],
                tags=["person_fact", cleaned_pid],
                metadata={"person_id": cleaned_pid, "person_ids": [cleaned_pid]},
            )
        return {"ok": True, "person_id": cleaned_pid, "nickname": display_nick, "fact": cleaned_fact}

    @staticmethod
    def _normalize_person_fact_item(raw_pid: str, raw_content: str) -> Optional[Tuple[str, List[List[str]], str]]:
        pid = str(raw_pid or "").strip()
        raw_text = str(raw_content or "").strip()
        if not raw_text:
            return None
        m = _PERSON_FACT_PREFIX_RE.match(raw_text)
        raw_fact = ""
        if m:
            if not _is_valid_person_scope_id(pid):
                pid = m.group(1).strip()
            raw_fact = m.group(2).strip()
        if not _is_valid_person_scope_id(pid):
            return None
        if ":" not in pid:
            pid = f"qq:{pid}"

        seqs: List[List[str]] = []
        collapsed_content = " ".join(raw_text.split())
        if collapsed_content:
            seqs.append([collapsed_content])
        content_lines = [" ".join(ln.split()) for ln in raw_text.splitlines() if ln.strip()]
        if len(content_lines) > 1 and content_lines not in seqs:
            seqs.append(content_lines)

        collapsed_fact = " ".join(raw_fact.split()) if raw_fact else ""
        if collapsed_fact and [collapsed_fact] not in seqs:
            seqs.append([collapsed_fact])
        if raw_fact:
            fact_lines = [" ".join(ln.split()) for ln in raw_fact.splitlines() if ln.strip()]
            if len(fact_lines) > 1 and fact_lines not in seqs:
                seqs.append(fact_lines)

        restore_line = collapsed_fact or collapsed_content
        return (pid, seqs, restore_line)

    def prune_person_facts_from_local_summary_sync(self, items: Sequence[Tuple[str, str]]) -> int:
        """Remove deleted A_Memorix person_fact lines (single-line or legacy contiguous multi-line) from local summary."""
        seqs_by_pid: Dict[str, List[List[str]]] = {}
        for raw_pid, raw_content in items:
            parsed = self._normalize_person_fact_item(raw_pid, raw_content)
            if parsed is None:
                continue
            pid, seqs, _ = parsed
            bucket = seqs_by_pid.setdefault(pid, [])
            for seq in seqs:
                if seq not in bucket:
                    bucket.append(seq)

        if not seqs_by_pid:
            return 0

        removed_total = 0
        with self._db.session() as session:
            for pid, target_seqs in seqs_by_pid.items():
                rec = session.get(PersonRecord, pid)
                if rec is None or not rec.profile_summary:
                    continue
                ordered_seqs = sorted(target_seqs, key=len, reverse=True)
                old_lines = [" ".join(ln.split()) for ln in rec.profile_summary.splitlines() if ln.strip()]
                n = len(old_lines)
                remove_mask = [False] * n
                for idx in range(n):
                    for seq in ordered_seqs:
                        k = len(seq)
                        if idx + k <= n and old_lines[idx : idx + k] == seq:
                            for j in range(idx, idx + k):
                                remove_mask[j] = True
                new_lines = [ln for idx, ln in enumerate(old_lines) if not remove_mask[idx]]
                if len(new_lines) != len(old_lines):
                    removed_total += len(old_lines) - len(new_lines)
                    rec.profile_summary = "\n".join(new_lines)
                    rec.updated_at = time.time()
                    session.add(rec)
                    for k in [key for key in self._delivered_profile_hashes if key[1] == pid]:
                        self._delivered_profile_hashes.pop(k, None)
        return removed_total

    def restore_person_facts_to_local_summary_sync(self, items: Sequence[Tuple[str, str]]) -> int:
        """Idempotently restore person_fact lines back into local persons.profile_summary on delete undo."""
        facts_by_pid: Dict[str, List[str]] = {}
        for raw_pid, raw_content in items:
            parsed = self._normalize_person_fact_item(raw_pid, raw_content)
            if parsed is None:
                continue
            pid, _, fact_line = parsed
            if fact_line:
                facts_by_pid.setdefault(pid, []).append(fact_line)

        if not facts_by_pid:
            return 0

        restored_total = 0
        with self._db.session() as session:
            for pid, to_add in facts_by_pid.items():
                rec = session.get(PersonRecord, pid)
                if rec is None:
                    continue
                lines = [" ".join(ln.split()) for ln in (rec.profile_summary or "").splitlines() if ln.strip()]
                changed = False
                for fact_line in to_add:
                    if fact_line not in lines:
                        lines.append(fact_line)
                        restored_total += 1
                        changed = True
                if changed:
                    rec.profile_summary = "\n".join(lines[-30:])
                    rec.updated_at = time.time()
                    session.add(rec)
                    for k in [key for key in self._delivered_profile_hashes if key[1] == pid]:
                        self._delivered_profile_hashes.pop(k, None)
        return restored_total
