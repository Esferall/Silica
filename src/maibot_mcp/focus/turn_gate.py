"""Group chat Planner trigger gating aligned with MaiBot's turn_trigger pipeline.

Ports MaiBot's local zero-LLM-cost gating pipeline per group session:
1. Active `wait(seconds)` probabilistic wake-up curve: `p(t) = 0.16*t^2 + 0.08*t`.
2. Per-session `IdleBackoff` after consecutive no-reply decisions (`15s -> 30s -> ... -> 300s`).
3. `DynamicReplyGate` + 8-feature logistic `estimate_reply_probability` over a 1-hour sliding window.
Private chats bypass dynamic gating and group backoff, matching `PrivateTurnScheduler`.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from math import exp, log1p
from typing import Callable, Deque, List, Literal, Optional, Sequence, Set, Tuple

import random

from maibot_mcp.core.config import ReplyTimingConfig
from maibot_mcp.onebot.models import InboundEvent

TurnGateDecision = Literal["trigger", "wait", "delay"]

RECENT_PRESENCE_WINDOW_SECONDS = 300.0
REPLY_WINDOW_SECONDS = 3600.0
FORCED_TURN_EXPECTED_REPLIES = 0.91
MIN_WINDOW_SCORE_COUNT = 20
VIRTUAL_ROUND_SECONDS = 40.0
MAX_COUNTED_MESSAGE_IDS = 2000
MAX_PENDING_COUNT = 20
DEFAULT_SECONDS_SINCE_BOT_MESSAGE = 3600.0

MEDIA_PLACEHOLDER_PREFIXES = (
    "[表情包",
    "[图片",
    "[消息类型]",
    "[CQ:image",
    "[语音",
    "[视频",
    "[文件",
    "[卡片",
    "[合并转发",
)

# Logistic regression weights fitted in MaiBot (src/maisaka/turn_trigger/reply_likelihood.py)
_INTERCEPT = -1.2005
_WEIGHT_MENTION_BOT = 1.5852
_WEIGHT_AT_OTHER = -1.1157
_WEIGHT_QUESTION_MARK = 0.4807
_WEIGHT_PLACEHOLDER_ONLY = -1.0281
_WEIGHT_RECENT_SELF_RATIO = 2.6525
_WEIGHT_RECENT_MESSAGE_COUNT = -0.0367
_WEIGHT_LOG_SECONDS_SINCE_BOT = 0.0571
_WEIGHT_PENDING_COUNT = 0.1012

# Static keep-ratio -> probability threshold table when < 20 proactive rounds in window
_STATIC_KEEP_RATIO_THRESHOLDS: Tuple[Tuple[float, float], ...] = (
    (0.0, 1.0),
    (0.1, 0.605),
    (0.2, 0.482),
    (0.3, 0.430),
    (0.4, 0.376),
    (0.5, 0.336),
    (0.6, 0.313),
    (0.7, 0.290),
    (0.8, 0.250),
    (0.9, 0.206),
    (1.0, 0.0),
)


def _static_threshold(keep_ratio: float) -> float:
    for (low_ratio, low_threshold), (high_ratio, high_threshold) in zip(
        _STATIC_KEEP_RATIO_THRESHOLDS,
        _STATIC_KEEP_RATIO_THRESHOLDS[1:],
        strict=False,
    ):
        if keep_ratio <= high_ratio:
            progress = (keep_ratio - low_ratio) / (high_ratio - low_ratio)
            return low_threshold + (high_threshold - low_threshold) * progress
    return 0.0


@dataclass(frozen=True, slots=True)
class ReplyLikelihoodInput:
    mention_bot: bool
    at_other: bool
    has_question_mark: bool
    placeholder_only: bool
    recent_self_ratio: float
    recent_message_count: int
    seconds_since_bot_message: float
    pending_count: int


@dataclass(frozen=True, slots=True)
class DynamicGateDecision:
    should_trigger: bool
    probability: float
    threshold: float
    expected_replies: float
    target_replies: float
    actual_replies: int
    keep_ratio: float

    @property
    def detail(self) -> str:
        return (
            f"概率={self.probability:.2f} 阈值={self.threshold:.2f} "
            f"预计回复={self.expected_replies:.1f} 目标={self.target_replies:.1f} "
            f"已回复={self.actual_replies} 保留比例={self.keep_ratio:.2f}"
        )


@dataclass(frozen=True, slots=True)
class TurnGateOutcome:
    decision: TurnGateDecision
    detail: str
    delay_seconds: float = 0.0

    @property
    def should_trigger(self) -> bool:
        return self.decision == "trigger"


def _is_placeholder_event(ev: InboundEvent) -> bool:
    if ev.is_bare_image or ev.is_pure_emoji:
        return True
    text = (ev.plain_text or "").strip()
    if not text:
        return True
    return text.startswith(MEDIA_PLACEHOLDER_PREFIXES)


def _has_at_other(ev: InboundEvent) -> bool:
    if ev.is_at_bot:
        return False
    for seg in ev.segments:
        if isinstance(seg, dict) and seg.get("type") == "at":
            return True
    text = (ev.plain_text or "").strip()
    return "@" in text


def summarize_pending_events(events: Sequence[InboundEvent]) -> Tuple[bool, bool, bool]:
    """Extract (at_other, has_question_mark, placeholder_only) from pending events."""
    if not events:
        return False, False, False
    has_at_bot = any(ev.is_at_bot for ev in events)
    at_other = (not has_at_bot) and any(_has_at_other(ev) for ev in events)
    has_question_mark = any("?" in (ev.plain_text or "") or "？" in (ev.plain_text or "") for ev in events)
    placeholder_only = all(_is_placeholder_event(ev) for ev in events)
    return at_other, has_question_mark, placeholder_only


def estimate_reply_probability(inp: ReplyLikelihoodInput) -> float:
    """Estimate the probability that Planner would choose reply for this pending batch."""
    logit = (
        _INTERCEPT
        + _WEIGHT_MENTION_BOT * float(inp.mention_bot)
        + _WEIGHT_AT_OTHER * float(inp.at_other)
        + _WEIGHT_QUESTION_MARK * float(inp.has_question_mark)
        + _WEIGHT_PLACEHOLDER_ONLY * float(inp.placeholder_only)
        + _WEIGHT_RECENT_SELF_RATIO * min(1.0, max(0.0, inp.recent_self_ratio))
        + _WEIGHT_RECENT_MESSAGE_COUNT * max(0, inp.recent_message_count)
        + _WEIGHT_LOG_SECONDS_SINCE_BOT * log1p(max(0.0, inp.seconds_since_bot_message))
        + _WEIGHT_PENDING_COUNT * min(MAX_PENDING_COUNT, max(0, inp.pending_count))
    )
    return 1.0 / (1.0 + exp(-logit))


class SessionActivityTracker:
    """Maintains a bounded 5-minute message presence window in memory for one session."""

    def __init__(self, window_seconds: float = RECENT_PRESENCE_WINDOW_SECONDS) -> None:
        self._window_seconds = window_seconds
        self._events: Deque[Tuple[float, bool]] = deque()
        self._last_self_at: Optional[float] = None
        self.seeded: bool = False

    def seed(self, history: Sequence[Tuple[float, bool]], *, last_self_at: Optional[float] = None) -> None:
        self._events.clear()
        for ts, is_self in history:
            self._events.append((float(ts), bool(is_self)))
            if is_self and (self._last_self_at is None or ts > self._last_self_at):
                self._last_self_at = float(ts)
        if last_self_at is not None and (self._last_self_at is None or last_self_at > self._last_self_at):
            self._last_self_at = float(last_self_at)
        self.seeded = True

    def observe(self, ts: float, *, is_self: bool) -> None:
        self._events.append((ts, is_self))
        if is_self and (self._last_self_at is None or ts >= self._last_self_at):
            self._last_self_at = ts
        self._prune(ts)

    def _prune(self, now: float) -> None:
        cutoff = now - self._window_seconds
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    def summarize(self, now: float) -> Tuple[int, int, float]:
        """Return (recent_self_count, recent_total_count, seconds_since_bot_message)."""
        self._prune(now)
        recent_total = len(self._events)
        recent_self = sum(1 for _, is_self in self._events if is_self)
        if self._last_self_at is None:
            seconds_since_bot = DEFAULT_SECONDS_SINCE_BOT_MESSAGE
        else:
            seconds_since_bot = max(0.0, now - self._last_self_at)
        return recent_self, recent_total, seconds_since_bot


class SessionIdleBackoff:
    """Per-session exponential idle backoff after consecutive silence decisions."""

    def __init__(self) -> None:
        self.count: int = 0
        self.until_mono: float = 0.0

    def reset(self) -> None:
        self.count = 0
        self.until_mono = 0.0

    def record_silence(self, cfg: ReplyTimingConfig, now_mono: float) -> float:
        self.count += 1
        if not cfg.no_action_backoff_enabled:
            self.until_mono = 0.0
            return 0.0
        base = max(0.0, float(cfg.no_action_backoff_base_seconds))
        cap = max(0.0, float(cfg.no_action_backoff_cap_seconds))
        if base <= 0.0 or cap <= 0.0:
            self.until_mono = 0.0
            return 0.0
        start_count = max(1, int(cfg.no_action_backoff_start_count))
        if self.count < start_count:
            self.until_mono = 0.0
            return 0.0
        exponent = max(0, self.count - start_count)
        delay = min(cap, base * (2 ** min(exponent, 10)))
        self.until_mono = now_mono + delay
        return float(delay)

    def get_delay_seconds(self, pending_count: int, cfg: ReplyTimingConfig, now_mono: float) -> float:
        if self.until_mono <= 0.0:
            return 0.0
        remaining = self.until_mono - now_mono
        if remaining <= 0.0:
            self.until_mono = 0.0
            return 0.0
        bypass_count = max(0, int(cfg.no_action_backoff_bypass_pending_count))
        if bypass_count > 0 and pending_count >= bypass_count:
            return 0.0
        return remaining


class SessionWaitState:
    """Per-session active `wait(seconds)` state with MaiBot's quadratic wake-up curve for groups."""

    def __init__(self) -> None:
        self.started_mono: Optional[float] = None
        self.duration_seconds: float = 0.0
        self.until_mono: float = 0.0
        self._last_batch_token: Optional[Tuple[float, int]] = None

    def start(self, seconds: float, now_mono: float) -> None:
        if seconds <= 0.0:
            self.clear()
            return
        self.started_mono = now_mono
        self.duration_seconds = seconds
        self.until_mono = now_mono + seconds
        self._last_batch_token = None

    def clear(self) -> None:
        self.started_mono = None
        self.duration_seconds = 0.0
        self.until_mono = 0.0
        self._last_batch_token = None

    def remaining_seconds(self, now_mono: float) -> float:
        if self.until_mono <= 0.0:
            return 0.0
        rem = self.until_mono - now_mono
        if rem <= 0.0:
            self.clear()
            return 0.0
        return rem

    def should_resume_group_on_message(
        self,
        *,
        latest_seq: int,
        now_mono: float,
        rng: Callable[[], float] = random.random,
    ) -> bool:
        if self.started_mono is None or self.until_mono <= now_mono:
            self.clear()
            return True
        token = (self.started_mono, latest_seq)
        if token == self._last_batch_token:
            return False
        self._last_batch_token = token
        progress = (
            1.0
            if self.duration_seconds <= 0.0
            else min(1.0, max(0.0, (now_mono - self.started_mono) / self.duration_seconds))
        )
        probability = 0.16 * progress * progress + 0.08 * progress
        if rng() < probability:
            self.clear()
            return True
        return False


