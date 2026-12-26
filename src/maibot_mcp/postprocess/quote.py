"""Quote probability and recommendation rules ported from MaiBot group/private scenes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict

import math
import random

from maibot_mcp.core.config import QuoteFrequency


@dataclass(frozen=True)
class QuoteGuidance:
    frequency: QuoteFrequency
    target_distance: int
    probability: float
    recommended: bool
    reason: str

    def to_dict(self) -> Dict[str, object]:
        return {
            "frequency": self.frequency,
            "target_distance": self.target_distance,
            "probability": round(self.probability, 4),
            "recommended": self.recommended,
            "reason": self.reason,
        }


def group_quote_probability(
    *,
    text_length: int,
    previous_sender_self: bool,
    previous_seconds: float,
    frequency: QuoteFrequency,
    target_distance: int,
) -> float:
    """Group chat quote probability formula ported directly from MaiBot."""
    if target_distance < 0:
        raise ValueError("引用目标距离不能为负数")
    if frequency == "never":
        return 0.0
    if frequency not in ("occasionally", "often"):
        raise ValueError(f"未知的群聊引用频率: {frequency}")
    if text_length == 0:
        if previous_sender_self:
            probability = 0.005913471588878362 if previous_seconds <= 3 else 0.013812173277286514
        else:
            probability = 0.025472825783009516 if previous_seconds <= 60 else 0.0108627046866078
    elif previous_sender_self:
        probability = 0.011765162067321502 if previous_seconds <= 3 else 0.07760369512696548
    else:
        probability = 0.20934408508581265 if text_length <= 50 else 0.08614950202149084

    if target_distance == 0:
        distance_multiplier = 0.5
    elif target_distance <= 2:
        distance_multiplier = 1.0
    elif target_distance <= 5:
        distance_multiplier = 1.1
    else:
        distance_multiplier = 1.5
    return min(1.0, probability * (2 if frequency == "often" else 1) * distance_multiplier)


def private_quote_probability(
    *,
    text_length: int,
    previous_sender_self: bool,
    previous_seconds: float,
    previous_burst: int,
    target_distance: int,
    frequency: QuoteFrequency,
) -> float:
    """Private chat quote probability formula ported directly from MaiBot."""
    if target_distance < 0:
        raise ValueError("引用目标距离不能为负数")
    if frequency == "never":
        return 0.0
    if frequency not in ("occasionally", "often"):
        raise ValueError(f"未知的私聊引用频率: {frequency}")
    z = -4.176576611204103
    if previous_sender_self:
        z += -2.0390866101745555 if previous_seconds <= 3 else 0.407259409803155
    else:
        z += 0.6811570734750046 * math.log2(max(1, min(previous_burst, 16)))
    if text_length == 0:
        z -= 3.4527659205203576
    z += 0.521800209819322 * math.log2(min(target_distance + 1, 32))
    probability = 1.0 / (1.0 + math.exp(-z))
    return min(1.0, probability * (2 if frequency == "often" else 1))


def build_quote_guidance(
    *,
    is_group: bool,
    frequency: QuoteFrequency,
    target_distance: int,
    target_text_length: int,
    previous_sender_self: bool,
    previous_seconds: float,
    previous_burst: int = 1,
    target_found: bool = True,
) -> QuoteGuidance:
    """Compute recommended quote decision and explanation for plan_reply."""
    if frequency == "never":
        return QuoteGuidance(
            frequency=frequency,
            target_distance=max(0, target_distance),
            probability=0.0,
            recommended=False,
            reason="配置为 never，不引用目标消息",
        )
    if not target_found:
        return QuoteGuidance(
            frequency=frequency,
            target_distance=max(0, target_distance),
            probability=1.0,
            recommended=True,
            reason="目标消息距当前较远或不在最近窗口内，建议引用以明确指向",
        )
    if is_group:
        prob = group_quote_probability(
            text_length=target_text_length,
            previous_sender_self=previous_sender_self,
            previous_seconds=max(0.0, previous_seconds),
            frequency=frequency,
            target_distance=target_distance,
        )
    else:
        prob = private_quote_probability(
            text_length=target_text_length,
            previous_sender_self=previous_sender_self,
            previous_seconds=max(0.0, previous_seconds),
            previous_burst=max(1, previous_burst),
            target_distance=target_distance,
            frequency=frequency,
        )
    recommended = random.random() < prob
    reason = (
        f"距目标消息间隔 {target_distance} 条，按 {frequency} 档位计算引用概率 {prob:.2f}，"
        f"{'建议引用' if recommended else '建议直接回复不引用'}"
    )
    return QuoteGuidance(
        frequency=frequency,
        target_distance=target_distance,
        probability=prob,
        recommended=recommended,
        reason=reason,
    )
