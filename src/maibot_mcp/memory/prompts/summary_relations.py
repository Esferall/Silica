"""Single-turn summary output and source-backed chat relation validation."""
from __future__ import annotations

import json
import re
from typing import Any

from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import MessageRecord

RELATION_RULE = (
    'relations 最多 6 条。每条格式 {"subject":"原文主语","predicate":"原文谓语",'
    '"object":"原文宾语","source_line":整数行号}。只取真人在 [#行号] 中明确陈述、值得记住的事实。'
    '三个字段顺次连读必须还原原句，第一人称保留“我”。排除机器人、黑名单、扮演、提问、否定、'
    '猜测和转述。没有可靠关系时返回 []。'
)


class SummaryBatchError(ValueError):
    """At least one chat returned a malformed result. Its cursor remains unchanged."""


def parse_summary_reply(raw: str) -> tuple[str, list[Any]]:
    """旧版纯文本仍可用。损坏的结构化响应不能作为正文写入并推进游标。"""
    text = re.sub(r"<think>.*?</think>", "", raw, flags=re.S | re.I).strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:]).strip()
    if not text.startswith("{"):
        if not text:
            raise ValueError("摘要正文为空")
        return text, []
    data = json.loads(text)
    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("结构化摘要缺少正文")
    relations = data.get("relations")
    return summary.strip(), relations if isinstance(relations, list) else []


def _statement(text: str) -> str:
    return re.sub(r"\s+", "", text).rstrip("。.!！")


def verify_relations(
    db: DatabaseManager,
    session_id: str,
    proposed: list[Any],
    line_ids: dict[int, int],
    excluded: set[str],
    allow_personal: bool,
) -> list[dict[str, Any]]:
    """行号只引用宿主保留的映射。提交后重新核对原消息及其撤回、会话、身份和领域。"""
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    with db.session(auto_commit=False) as session:
        for item in proposed[:24]:
            if not isinstance(item, dict):
                continue
            line = item.get("source_line")
            if type(line) is not int or line <= 0 or not line_ids.get(line):
                continue
            terms = [item.get(field) for field in ("subject", "predicate", "object")]
            if not all(isinstance(term, str) and 1 <= len(term.strip()) <= 64 for term in terms):
                continue
            subject, predicate, obj = (str(term).strip() for term in terms)
            if len(predicate) > 16 or subject == obj:
                continue
            row = session.get(MessageRecord, line_ids[line])
            if (
                row is None or row.session_id != session_id or row.recalled or row.is_self
                or row.domain != "real_chat" or row.is_command or row.event_kind != "message"
                or not row.sender_id or row.sender_id in excluded or f"qq:{row.sender_id}" in excluded
            ):
                continue
            sentence = _statement(subject + predicate + obj)
            if re.search(r"[?？\n]|可能|假如|如果|据说|好像|也许|猜测|不属于|不是|没有|吗$|么$", sentence):
                continue
            if not any(sentence == _statement(part) for part in re.split(r"[。！!\n]", row.plain_text)):
                continue
            if subject == "我":
                if not allow_personal:
                    continue
                subject = (row.sender_card or row.sender_name).strip()
                if not subject:
                    continue
            if subject in {"你", "他", "她", "它", "我们", "他们"} or obj in {"我", "你", "他", "她", "它"}:
                continue
            key = (subject.lower(), predicate.lower(), obj.lower())
            if key in seen:
                continue
            seen.add(key)
            found.append({
                "subject": subject, "predicate": predicate, "object": obj,
                "source_line": line, "message_db_id": row.id,
            })
            if len(found) == 6:
                break
    return found
