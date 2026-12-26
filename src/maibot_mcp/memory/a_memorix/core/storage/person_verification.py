"""按上游人物归属规则核对 Silica 的原始消息，读取时复核，不回写历史段落。"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Tuple

from sqlmodel import col, select

from maibot_mcp.core.models import MessageRecord
from maibot_mcp.memory.host_ports import get_db_session, get_person_id, is_bot_self
from maibot_mcp.onebot.models import parse_session_id


def bindings(row: Dict[str, Any]) -> List[str]:
    meta = row.get("metadata") or {}
    value = meta.get("person_ids")
    people = list(value) if isinstance(value, list) else [value] if isinstance(value, str) else []
    if meta.get("person_id"):
        people.append(meta["person_id"])
    identity_names = meta.get("identity_bindings")
    if isinstance(identity_names, dict):
        people.extend(str(item["person_id"]) for item in identity_names.values()
                      if isinstance(item, dict) and item.get("person_id"))
    for source in (row.get("source"), meta.get("source")):
        if isinstance(source, str) and source.startswith("person_fact:"):
            people.append(source.removeprefix("person_fact:"))
    return list(dict.fromkeys(str(pid) for pid in people if pid))


def facts(row: Dict[str, Any]) -> List[str]:
    texts = (row.get("metadata") or {}).get("dedup_fact_texts")
    if texts is None:
        return [row["content"]]
    return [text for text in texts if isinstance(text, str) and text] if isinstance(texts, list) else []


def expected_statement(fact: str, name: str, *, target_bound: bool = False) -> str:
    # 只自动核验单句、逐字对应的第一人称陈述。转述、引文和模型改写保留待核验。
    text = fact.strip().rstrip("。.!！")
    prefixes = (name, "我", "他", "她") if target_bound else (name, "我")
    for prefix in prefixes:
        if prefix and text.startswith(prefix):
            text = text[len(prefix) :]
            break
    if text.endswith(("吗", "么", "吧", "呢")):
        return ""
    if re.fullmatch(
        r"(?:喜欢|不喜欢|爱吃|不吃|住在|来自|擅长|是|每周|养了|最近在|最近买了|收藏|正在|在学|使用|毕业于|就读于|工作于)[\w\u3400-\u9fff]{1,64}|对\w{1,48}过敏",
        text,
    ):
        return "我" + text
    if re.fullmatch(r"I (?:like|love|live in|am from|am allergic to|have) [\w -]{1,64}", text):
        return text
    if re.fullmatch(r"私は\w{1,48}(?:が好きです|に住んでいます|出身です)", text):
        return text
    return ""


def _message_text(row: MessageRecord) -> str:
    if (row.event_kind != "message" or row.domain != "real_chat" or row.is_self or row.recalled
            or row.is_notify or row.is_command or row.clear_context_marker or row.reply_to_msg_id
            or not row.sender_id or not row.platform_msg_id or len(row.plain_text) > 16384):
        return ""
    try:
        segments = json.loads(row.segments_json)
        media = json.loads(row.media_json)
    except (TypeError, ValueError):
        return ""
    if media or not isinstance(segments, list):
        return ""
    if segments:
        if len(segments) != 1 or not isinstance(segments[0], dict) or segments[0].get("type") != "text":
            return ""
        data = segments[0].get("data")
        if not isinstance(data, dict) or str(data.get("text", "")).strip() != row.plain_text.strip():
            return ""
    return row.plain_text.strip().rstrip("。.!！")


def inspect_source(
    row: Dict[str, Any], pid: str, fact: str, supplement: str = "[]", *, canonical_name: str = ""
) -> Tuple[str, str]:
    """只使用库内同一会话的消息 ID。重复 ID、撤回、转述和混合消息均不能证明归属。"""
    meta = row["metadata"] or {}
    ids = json.loads(supplement) or meta.get("evidence_message_ids") or []
    chat = str(meta.get("chat_id") or "")
    name = str(meta.get("person_name") or "")
    declared = meta.get("identity_bindings")
    for canonical, binding in declared.items() if isinstance(declared, dict) else ():
        if isinstance(binding, dict) and binding.get("person_id") == pid:
            name = str(canonical)
            break
    statement = expected_statement(fact, name, target_bound=meta.get("writeback_source") == "memory_flow_service")
    if (not statement or not isinstance(ids, list) or not 0 < len(ids) <= 256
            or not all(isinstance(i, str) and i for i in ids)
            or row.get("is_deleted") or meta.get("domain", "real_chat") != "real_chat"):
        return "insufficient", ""
    try:
        platform, kind, target = parse_session_id(chat)
    except ValueError:
        return "insufficient", ""
    if meta.get("platform", platform) != platform or (kind == "private" and get_person_id(platform, target) != pid):
        return "conflict", "scope"
    with get_db_session(auto_commit=False) as session:
        messages = session.exec(select(MessageRecord).where(
            MessageRecord.session_id == chat, col(MessageRecord.platform_msg_id).in_(ids),
        ).limit(len(set(ids)) + 1)).all()
        if len(messages) != len(set(ids)) or {msg.platform_msg_id for msg in messages} != set(ids):
            return "insufficient", "missing_or_duplicate_message"
        matches = []
        for msg in messages:
            if _message_text(msg) != statement or is_bot_self(platform, msg.sender_id):
                continue
            author = get_person_id(platform, msg.sender_id)
            if author != pid:
                return "conflict", "sender"
            if (name and fact.startswith(name) and name != canonical_name and
                    name.removesuffix(f" [{pid}]") not in {msg.sender_name, msg.sender_card, msg.sender_id}):
                return "insufficient", "unconfirmed_subject_name"
            matches.append((author, msg.platform_msg_id, platform, msg.sender_id))
    if not matches:
        return "insufficient", ""
    return "verified", json.dumps(sorted(matches), ensure_ascii=False)


def source_for_writeback(pid: str, chat: str, fact: str, db_ids: List[int]) -> Dict[str, Any]:
    """由宿主排队时冻结的行号取回原话，绝不接受模型自报的消息 ID、昵称或会话。"""
    if not db_ids or len(db_ids) > 256 or len(set(db_ids)) != len(db_ids):
        return {}
    platform, _, _ = parse_session_id(chat)
    with get_db_session(auto_commit=False) as session:
        messages = session.exec(select(MessageRecord).where(
            MessageRecord.session_id == chat, col(MessageRecord.id).in_(db_ids),
        )).all()
        if len(messages) != len(db_ids):
            return {}
        matched = []
        for msg in messages:
            text = _message_text(msg)
            if not text:
                continue
            for name in (msg.sender_name, msg.sender_card, msg.sender_id):
                if expected_statement(fact, name, target_bound=True) == text:
                    matched.append((msg.platform_msg_id, name))
                    break
    # 老任务没有 source_line 时，只有冻结窗口中唯一的逐字原句可以证明归属。
    if len(matched) != 1:
        return {}
    key, name = matched[0]
    meta = {"person_ids": [pid], "person_name": name, "platform": platform,
            "chat_id": chat, "writeback_source": "memory_flow_service", "evidence_message_ids": [key]}
    return meta if inspect_source({"metadata": meta}, pid, fact)[0] == "verified" else {}
