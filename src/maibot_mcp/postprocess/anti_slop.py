"""Dynamic anti-slop telemetry radar, 3-state obligation gate, and expression hygiene.

Implements the co-designed Silica anti-slop architecture:
1. Zero-LLM `<1ms` 3-state batch obligation gate (`PROTECTED` / `LIGHT` / `UNKNOWN`).
2. Per-session Outbound Slop Radar (`W=20` logical text reply turns) tracking
   pragmatic action families rather than static word bans, with hysteresis cooldown
   and positive single-turn `turn_posture` micro-moves (`0` extra tokens when clean).
3. Per-session expression exposure tracker + uncurated stock-cliché filter.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Deque, Dict, FrozenSet, Iterable, List, Literal, Optional, Sequence, Set, Tuple

import re
import time

from maibot_mcp.core.config import AntiSlopConfig
from maibot_mcp.onebot.models import InboundEvent

GateClass = Literal["PROTECTED", "LIGHT", "UNKNOWN"]
PostureMove = Literal["LAND_ON_POINT", "DETAIL_REACTION", "SNAP_JUDGMENT", "STOP_WHEN_DONE", "PLAIN_DIRECT"]

_MEDIA_PLACEHOLDER_PREFIXES = ("[表情包:", "[图片", "[动画表情", "[语音", "[文件")
_LEADING_MENTION_RE = re.compile(r"^(?:@\S+\s+)+")

# Pragmatic action-family detectors (used on outbound bot text bubbles only)
_OPENER_JUDGE_RE = re.compile(
    r"^(?:确实[，,。！! ]|确实$|一针见血|一把成神|有一说一|不得不说|讲道理|好家伙|只能说|不愧是|笑死[，, ]|"
    r"合着|敢情|草[，,！! ]|行行行|好好好|破案了|大实话|不是[，,]|这(?:构图|波|画面|设定|还原度|操作)确实)"
)
_RHETORICAL_SHIBA_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]{2,}(?<!不)是吧[？?！!…~～]*$")
_TAIL_AGREE_HOOK_RE = re.compile(
    r"(?:(?:[\u4e00-\u9fffA-Za-z0-9]{2,}(?<!不)是吧|对吧|够.{1,6}了吧|及格了吧|总?行了吧|满意了吧|怎么样|信吗)[？?！!…~～]*|"
    r"要不要.{1,12}(?:试试|整一张|来一张)[？?]?|试试[？?]|开开眼[？?])$"
)
_REAL_QUESTION_RE = re.compile(
    r"(?:哪(?:个|张|里|边|本|章)|什么(?:时候|意思|样)|怎么(?:弄|改|配|设|跑)|为什么|多少|几(?:张|个|点)|是不是指|要哪|选哪).*[？?]$"
)
_INTENSIFIER_FRAMES: Dict[str, re.Pattern[str]] = {
    "direct_ba": re.compile(r"直接(?:把|给|触发|涂成|拉满|封神|焊死)"),
    "lian_dou": re.compile(r"连[^\n，。！？]{1,18}都"),
    "gen_shide": re.compile(r"(?:(?:跟|像|好比|仿佛)[^\n，。！？]{1,22}(?:似的|一样)|简直(?:像|是|要|堪称))"),
    "zhe_bo": re.compile(r"这波"),
    "defensive_snark": re.compile(
        r"(?:(?:^|[，,。！？!?\n…\s])(?:你|可|闭嘴|赶紧)?少"
        r"(?!(?:了|用|出|翻车|点|看点|吃点|喝点|熬|睡|写|加|塞|买|花|扣|占|几|不|数|年|女|见|许|量|画|吃|喝|说点))"
        r"[\u4e00-\u9fff]{1,12}|"
        r"搁[这那]|脸上贴金|算盘珠|不吃你?这套)"
    ),
    "gang_contrast": re.compile(
        r"(?:前脚[^，。！？]{1,18}后脚|刚[^，。！？]{1,18}(?:转头|扭头|就(?:直接|轮到|开始|整|又)))"
    ),
}
_CAUSAL_RECAP_RE = re.compile(
    r"(?:是因为|平时光|原本|本来|之所以|结果[^\n，。！？]{1,15}(?:直接|成了|变成)|反而比)"
)

# Zero-LLM bounded inbound obligation gate patterns (no catastrophic backtracking)
_HARD_CODE_OR_ERROR_SUBSTRINGS = (
    "```",
    "traceback",
    "exception",
    "error:",
    "报错",
    "异常",
    "堆栈",
    "日志",
    "复现",
    "排错",
)
_TASK_OR_DELIVERY_RE = re.compile(
    r"(?:怎么|如何|为什么|为啥|多少|几章|哪一?章|哪个|区别|对比|解释|步骤|帮我|麻烦|帮忙看|查一下|搜一下|翻一下|"
    r"画一张|来一张|整一张|生图|重画|跑一张|改一下|调一下|负面词|正向词|权重)"
)
_CORRECTION_OR_SERIOUS_RE = re.compile(
    r"(?:不对|错了|看错了|搞错了|不是这个意思|别用|不要用|不要再|别再|停一下|认真说|正经问|严肃)"
)
_BANTER_ONLY_Q_RE = re.compile(r"^(?:[？?！!哈草艹6]+|真的假的[？?]?|什么鬼[？?]?|不是吧[？?]?)$")
_UNMARKED_QUESTION_RE = re.compile(
    r"(?:"
    r"(?:要不要|是不是|能不能|行不行|好不好|对不对|可不可以|方不方便|有没有|在不在|去不去|来不来|改不改|画不画|关不关)"
    r"|还是(?:你|我|他|她|它|要|说|准备|打算|想|去|用|换|让|留|选)"
    r"|(?:是要|到底|究竟|觉得|你说|选)[^\n，。！？]{0,18}还是"
    r"|是[^\n，。！？]{1,16}好还是"
    r"|(?:什么|啥|哪(?:里|儿|个|张|边)|多久|多长|几(?:点|个|张|次|天))"
    r"|(?:吗|了没|醒没|睡没|看没|吃没)(?:[，,。！!~～ ]|$)"
    r"|(?:怎么说|咋说|咋样|怎么样|咋办|怎么办|干嘛呢|在干嘛)(?:[，,。！!~～ ]|$)"
    r")"
)

# Stock internet-slop / clickbait / echo / mechanical-tic templates quarantined from uncurated AI expressions
_CLICHE_EXPRESSION_RE = re.compile(
    r"(?:盘点那些|载入.+史|给到.+烂大街|拉完了|一整个.+住|属于是|了属于|拉满|封神|这一块|可还行|"
    r"狠狠拿捏|天花板|天选.+圣体|教科书级|赛博.{1,4}|硬控|绷不住|太难崩|顶不住|无量空处|颗粒度|"
    r"奇怪的烙印|纯做题家|哪一条时间线|把矛盾点并列|又……又……|用[“\"]只能说[”\"]起头|本想…没想到…|先扬后抑|"
    r"(?:像|跟|好比|仿佛)[^\n，。！？]{1,22}(?:似的|一样)|"
    r"复读|接龙|原样反弹|连说两遍|跟风重复|空括号|（）|\(\)|句[末尾]加|结尾加|\.jpg|\.mp4|加[“\"]?喵[”\"]?|句末加喵)"
)

_MOVE_SPECS: Dict[PostureMove, Tuple[int, int, str]] = {
    # move -> (group_cap, private_cap, concise positive instruction)
    "LAND_ON_POINT": (
        1,
        2,
        "省掉开头判词和替对方复述的前因，直接只发最后那句最具体的反应或槽点",
    ),
    "DETAIL_REACTION": (
        1,
        2,
        "跳过泛化附和或整体夸赞判词，直接盯住对方刚提到的一个具体边角细节接一句，说完即停",
    ),
    "STOP_WHEN_DONE": (
        1,
        2,
        "意思落在陈述句或表情包上就直接收住，不补总结升华，也不用“……是吧”等反问句定性或收尾（真缺关键信息除外）",
    ),
    "SNAP_JUDGMENT": (
        1,
        2,
        "用朴素平实的短句直给一条具体好恶或吐槽，不套夸张递进或前后反差套架，不现编打比方修辞，也不展开机理解释",
    ),
    "PLAIN_DIRECT": (
        1,
        2,
        "直接按本意平实接一句或顺势认账，不套“少……”祈使反怼、傲娇防卫口癖或贴吧固定套话",
    ),
}
_ALL_MOVES: Tuple[PostureMove, ...] = (
    "LAND_ON_POINT",
    "DETAIL_REACTION",
    "STOP_WHEN_DONE",
    "SNAP_JUDGMENT",
    "PLAIN_DIRECT",
)


def is_single_char_jargon(content: str) -> bool:
    """1:1 port of MaiBot learners/expression_utils.is_single_char_jargon."""
    s = (content or "").strip()
    if len(s) != 1:
        return False
    ch = s[0]
    return ("\u4e00" <= ch <= "\u9fff") or ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9")


def normalize_expression_style_for_learning(style: str) -> str:
    """1:1 port of MaiBot learners/expression_style_utils.normalize_expression_style_for_learning."""
    normalized = str(style or "").strip()
    if normalized.startswith("使用"):
        return normalized[len("使用") :].strip()
    return normalized


def normalize_expression_style_key(style: str) -> str:
    """Extract canonical core key from expression style so phrasing variants merge instead of cloning."""
    s = normalize_expression_style_for_learning(style)
    if not s:
        return ""
    quoted = [q.strip() for q in re.findall(r"[“\"「]([^”\"」]{1,24})[”\"」]", s) if q.strip()]
    if len(quoted) == 1 and "……" not in s.replace(quoted[0], "") and "…" not in s.replace(quoted[0], ""):
        core = quoted[0]
    else:
        core = re.sub(r"^(?:用|说|反问|回复|直说|直接回|直接说|简短地说|简短回复|感叹|称呼)\s*", "", s)
    return re.sub(r"[\s，,。.！!？?、~～…（）()\"'“”‘’「」:：;；]+", "", core).lower()


def is_cliche_expression(situation: str, style: str, *, source_text: str = "") -> bool:
    """Return True if an uncurated AI-extracted expression is stock slop, echo/tic, or verbatim chat copy."""
    s = normalize_expression_style_for_learning(style)
    if not s:
        return True
    if _CLICHE_EXPRESSION_RE.search(s):
        return True
    if _OPENER_JUDGE_RE.search(s) and len(s) <= 6:
        return True
    has_quotes = bool(re.search(r"[“\"'「].+[”\"'」]", s))
    has_slot = ("……" in s) or ("…" in s) or ("xx" in s.lower())
    if not has_quotes and not has_slot:
        if (("，" in s or "," in s) and len(s) >= 10) or len(s) > 16:
            return True
    if source_text:
        src_clean = re.sub(r"^@\S+\s*", "", source_text.strip())
        norm_src = re.sub(r"[\s，,。.！!？?、~～…（）()\"'“”‘’「」:：;；]+", "", src_clean).lower()
        norm_sty = normalize_expression_style_key(s)
        if len(norm_src) >= 7 and norm_sty == norm_src:
            return True
    return False


_HISTORICAL_OPENER_STRIP_RE = re.compile(
    r"^(?:(?:确实|有一说一|不得不说|讲道理|好家伙|只能说|不愧是|笑死|合着|敢情|草|行行行|好好好|破案了|大实话|不是)[，,。！!…\s]+)+"
)
_HISTORICAL_TAIL_STRIP_RE = re.compile(
    r"[，,\s]*(?:(?:(?<!不)了?是吧|对吧|总?行了吧|满意了吧|了属于是|属于是)[？?！!…~～]*)$"
)
_HISTORICAL_SNARK_CLAUSE_RE = re.compile(
    r"(?:(?:你|可|闭嘴|赶紧)?少(?!(?:了|用|出|翻车|点|看点|吃点|喝点|熬|睡|写|加|塞|买|花|扣|占|几|不|数|年|女|见|许|量|画|吃|喝|说点))[\u4e00-\u9fff]{1,12}|"
    r"往自己?脸上贴金|算盘珠子?[^，,。！？!?]*|不吃你?这套)"
)


def sanitize_historical_bot_line(text: str, *, max_chars: int = 45) -> str:
    """Deterministically strip stock cliché openers/tail-hooks/snark from older historical bot lines."""
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return ""
    stripped = _HISTORICAL_OPENER_STRIP_RE.sub("", cleaned).strip()
    if stripped:
        cleaned = stripped
    # Drop pure snark clauses when another substantive clause exists (keep spaces inside English terms intact).
    clauses = [c.strip() for c in re.split(r"[，,。！？!?]+", cleaned) if c.strip()]
    if len(clauses) > 1:
        kept = [c for c in clauses if not _HISTORICAL_SNARK_CLAUSE_RE.search(c)]
        if kept:
            cleaned = "，".join(kept)
    tail_stripped = _HISTORICAL_TAIL_STRIP_RE.sub("", cleaned).strip("，,。 ")
    if len(tail_stripped) >= 4:
        cleaned = tail_stripped
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max(1, max_chars - 1)].rstrip() + "…"
    return cleaned


def classify_batch_gate(
    events: Sequence[InboundEvent],
    *,
    is_group: bool,
) -> Tuple[GateClass, str]:
    """Classify current session batch into PROTECTED / LIGHT / UNKNOWN in <1ms without LLM calls."""
    non_self = [
        ev
        for ev in events
        if not ev.is_self and not ev.is_notify and not ev.is_command and ev.event_kind == "message"
    ]
    if not non_self:
        return "UNKNOWN", "no_user_message"

    # Bound inspection to last 8 user messages and 3 KiB text budget
    if len(non_self) > 8:
        return "UNKNOWN", "large_batch"

    texts: List[str] = []
    total_chars = 0
    has_files = False
    has_forwards = False
    has_at_or_reply_bot = False

    for ev in non_self:
        if ev.files:
            has_files = True
        if ev.forward_ids:
            has_forwards = True
        if ev.is_at_bot:
            has_at_or_reply_bot = True
        raw = (ev.pure_text or ev.plain_text or "").strip()
        if raw:
            texts.append(raw)
            total_chars += len(raw)

    if has_files:
        return "PROTECTED", "has_file_attachment"
    if total_chars > 3000:
        return "PROTECTED", "long_payload"

    combined = "\n".join(texts)
    low = combined.lower()
    if any(tok in low for tok in _HARD_CODE_OR_ERROR_SUBSTRINGS):
        return "PROTECTED", "code_or_error_marker"

    if _CORRECTION_OR_SERIOUS_RE.search(combined):
        return "PROTECTED", "correction_or_serious_feedback"

    if has_forwards and any(k in combined for k in ("看", "读", "总结", "评价", "啥", "什么", "怎么")):
        return "PROTECTED", "forward_inspection_request"

    # Direct task / substantive question check
    if (not is_group) or has_at_or_reply_bot or len(non_self) <= 3:
        if _TASK_OR_DELIVERY_RE.search(combined):
            return "PROTECTED", "task_or_question_signal"

    # Question check: explicit '?' or unmarked Chinese interrogatives ('…吗', '还是…', '要不要…', etc.)
    for t in texts:
        if _BANTER_ONLY_Q_RE.match(t):
            continue
        if "?" in t or "？" in t:
            if len(t) >= 6:
                return "PROTECTED", "explicit_question"
            return "UNKNOWN", "short_question"
        if _UNMARKED_QUESTION_RE.search(t):
            if len(t) >= 6:
                return "PROTECTED", "unmarked_question"
            return "UNKNOWN", "short_question"

    if total_chars > 120 or any(len(t) > 65 for t in texts):
        return "UNKNOWN", "long_narrative"

    return "LIGHT", "casual_short"


@dataclass(frozen=True)
class TurnObservation:
    turn_key: str
    timestamp: float
    gate_class: GateClass
    submitted_bubbles: int
    sent_bubbles: int
    partial_sent: bool
    opener_judge: bool
    tail_hook: bool
    real_question: bool
    triad_hit: bool
    frame_keys: FrozenSet[str]
    has_zhijie: bool
    has_queshi: bool


@dataclass
class _SessionRadarState:
    warmed_up: bool = False
    turns: Deque[TurnObservation] = field(default_factory=lambda: deque(maxlen=60))
    seen_turn_keys: Deque[str] = field(default_factory=lambda: deque(maxlen=80))
    cooldown_remaining: int = 0
    pending_move: Optional[PostureMove] = None
    pending_family: str = ""
    pending_created_at: float = 0.0
    pending_skipped_batches: int = 0
    last_injected_move: Optional[PostureMove] = None
    last_injected_batch_id: str = ""
    injection_turn_indices: Deque[int] = field(default_factory=lambda: deque(maxlen=20))
    total_recorded_turns: int = 0


def analyze_outbound_bubbles(
    *,
    turn_key: str,
    bubbles: Sequence[str],
    submitted_bubbles: int = 0,
    partial_sent: bool = False,
    gate_class: GateClass = "UNKNOWN",
    timestamp: Optional[float] = None,
) -> Optional[TurnObservation]:
    """Extract pragmatic action-family signals from actually delivered text bubbles."""
    clean_bubbles = [
        b.strip()
        for b in bubbles
        if b and b.strip() and not any(b.strip().startswith(p) for p in _MEDIA_PLACEHOLDER_PREFIXES)
    ]
    if not clean_bubbles:
        return None

    first_b = _LEADING_MENTION_RE.sub("", clean_bubbles[0]).strip()
    last_b = clean_bubbles[-1]
    joined = "\n".join(clean_bubbles)

    opener = bool(_OPENER_JUDGE_RE.search(first_b))
    real_q = (not partial_sent) and bool(_REAL_QUESTION_RE.search(last_b))
    any_rhetorical_shiba = (not partial_sent) and any(
        bool(_RHETORICAL_SHIBA_RE.search(b)) and not bool(_REAL_QUESTION_RE.search(b))
        for b in clean_bubbles
    )
    tail_hook = (not partial_sent) and (
        any_rhetorical_shiba or ((not real_q) and bool(_TAIL_AGREE_HOOK_RE.search(last_b)))
    )

    matched_frames: Set[str] = set()
    for fname, pat in _INTENSIFIER_FRAMES.items():
        if pat.search(joined):
            matched_frames.add(fname)

    has_zhijie = "直接" in joined
    has_queshi = "确实" in joined
    if has_zhijie:
        matched_frames.add("lex_zhijie")
    if has_queshi:
        matched_frames.add("lex_queshi")

    recap = bool(_CAUSAL_RECAP_RE.search(joined))
    triad = (
        (not partial_sent)
        and gate_class != "PROTECTED"
        and len(clean_bubbles) >= 3
        and ((opener and (recap or tail_hook)) or (recap and tail_hook))
    )

    return TurnObservation(
        turn_key=turn_key,
        timestamp=timestamp if timestamp is not None else time.time(),
        gate_class=gate_class,
        submitted_bubbles=max(len(clean_bubbles), submitted_bubbles),
        sent_bubbles=len(clean_bubbles),
        partial_sent=partial_sent,
        opener_judge=opener,
        tail_hook=tail_hook,
        real_question=real_q,
        triad_hit=triad,
        frame_keys=frozenset(matched_frames),
        has_zhijie=has_zhijie,
        has_queshi=has_queshi,
    )


class OutboundSlopRadar:
    """Per-session sliding-window pragmatic repetition detector & posture issuer."""

    def __init__(self) -> None:
        self._states: Dict[str, _SessionRadarState] = {}
        self._batch_gate_cache: Dict[Tuple[str, str], GateClass] = {}

    def _state(self, session_id: str) -> _SessionRadarState:
        st = self._states.get(session_id)
        if st is None:
            if len(self._states) >= 128:
                oldest_key = next(iter(self._states))
                self._states.pop(oldest_key, None)
            st = _SessionRadarState()
            self._states[session_id] = st
        return st

    def is_warmed_up(self, session_id: str) -> bool:
        st = self._states.get(session_id)
        return bool(st and st.warmed_up)

    def clear_session(self, session_id: str) -> None:
        self._states.pop(session_id, None)
        for key in [k for k in self._batch_gate_cache if k[0] == session_id]:
            self._batch_gate_cache.pop(key, None)

    def remember_batch_gate(self, session_id: str, batch_id: str, gate: GateClass) -> None:
        if not session_id or not batch_id:
            return
        if len(self._batch_gate_cache) >= 512:
            self._batch_gate_cache.pop(next(iter(self._batch_gate_cache)), None)
        self._batch_gate_cache[(session_id, batch_id)] = gate

    def lookup_batch_gate(self, session_id: str, batch_id: str) -> GateClass:
        return self._batch_gate_cache.get((session_id, batch_id), "UNKNOWN")

    def warmup_from_history(self, session_id: str, historical_turns: Iterable[TurnObservation]) -> int:
        st = self._state(session_id)
        if st.warmed_up:
            return 0
        st.warmed_up = True
        added = 0
        for obs in historical_turns:
            if obs.turn_key in st.seen_turn_keys:
                continue
            st.seen_turn_keys.append(obs.turn_key)
            st.turns.append(obs)
            st.total_recorded_turns += 1
            added += 1
        return added

    def record_outbound_turn(
        self,
        session_id: str,
        obs: Optional[TurnObservation],
        cfg: AntiSlopConfig,
    ) -> Dict[str, Any]:
        """Record a completed outbound text turn and arm pending posture if thresholds are crossed."""
        if obs is None or not session_id or not cfg.enabled or not cfg.radar_enabled:
            return {"recorded": False}

        st = self._state(session_id)
        st.warmed_up = True
        if obs.turn_key in st.seen_turn_keys:
            return {"recorded": False, "deduped": True}

        st.seen_turn_keys.append(obs.turn_key)
        st.turns.append(obs)
        st.total_recorded_turns += 1
        if st.cooldown_remaining > 0:
            st.cooldown_remaining -= 1

        armed = self._evaluate_and_arm(st, cfg)
        return {
            "recorded": True,
            "window_size": min(len(st.turns), cfg.window_turns),
            "cooldown_remaining": st.cooldown_remaining,
            "newly_armed": armed is not None,
            "armed_move": st.pending_move or "",
            "armed_family": st.pending_family,
        }

    def _window_slice(self, st: _SessionRadarState, window_turns: int) -> List[TurnObservation]:
        items = list(st.turns)
        return items[-window_turns:] if len(items) > window_turns else items

    def _evaluate_and_arm(
        self,
        st: _SessionRadarState,
        cfg: AntiSlopConfig,
    ) -> Optional[Tuple[PostureMove, str]]:
        win = self._window_slice(st, cfg.window_turns)
        if len(win) < cfg.min_turns_before_inject:
            return None
        if st.cooldown_remaining > 0 or st.pending_move is not None:
            return None

        # Enforce max injections per W=window_turns
        cutoff_idx = st.total_recorded_turns - cfg.window_turns
        recent_inj = sum(1 for idx in st.injection_turn_indices if idx > cutoff_idx)
        if recent_inj >= cfg.max_injections_per_window:
            return None

        recent6 = win[-6:]
        candidates: List[Tuple[PostureMove, str]] = []

        # 1. CASUAL_TRIAD (highest priority: full 3-part essay loop or chronic 3+ bubble bloat in LIGHT turns)
        triad_w = sum(1 for t in win if t.triad_hit)
        triad_6 = sum(1 for t in recent6 if t.triad_hit)
        light_w = [t for t in win if t.gate_class == "LIGHT" and not t.partial_sent]
        light_6 = [t for t in recent6 if t.gate_class == "LIGHT" and not t.partial_sent]
        light_3p_ratio = (
            sum(1 for t in light_w if t.sent_bubbles >= 3) / len(light_w)
            if len(light_w) >= 8
            else 0.0
        )
        light_3p_6 = sum(1 for t in light_6 if t.sent_bubbles >= 3)
        if (triad_w >= cfg.triad_threshold and triad_6 >= 2) or (
            len(light_w) >= 8 and light_3p_ratio >= cfg.casual_3plus_ratio_threshold and light_3p_6 >= 2
        ):
            candidates.append(("LAND_ON_POINT", "casual_triad"))

        # 2. OPENER_JUDGE
        op_w = sum(1 for t in win if t.opener_judge)
        op_6 = sum(1 for t in recent6 if t.opener_judge)
        if op_w >= cfg.opener_judge_threshold and op_6 >= 2:
            candidates.append(("DETAIL_REACTION", "opener_judge"))

        # 3. TAIL_HOOK
        th_w = sum(1 for t in win if t.tail_hook)
        th_6 = sum(1 for t in recent6 if t.tail_hook)
        if th_w >= cfg.tail_hook_threshold and th_6 >= 2:
            candidates.append(("STOP_WHEN_DONE", "tail_hook"))

        # 4. DEFENSIVE_SNARK (imperative '少…' / tsundere deflect clichés)
        snark_threshold = max(3, cfg.intensifier_frame_threshold - 1)
        snark_w = sum(1 for t in win if "defensive_snark" in t.frame_keys)
        snark_6 = sum(1 for t in recent6 if "defensive_snark" in t.frame_keys)
        if snark_w >= snark_threshold and snark_6 >= 2:
            candidates.append(("PLAIN_DIRECT", "defensive_snark"))

        # 5. INTENSIFIER_FRAME (structural frame >= threshold, or lexical tic >= threshold + 1)
        frame_triggered = ""
        for fk in ("direct_ba", "lian_dou", "gen_shide", "zhe_bo", "gang_contrast"):
            fw = sum(1 for t in win if fk in t.frame_keys)
            f6 = sum(1 for t in recent6 if fk in t.frame_keys)
            if fw >= cfg.intensifier_frame_threshold and f6 >= 2:
                frame_triggered = fk
                break
        if not frame_triggered:
            for lk in ("lex_zhijie", "lex_queshi"):
                lw = sum(1 for t in win if lk in t.frame_keys)
                l6 = sum(1 for t in recent6 if lk in t.frame_keys)
                if lw >= cfg.intensifier_frame_threshold + 1 and l6 >= 2:
                    frame_triggered = lk
                    break
        if frame_triggered:
            candidates.append(("SNAP_JUDGMENT", f"intensifier:{frame_triggered}"))

        if not candidates:
            return None

        # Prefer a move different from the immediately preceding injected move to prevent new ruts
        chosen = candidates[0]
        if len(candidates) > 1 and chosen[0] == st.last_injected_move:
            chosen = candidates[1]

        st.pending_move, st.pending_family = chosen
        st.pending_created_at = time.time()
        st.pending_skipped_batches = 0
        return chosen

    def maybe_issue_turn_posture(
        self,
        *,
        session_id: str,
        batch_id: str,
        is_group: bool,
        gate_class: GateClass,
        cfg: AntiSlopConfig,
    ) -> Optional[Dict[str, Any]]:
        """Return a single-batch `turn_posture` dict if Radar or alpha-sampling fires, else None (0 tokens)."""
        if not cfg.enabled or not session_id or not batch_id:
            return None

        st = self._state(session_id)
        now = time.time()

        # Check if historical warmup already warrants arming (e.g. first batch after server start)
        if cfg.radar_enabled and st.pending_move is None and st.cooldown_remaining == 0:
            self._evaluate_and_arm(st, cfg)

        # Expire stale pending signal after 10 minutes or 3 non-LIGHT batches
        if st.pending_move is not None and (now - st.pending_created_at > 600.0 or st.pending_skipped_batches >= 3):
            st.pending_move = None
            st.pending_family = ""
            st.pending_skipped_batches = 0

        # Hard gate: NEVER inject casual compression posture on PROTECTED or UNKNOWN turns
        if gate_class != "LIGHT":
            if st.pending_move is not None:
                st.pending_skipped_batches += 1
            return None

        # Replay idempotency: if the same batch_id is rendered again, keep deterministic output
        if st.last_injected_batch_id == batch_id and st.last_injected_move is not None:
            return self._build_posture_payload(
                batch_id=batch_id,
                move=st.last_injected_move,
                is_group=is_group,
                source="radar_replay",
                family="",
            )

        if cfg.radar_enabled and cfg.radar_inject_enabled and st.pending_move is not None:
            move = st.pending_move
            family = st.pending_family
            st.pending_move = None
            st.pending_family = ""
            st.pending_skipped_batches = 0
            st.cooldown_remaining = cfg.cooldown_turns
            st.last_injected_move = move
            st.last_injected_batch_id = batch_id
            st.injection_turn_indices.append(st.total_recorded_turns)
            return self._build_posture_payload(
                batch_id=batch_id,
                move=move,
                is_group=is_group,
                source="radar",
                family=family,
            )

        # Optional low-rate alpha sampling on clean LIGHT turns
        if cfg.posture_sampling_rate > 0.0:
            digest = sha256(f"{session_id}:{batch_id}:v1".encode("utf-8")).digest()
            roll = int.from_bytes(digest[:4], "big") / 4294967296.0
            if roll < cfg.posture_sampling_rate:
                pool = [m for m in _ALL_MOVES if m != st.last_injected_move] or list(_ALL_MOVES)
                pick_idx = digest[4] % len(pool)
                move = pool[pick_idx]
                st.last_injected_move = move
                st.last_injected_batch_id = batch_id
                return self._build_posture_payload(
                    batch_id=batch_id,
                    move=move,
                    is_group=is_group,
                    source="alpha_sample",
                    family="light_sample",
                )

        return None

    @staticmethod
    def _build_posture_payload(
        *,
        batch_id: str,
        move: PostureMove,
        is_group: bool,
        source: str,
        family: str,
    ) -> Dict[str, Any]:
        group_cap, priv_cap, desc = _MOVE_SPECS[move]
        cap = group_cap if is_group else priv_cap
        payload: Dict[str, Any] = {
            "only_for_batch": batch_id,
            "move": move,
            "soft_bubble_cap": cap,
            "hint": (
                f"仅限本批（{batch_id}）：{desc}（建议 {cap} 条以内短气泡；"
                "若对方确有具体问题先答清事实，后续无 turn_posture 的批次恢复自然常态）。"
            ),
        }
        if source:
            payload["source"] = source
        if family:
            payload["trigger"] = family
        return payload

    def snapshot_status(self, cfg: AntiSlopConfig) -> Dict[str, Any]:
        """Diagnostic summary for WebUI / status inspection."""
        sessions_out: Dict[str, Any] = {}
        for sid, st in self._states.items():
            win = self._window_slice(st, cfg.window_turns)
            if not win:
                continue
            sessions_out[sid] = {
                "window_turns": len(win),
                "opener_hits": sum(1 for t in win if t.opener_judge),
                "tail_hook_hits": sum(1 for t in win if t.tail_hook),
                "snark_hits": sum(1 for t in win if "defensive_snark" in t.frame_keys),
                "triad_hits": sum(1 for t in win if t.triad_hit),
                "cooldown_remaining": st.cooldown_remaining,
                "pending_move": st.pending_move or "",
                "last_injected_move": st.last_injected_move or "",
            }
        return {
            "enabled": cfg.enabled,
            "radar_enabled": cfg.radar_enabled,
            "sessions": sessions_out,
        }


class SessionExpressionTracker:
    """Tracks per-session expression candidate exposures across turns (24h TTL)."""

    _TTL_SECONDS = 24.0 * 3600.0
    _WINDOW_TURNS = 12
    _RECENT_SKIP_TURNS = 3

    def __init__(self) -> None:
        self._history: Dict[str, Deque[Tuple[float, str, FrozenSet[int]]]] = {}

    def clear_session(self, session_id: str) -> None:
        self._history.pop(session_id, None)

    def _pruned(self, session_id: str, now: float) -> Deque[Tuple[float, str, FrozenSet[int]]]:
        dq = self._history.get(session_id)
        if dq is None:
            if len(self._history) >= 128:
                self._history.pop(next(iter(self._history)), None)
            dq = deque(maxlen=self._WINDOW_TURNS)
            self._history[session_id] = dq
        while dq and (now - dq[0][0]) > self._TTL_SECONDS:
            dq.popleft()
        return dq

    def get_penalties(self, session_id: str, *, now: Optional[float] = None) -> Tuple[Set[int], Dict[int, int]]:
        """Return `(skip_ids_from_last_3_turns, exposure_counts_in_last_12_turns)`."""
        ts = now if now is not None else time.time()
        dq = self._pruned(session_id, ts)
        counts: Dict[int, int] = {}
        for _t, _key, id_set in dq:
            for eid in id_set:
                counts[eid] = counts.get(eid, 0) + 1
        recent_skip: Set[int] = set()
        for _t, _key, id_set in list(dq)[-self._RECENT_SKIP_TURNS :]:
            recent_skip.update(id_set)
        return recent_skip, counts

    def record_turn(
        self,
        session_id: str,
        expr_ids: Iterable[int],
        *,
        turn_key: str = "",
        now: Optional[float] = None,
    ) -> None:
        """Advance session turn window and record delivered expression IDs (empty set advances cooldown)."""
        if not session_id:
            return
        frozen = frozenset(int(x) for x in expr_ids if x is not None)
        ts = now if now is not None else time.time()
        dq = self._pruned(session_id, ts)
        if turn_key and dq and dq[-1][1] == turn_key:
            return
        dq.append((ts, turn_key, frozen))