class DynamicReplyGate:
    """1-hour sliding window quota + virtual round demand gate for one group chat."""

    def __init__(self, window_seconds: float = REPLY_WINDOW_SECONDS) -> None:
        self._window_seconds = window_seconds
        self._proactive_scores: Deque[Tuple[float, float]] = deque()
        self._forced_expectations: Deque[Tuple[float, float]] = deque()
        self._reply_times: Deque[float] = deque()
        self._counted_message_ids: Set[str] = set()
        self._counted_message_order: Deque[str] = deque()
        self._open_round_started_at: Optional[float] = None

    def take_uncounted_message_ids(self, message_ids: Sequence[str]) -> List[str]:
        new_ids: List[str] = []
        for message_id in message_ids:
            if not message_id or message_id in self._counted_message_ids:
                continue
            new_ids.append(message_id)
            self._counted_message_ids.add(message_id)
            self._counted_message_order.append(message_id)
        while len(self._counted_message_order) > MAX_COUNTED_MESSAGE_IDS:
            self._counted_message_ids.discard(self._counted_message_order.popleft())
        return new_ids

    def is_round_open(self, now: float) -> bool:
        return self._open_round_started_at is not None and (now - self._open_round_started_at) < VIRTUAL_ROUND_SECONDS

    def record_proactive_demand(self, probability: float, now: float) -> None:
        if self.is_round_open(now) and self._proactive_scores:
            round_started_at, _ = self._proactive_scores[-1]
            self._proactive_scores[-1] = (round_started_at, probability)
            return
        self._open_round_started_at = now
        self._proactive_scores.append((now, probability))

    def close_round(self) -> None:
        self._open_round_started_at = None

    def record_forced_turn(self, now: float) -> None:
        self.close_round()
        self._forced_expectations.append((now, FORCED_TURN_EXPECTED_REPLIES))

    def record_reply(self, now: float) -> None:
        self._reply_times.append(now)

    def _prune(self, now: float) -> None:
        expire_before = now - self._window_seconds
        for timed_values in (self._proactive_scores, self._forced_expectations):
            while timed_values and timed_values[0][0] < expire_before:
                timed_values.popleft()
        while self._reply_times and self._reply_times[0] < expire_before:
            self._reply_times.popleft()

    def evaluate(self, probability: float, frequency: float, now: float) -> DynamicGateDecision:
        self._prune(now)
        proactive_scores = [score for _, score in self._proactive_scores]
        expected_proactive = sum(proactive_scores)
        expected_forced = sum(value for _, value in self._forced_expectations)
        expected_total = expected_proactive + expected_forced
        actual_replies = len(self._reply_times)
        normalized_frequency = min(1.0, max(0.0, frequency))
        target_replies = normalized_frequency * expected_total

        if normalized_frequency >= 1.0:
            keep_ratio = 1.0
        elif expected_proactive <= 0.0:
            keep_ratio = normalized_frequency
        else:
            feedforward_ratio = (target_replies - expected_forced) / expected_proactive
            feedback_factor = min(1.0, max(0.0, 1.0 + (target_replies - actual_replies) / max(1.0, target_replies)))
            keep_ratio = min(1.0, max(0.0, feedforward_ratio * feedback_factor))

        threshold = self._resolve_threshold(proactive_scores, expected_proactive, keep_ratio)
        return DynamicGateDecision(
            should_trigger=probability >= threshold,
            probability=probability,
            threshold=threshold,
            expected_replies=expected_total,
            target_replies=target_replies,
            actual_replies=actual_replies,
            keep_ratio=keep_ratio,
        )

    @staticmethod
    def _resolve_threshold(proactive_scores: Sequence[float], expected_proactive: float, keep_ratio: float) -> float:
        if keep_ratio >= 1.0:
            return 0.0
        if keep_ratio <= 0.0:
            return 1.0
        if len(proactive_scores) < MIN_WINDOW_SCORE_COUNT:
            return _static_threshold(keep_ratio)
        budget = keep_ratio * expected_proactive
        accumulated = 0.0
        for score in sorted(proactive_scores, reverse=True):
            accumulated += score
            if accumulated >= budget:
                return score
        return 0.0


