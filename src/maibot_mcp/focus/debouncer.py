"""Fixed message debouncer ported from MaiBot's debounce controller."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

import asyncio

from maibot_mcp.core.config import DebounceMode


@dataclass(frozen=True)
class WaitTimes:
    quiet: float
    active: float
    same_author: float
    different_author: float


WAIT_PROFILES: Dict[str, WaitTimes] = {
    "fast": WaitTimes(1.0, 3.0, 1.0, 0.5),
    "natural": WaitTimes(2.0, 5.0, 2.0, 0.5),
    "steady": WaitTimes(4.0, 7.0, 4.0, 2.0),
}

QUIET_THRESHOLD = 30.0
BARE_IMAGE_MIN_WAIT = 4.0
BATCH_LIMIT = 8.0
MENTION_LIMIT = 1.0
PRIVATE_COMPLETE_WAIT: Dict[str, float] = {
    "fast": 0.4,
    "natural": 0.8,
    "steady": 1.5,
}
PRIVATE_VOICE_WAIT = 0.5
_SENTENCE_END_PUNCT = ("。", "？", "！", "?", "!", "…", "~", "～")
_CONTINUATION_TAIL_PUNCT = ("，", ",", "、", "：", ":", "—", "-")


def _is_complete_private_utterance(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.endswith(_CONTINUATION_TAIL_PUNCT):
        return False
    if len(stripped) >= 4 and stripped.endswith(_SENTENCE_END_PUNCT):
        return True
    return len(stripped) >= 14


class MessageDebouncer:
    """Per-session debouncer; manages batch deadlines without spawning tasks itself."""

    def __init__(self) -> None:
        self._first: Optional[float] = None
        self._last_arrival: Optional[float] = None
        self._last_author: Optional[str] = None
        self._deadline: Optional[float] = None
        self._urgent: Optional[float] = None
        self.changed = asyncio.Event()

    @property
    def deadline(self) -> Optional[float]:
        """Monotonic deadline for the active debounce batch."""
        return self._deadline

    def observe(
        self,
        *,
        author: str,
        is_bare_image: bool,
        is_pure_emoji: bool,
        at_bot: bool,
        received_at: float,
        wall_time: float,
        now: float,
        mode: DebounceMode = "natural",
        chat_type: str = "group",
        text: str = "",
        is_voice: bool = False,
    ) -> str:
        """Update batch deadline and return a human-readable rule explanation."""
        arrival = now - max(0.0, wall_time - received_at)
        previous_arrival = self._last_arrival
        previous_author = self._last_author
        if self._last_arrival is not None:
            arrival = max(arrival, self._last_arrival)
        self._last_arrival = arrival
        self._last_author = author

        if mode == "off":
            self._first = self._first if self._first is not None else arrival
            self._deadline = now
            self.changed.set()
            return "防抖已关闭，立即出批"

        waits = WAIT_PROFILES[mode]
        new_batch = self._first is None
        if new_batch:
            self._first = arrival
        if at_bot:
            urgent = now - max(0.0, wall_time - received_at) + MENTION_LIMIT
            self._urgent = min(self._urgent, urgent) if self._urgent is not None else urgent

        if self._deadline is None or self._deadline > now:
            reasons = []
            limit = self._first + BATCH_LIMIT
            if self._urgent is not None:
                limit = min(limit, self._urgent)
            if new_batch:
                active = previous_arrival is not None and arrival - previous_arrival <= QUIET_THRESHOLD
                if chat_type == "private":
                    # In 1-on-1 private chats a new turn within 30s of the last turn is normal back-and-forth,
                    # not a multi-speaker group flood; cap at quiet profile and fast-flush complete sentences/voice.
                    wait = waits.quiet
                    if is_voice:
                        wait = min(wait, PRIVATE_VOICE_WAIT)
                        reasons.append(f"私聊语音快速开批 {wait:g} 秒")
                    elif not is_bare_image and not is_pure_emoji and _is_complete_private_utterance(text):
                        wait = min(wait, PRIVATE_COMPLETE_WAIT[mode])
                        reasons.append(f"私聊完整句快速开批 {wait:g} 秒")
                    else:
                        reasons.append(f"私聊开批 {wait:g} 秒")
                else:
                    wait = waits.active if active else waits.quiet
                    reasons.append(f"{'活跃' if active else '安静'}开批 {wait:g} 秒")
                if is_bare_image:
                    reasons.append("裸图开批至少 4 秒")
                    wait = max(wait, BARE_IMAGE_MIN_WAIT)
            else:
                wait = waits.same_author if author == previous_author else waits.different_author
                reasons.append(f"{'同人续发' if author == previous_author else '换人'} {wait:g} 秒")
            candidate = arrival + wait
            if is_pure_emoji and not new_batch and self._deadline is not None:
                reasons.append("纯表情包不延长等待")
                candidate = min(candidate, self._deadline)
            if candidate > self._first + BATCH_LIMIT:
                reasons.append("受整批 8 秒上限限制")
            if self._urgent is not None and candidate > self._urgent:
                reasons.append("受@或提及 1 秒上限限制")
            self._deadline = min(candidate, limit)
            reason = "；".join(reasons)
        else:
            reason = "批次已到期，不再延长等待"
        self.changed.set()
        return reason

    def finish(self, *, now: float) -> None:
        """End current wait immediately without allowing further extension."""
        if self._deadline is not None:
            self._deadline = min(self._deadline, now)
        self.changed.set()

    def consume(self) -> None:
        """Consume current batch while preserving last arrival and author for next batch."""
        self._first = None
        self._deadline = None
        self._urgent = None
        self.changed.set()
