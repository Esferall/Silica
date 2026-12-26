"""Read-only turn-level baseline & A/B evaluator for Silica anti-slop metrics.

Computes pragmatic action-family and bubble-structure metrics over logical reply
turns in `data/app.sqlite3`, stratified by chat type (group vs private) and
turn obligation class (LIGHT vs PROTECTED/UNKNOWN).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import argparse
import json
import re
import sqlite3

_MEDIA_PLACEHOLDER_PREFIXES = ("[表情包:", "[图片", "[动画表情", "[语音", "[文件")

_OPENER_JUDGE_RE = re.compile(
    r"^(?:确实[，,。！! ]|确实$|一针见血|一把成神|有一说一|不得不说|讲道理|好家伙|只能说|不愧是|笑死[，, ]|合着|不是[，,]|这(?:构图|波|画面|设定|还原度|操作)确实)"
)
_TAIL_AGREE_HOOK_RE = re.compile(
    r"(?:了是吧|是吧|对吧|够.{1,6}了吧|及格了吧|怎么样[？?]?|要不要.{1,12}(?:试试|整一张|来一张)[？?]?|试试[？?]|开开眼[？?]|信吗[？?]?)$"
)
_REAL_QUESTION_RE = re.compile(
    r"(?:哪(?:个|张|里|边|本|章)|什么(?:时候|意思|样)|怎么(?:弄|改|配|设|跑)|为什么|多少|几(?:张|个|点)|是不是指|要哪|选哪).*[？?]$"
)
_INTENSIFIER_FRAMES: Dict[str, re.Pattern[str]] = {
    "直接把/给...": re.compile(r"直接(?:把|给|触发|涂成|拉满|封神|焊死)"),
    "连...都...": re.compile(r"连.{1,18}都"),
    "跟/像...似的": re.compile(r"(?:跟|像).{2,20}似的"),
    "这波...": re.compile(r"这波"),
}
_CAUSAL_RECAP_RE = re.compile(r"(?:是因为|平时光|原本|本来|之所以|结果.{1,15}(?:直接|成了|变成)|反而比)")
_PROTECTED_USER_RE = re.compile(
    r"(?:```|报错|异常|日志|Traceback|Exception|怎么|为什么|如何|帮我|看看|查一下|搜一下|参数|配置|模型|画一张|生图|来一张|不对|错了|别用|不要)"
)


@dataclass
class ReplyTurnSample:
    session_id: str
    chat_type: str
    first_msg_id: int
    last_msg_id: int
    timestamp: float
    prev_user_text: str
    gate_class: str  # LIGHT | PROTECTED | UNKNOWN
    text_bubbles: List[str]
    has_emoji_bubble: bool


def classify_user_context(prev_user_text: str) -> str:
    txt = prev_user_text.strip()
    if not txt:
        return "UNKNOWN"
    if _PROTECTED_USER_RE.search(txt) or ("?" in txt or "？" in txt) and len(txt) >= 8:
        return "PROTECTED"
    if len(txt) <= 45:
        return "LIGHT"
    return "UNKNOWN"


def load_reply_turns(
    db_path: Path,
    *,
    min_msg_id: int = 0,
    max_msg_id: int = 0,
    session_ids: Sequence[str] = ("qq:group:2000000001", "qq:private:1000000001"),
    per_session_scan_limit: int = 2500,
) -> List[ReplyTurnSample]:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        turns: List[ReplyTurnSample] = []
        for sid in session_ids:
            clauses = ["session_id = ?", "event_kind = 'message'"]
            params: List[Any] = [sid]
            if min_msg_id > 0:
                clauses.append("id >= ?")
                params.append(min_msg_id)
            if max_msg_id > 0:
                clauses.append("id <= ?")
                params.append(max_msg_id)
            params.append(per_session_scan_limit)
            sql = (
                f"SELECT id, is_self, plain_text, timestamp FROM messages "
                f"WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?"
            )
            rows = list(reversed(conn.execute(sql, params).fetchall()))
            chat_type = "group" if ":group:" in sid else "private"
            cur_self: List[sqlite3.Row] = []
            prev_user = ""

            def _flush(
                buf: List[sqlite3.Row],
                u_txt: str,
                cur_sid: str = sid,
                cur_ct: str = chat_type,
            ) -> None:
                if not buf:
                    return
                texts: List[str] = []
                has_emoji = False
                for item in buf:
                    raw = (item["plain_text"] or "").strip()
                    if not raw:
                        continue
                    if raw.startswith("[表情包:"):
                        has_emoji = True
                        continue
                    if any(raw.startswith(p) for p in _MEDIA_PLACEHOLDER_PREFIXES):
                        continue
                    texts.append(raw)
                if not texts:
                    return
                turns.append(
                    ReplyTurnSample(
                        session_id=cur_sid,
                        chat_type=cur_ct,
                        first_msg_id=int(buf[0]["id"]),
                        last_msg_id=int(buf[-1]["id"]),
                        timestamp=float(buf[-1]["timestamp"] or 0.0),
                        prev_user_text=u_txt,
                        gate_class=classify_user_context(u_txt),
                        text_bubbles=texts,
                        has_emoji_bubble=has_emoji,
                    )
                )

            for r in rows:
                txt = (r["plain_text"] or "").strip()
                if not r["is_self"]:
                    if cur_self:
                        _flush(cur_self, prev_user)
                        cur_self = []
                    if txt:
                        prev_user = txt
                else:
                    if not txt:
                        continue
                    if cur_self and (float(r["timestamp"] or 0.0) - float(cur_self[-1]["timestamp"] or 0.0) > 25.0):
                        _flush(cur_self, prev_user)
                        cur_self = []
                    cur_self.append(r)
            if cur_self:
                _flush(cur_self, prev_user)
        turns.sort(key=lambda t: t.first_msg_id)
        return turns
    finally:
        conn.close()


def summarize_slice(turns: Sequence[ReplyTurnSample]) -> Dict[str, Any]:
    n = len(turns)
    if n == 0:
        return {"turns": 0}
    total_bubbles = sum(len(t.text_bubbles) for t in turns)
    total_chars = sum(sum(len(b) for b in t.text_bubbles) for t in turns)
    b1 = sum(1 for t in turns if len(t.text_bubbles) == 1)
    b3p = sum(1 for t in turns if len(t.text_bubbles) >= 3)
    glued_long = sum(
        1
        for t in turns
        if any(len(b) > 38 and "```" not in b and "http" not in b for b in t.text_bubbles)
    )

    opener_hits = 0
    tail_hook_hits = 0
    real_q_hits = 0
    frame_hits = 0
    triad_hits = 0
    lexical_zhijie = 0
    lexical_queshi = 0

    for t in turns:
        first_b = t.text_bubbles[0]
        last_b = t.text_bubbles[-1]
        joined = "\n".join(t.text_bubbles)
        op = bool(_OPENER_JUDGE_RE.search(first_b))
        real_q = bool(_REAL_QUESTION_RE.search(last_b))
        th = (not real_q) and bool(_TAIL_AGREE_HOOK_RE.search(last_b))
        fr = any(pat.search(joined) for pat in _INTENSIFIER_FRAMES.values())
        recap = bool(_CAUSAL_RECAP_RE.search(joined))

        opener_hits += int(op)
        real_q_hits += int(real_q)
        tail_hook_hits += int(th)
        frame_hits += int(fr)
        lexical_zhijie += int("直接" in joined)
        lexical_queshi += int("确实" in joined)

        if len(t.text_bubbles) >= 3 and ((op and (recap or th)) or (recap and th)):
            triad_hits += 1

    def _pct(v: int) -> float:
        return round(v * 100.0 / n, 2)

    return {
        "turns": n,
        "first_msg_id": turns[0].first_msg_id,
        "last_msg_id": turns[-1].last_msg_id,
        "avg_bubbles": round(total_bubbles / n, 2),
        "avg_chars": round(total_chars / n, 1),
        "single_bubble_pct": _pct(b1),
        "bubbles_3plus_pct": _pct(b3p),
        "opener_judge_pct": _pct(opener_hits),
        "tail_agree_hook_pct": _pct(tail_hook_hits),
        "real_question_pct": _pct(real_q_hits),
        "intensifier_frame_pct": _pct(frame_hits),
        "triad_approx_pct": _pct(triad_hits),
        "glued_gt38_pct": _pct(glued_long),
        "lexical_zhijie_pct": _pct(lexical_zhijie),
        "lexical_queshi_pct": _pct(lexical_queshi),
    }


def evaluate(
    db_path: Path,
    *,
    min_msg_id: int = 0,
    max_msg_id: int = 0,
    limit_turns: int = 0,
) -> Dict[str, Any]:
    turns = load_reply_turns(db_path, min_msg_id=min_msg_id, max_msg_id=max_msg_id)
    if limit_turns > 0 and len(turns) > limit_turns:
        turns = turns[-limit_turns:]
    groups: List[Tuple[str, Sequence[ReplyTurnSample]]] = [
        ("all", turns),
        ("group_all", [t for t in turns if t.chat_type == "group"]),
        ("group_light", [t for t in turns if t.chat_type == "group" and t.gate_class == "LIGHT"]),
        ("private_all", [t for t in turns if t.chat_type == "private"]),
        ("private_light", [t for t in turns if t.chat_type == "private" and t.gate_class == "LIGHT"]),
        ("protected_all", [t for t in turns if t.gate_class == "PROTECTED"]),
    ]
    return {
        "filter": {"min_msg_id": min_msg_id, "max_msg_id": max_msg_id, "limit_turns": limit_turns},
        "slices": {name: summarize_slice(sub) for name, sub in groups},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate turn-level anti-slop metrics on app.sqlite3")
    parser.add_argument("--db", type=Path, default=Path("data/app.sqlite3"))
    parser.add_argument("--min-msg-id", type=int, default=0)
    parser.add_argument("--max-msg-id", type=int, default=0)
    parser.add_argument("--limit-turns", type=int, default=0)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    report = evaluate(
        args.db,
        min_msg_id=args.min_msg_id,
        max_msg_id=args.max_msg_id,
        limit_turns=args.limit_turns,
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