class GroupSessionTurnGate:
    """Evaluates whether debounced external events in one group chat should wake Planner."""

    def __init__(self) -> None:
        self.dynamic_gate = DynamicReplyGate()
        self.activity = SessionActivityTracker()
        self.idle_backoff = SessionIdleBackoff()
        self.wait_state = SessionWaitState()
        self._round_message_ids: Set[str] = set()
        self.last_detail: str = ""

    @staticmethod
    def _event_uid(ev: InboundEvent) -> str:
        return ev.platform_msg_id or f"seq:{ev.focus_seq}"

    @staticmethod
    def is_event_mentioned(ev: InboundEvent, bot_names: Sequence[str]) -> bool:
        text_low = (ev.plain_text or "").lower()
        if not text_low:
            return False
        return any(name.strip() and name.strip().lower() in text_low for name in bot_names)

    def has_forced_trigger(
        self,
        events: Sequence[InboundEvent],
        *,
        bot_names: Sequence[str],
        cfg: ReplyTimingConfig,
    ) -> bool:
        for ev in events:
            if ev.is_at_bot and cfg.inevitable_at_reply:
                return True
            if cfg.mentioned_bot_reply and self.is_event_mentioned(ev, bot_names):
                return True
        return False

    def record_forced_turn(self, events: Sequence[InboundEvent], now_wall: float) -> None:
        if self.dynamic_gate.take_uncounted_message_ids([self._event_uid(ev) for ev in events]):
            self.dynamic_gate.record_forced_turn(now_wall)

    def _build_likelihood_input(
        self,
        messages: Sequence[InboundEvent],
        *,
        bot_names: Sequence[str],
        now_wall: float,
    ) -> ReplyLikelihoodInput:
        at_other, has_question_mark, placeholder_only = summarize_pending_events(messages)
        recent_self_count, recent_total_count, seconds_since_bot = self.activity.summarize(now_wall)
        mention_bot = any(self.is_event_mentioned(ev, bot_names) for ev in messages)
        return ReplyLikelihoodInput(
            mention_bot=mention_bot,
            at_other=at_other,
            has_question_mark=has_question_mark,
            placeholder_only=placeholder_only,
            recent_self_ratio=recent_self_count / max(1, recent_total_count),
            recent_message_count=recent_total_count,
            seconds_since_bot_message=seconds_since_bot,
            pending_count=len(messages),
        )

    def evaluate(
        self,
        events: Sequence[InboundEvent],
        *,
        frequency: float,
        bot_names: Sequence[str],
        cfg: ReplyTimingConfig,
        now_wall: float,
        now_mono: float,
        on_new_message_arrival: bool,
    ) -> TurnGateOutcome:
        external = [ev for ev in events if not ev.is_self and ev.event_kind != "recall"]
        if not external:
            if events:
                outcome = TurnGateOutcome(decision="trigger", detail="撤回或系统事件直接放行")
            else:
                outcome = TurnGateOutcome(decision="wait", detail="没有新的外部消息")
            self.last_detail = outcome.detail
            return outcome

        forced = self.has_forced_trigger(external, bot_names=bot_names, cfg=cfg)
        if forced:
            self.wait_state.clear()
            self.record_forced_turn(external, now_wall)
            outcome = TurnGateOutcome(decision="trigger", detail=f"调度=强制触发(@/提及) 频率={frequency:.3f}")
            self.last_detail = outcome.detail
            return outcome

        wait_rem = self.wait_state.remaining_seconds(now_mono)
        if wait_rem > 0.0:
            latest_seq = max(ev.focus_seq for ev in external)
            if not on_new_message_arrival or not self.wait_state.should_resume_group_on_message(
                latest_seq=latest_seq,
                now_mono=now_mono,
            ):
                outcome = TurnGateOutcome(
                    decision="delay",
                    detail=f"主动wait等待中 剩余={wait_rem:.1f}s",
                    delay_seconds=wait_rem,
                )
                self.last_detail = outcome.detail
                return outcome

        if frequency <= 0.0:
            outcome = TurnGateOutcome(decision="wait", detail="群回复频率为0")
            self.last_detail = outcome.detail
            return outcome

        backoff_sec = self.idle_backoff.get_delay_seconds(len(external), cfg, now_mono)
        if backoff_sec > 0.0:
            outcome = TurnGateOutcome(
                decision="delay",
                detail=f"空闲退避中 剩余={backoff_sec:.1f}s 待处理={len(external)}",
                delay_seconds=backoff_sec,
            )
            self.last_detail = outcome.detail
            return outcome

        new_ids = set(self.dynamic_gate.take_uncounted_message_ids([self._event_uid(ev) for ev in external]))
        if new_ids:
            if not self.dynamic_gate.is_round_open(now_wall):
                self._round_message_ids = set()
            self._round_message_ids |= new_ids
            round_msgs = [ev for ev in external if self._event_uid(ev) in self._round_message_ids]
            round_prob = estimate_reply_probability(
                self._build_likelihood_input(round_msgs, bot_names=bot_names, now_wall=now_wall)
            )
            self.dynamic_gate.record_proactive_demand(round_prob, now_wall)

        prob = estimate_reply_probability(
            self._build_likelihood_input(external, bot_names=bot_names, now_wall=now_wall)
        )
        gate_dec = self.dynamic_gate.evaluate(prob, frequency, now_wall)
        if gate_dec.should_trigger:
            self.dynamic_gate.close_round()
            outcome = TurnGateOutcome(decision="trigger", detail=f"动态门控放行: {gate_dec.detail}")
        else:
            outcome = TurnGateOutcome(decision="wait", detail=f"动态门控攒批: {gate_dec.detail}")
        self.last_detail = outcome.detail
        return outcome
