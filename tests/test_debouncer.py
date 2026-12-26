"""Unit tests for MessageDebouncer ported from MaiBot."""

from __future__ import annotations

from maibot_mcp.focus.debouncer import (
    BARE_IMAGE_MIN_WAIT,
    BATCH_LIMIT,
    MENTION_LIMIT,
    QUIET_THRESHOLD,
    MessageDebouncer,
)


def test_quiet_vs_active_and_profiles() -> None:
    d = MessageDebouncer()
    now = 100.0
    reason1 = d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=now,
        wall_time=now,
        now=now,
        mode="natural",
    )
    assert "安静开批 2 秒" in reason1
    assert d.deadline == now + 2.0

    d.consume()
    now2 = now + 10.0  # within QUIET_THRESHOLD (30s) -> active
    reason2 = d.observe(
        author="u2",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=now2,
        wall_time=now2,
        now=now2,
        mode="natural",
    )
    assert "活跃开批 5 秒" in reason2
    assert d.deadline == now2 + 5.0

    d.consume()
    now3 = now2 + QUIET_THRESHOLD + 5.0
    reason3 = d.observe(
        author="u2",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=now3,
        wall_time=now3,
        now=now3,
        mode="steady",
    )
    assert "安静开批 4 秒" in reason3
    assert d.deadline == now3 + 4.0


def test_bare_image_and_pure_emoji_rules() -> None:
    d = MessageDebouncer()
    now = 200.0
    reason = d.observe(
        author="u1",
        is_bare_image=True,
        is_pure_emoji=False,
        at_bot=False,
        received_at=now,
        wall_time=now,
        now=now,
        mode="fast",
    )
    assert "裸图开批至少 4 秒" in reason
    assert d.deadline == now + BARE_IMAGE_MIN_WAIT

    # Pure emoji should not extend existing batch deadline
    later = now + 3.5
    reason2 = d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=True,
        at_bot=False,
        received_at=later,
        wall_time=later,
        now=later,
        mode="fast",
    )
    assert "纯表情包不延长等待" in reason2
    assert d.deadline == now + BARE_IMAGE_MIN_WAIT


def test_batch_cap_and_mention_urgent_cap() -> None:
    d = MessageDebouncer()
    t0 = 500.0
    d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=t0,
        wall_time=t0,
        now=t0,
        mode="steady",
    )
    assert d.deadline == t0 + 4.0

    # Same author keeps extending until capped at BATCH_LIMIT (8s)
    t1 = t0 + 3.5
    d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=t1,
        wall_time=t1,
        now=t1,
        mode="steady",
    )
    assert d.deadline == t0 + 7.5

    t2 = t0 + 6.0
    reason_cap = d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=t2,
        wall_time=t2,
        now=t2,
        mode="steady",
    )
    assert "8 秒上限" in reason_cap
    assert d.deadline == t0 + BATCH_LIMIT

    # @bot forces urgent 1s cap
    t3 = t0 + 6.2
    reason_at = d.observe(
        author="u2",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=True,
        received_at=t3,
        wall_time=t3,
        now=t3,
        mode="steady",
    )
    assert "1 秒上限" in reason_at
    assert d.deadline == t3 + MENTION_LIMIT


def test_off_mode_flushes_immediately() -> None:
    d = MessageDebouncer()
    now = 42.0
    d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=now,
        wall_time=now,
        now=now,
        mode="off",
    )
    assert d.deadline == now
