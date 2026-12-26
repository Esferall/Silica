"""Unit tests for draft/think guard, splitter, kaomoji protection, typing pacer, and quote guidance."""

from __future__ import annotations

import pytest
import random

from maibot_mcp.core.config import PostProcessConfig
from maibot_mcp.postprocess.guard import DraftLeakError, guard_reply_text
from maibot_mcp.postprocess.quote import build_quote_guidance
from maibot_mcp.postprocess.splitter import (
    EmptyReplyError,
    calculate_typing_time,
    process_reply_bubbles,
    process_reply_text,
)


def test_guard_strips_bounded_thought_blocks() -> None:
    assert guard_reply_text("<think>internal notes</think>晚上好呀") == "晚上好呀"
    assert guard_reply_text("⌊思考过程⌉\n分析中...\n⌈\n好的没问题") == "好的没问题"
    assert guard_reply_text("[:thought\n先看看语境\n]\n哈哈确实") == "哈哈确实"
    assert guard_reply_text("草稿\n<reply>真正要发的话</reply>") == "真正要发的话"


@pytest.mark.parametrize(
    "bad_text",
    [
        "<think>未闭合的思考内容，你好",
        "思考过程：用户问我吃了吗\n我应该回答吃了",
        "[:thought\n没有独立闭合行的草稿",
        "前面正常话 🫧thought 突然混入草稿",
        "<think>只有思考没有正文</think>",
    ],
)
def test_guard_blocks_ambiguous_draft_leaks(bad_text: str) -> None:
    with pytest.raises(DraftLeakError):
        guard_reply_text(bad_text)


def test_splitter_protects_kaomoji_removes_brackets_and_caps_bubbles() -> None:
    cfg = PostProcessConfig(
        enable_post_process=True,
        remove_bracket_content=True,
        splitter_enable=True,
        max_split_num=4,
        enable_kaomoji_protection=True,
    )
    raw = "今天天气真好呀(微微一笑)，我们去吃饭吧。\n顺便买杯奶茶，还有甜点，再逛一逛，最后回家 (・ω・) ≧▽≦"
    segs = process_reply_text(raw, cfg, rng=random.Random(42))
    assert 1 <= len(segs) <= 4
    joined = "".join(s.text for s in segs)
    assert "(微微一笑)" not in joined
    assert "(・ω・)" in joined
    assert "≧▽≦" in joined


def test_empty_after_bracket_cleanup_matches_maibot_fallback() -> None:
    cfg = PostProcessConfig(enable_post_process=True, remove_bracket_content=True)
    segs = process_reply_text("(沉默点头)", cfg)
    assert [s.text for s in segs] == ["呃呃"]
    with pytest.raises(EmptyReplyError):
        process_reply_text("   ", cfg)


def test_explicit_bubbles_skip_resplit_and_enforce_guard() -> None:
    cfg = PostProcessConfig(max_split_num=3)
    segs = process_reply_bubbles(["第一句，不拆开", "第二句"], cfg)
    assert [s.text for s in segs] == ["第一句，不拆开", "第二句"]

    with pytest.raises(DraftLeakError):
        process_reply_bubbles(["正常气泡", "<think>泄漏草稿"], cfg)


def test_explicit_bubbles_split_long_casual_cjk_only_and_preserve_long_style() -> None:
    cfg = PostProcessConfig(max_split_num=4, splitter_enable=True)
    # Casual multi-clause bubble > 24 chars splits cleanly on Chinese punctuation.
    casual = "我又看了眼昨天拍的山顶日出，前景的松树刚好挡住了太阳，打算周末换个角度重新拍一张"
    segs = process_reply_bubbles([casual], cfg, reply_style="简短表达")
    assert [s.text for s in segs] == [
        "我又看了眼昨天拍的山顶日出",
        "前景的松树刚好挡住了太阳",
        "打算周末换个角度重新拍一张",
    ]

    # Spaces around English words like 'webp' are NEVER split.
    mixed = "今天导出的相册已经转成 webp 了，这片金黄色的晚霞看着真漂亮"
    mixed_segs = process_reply_bubbles([mixed], cfg, reply_style="简短表达")
    assert [s.text for s in mixed_segs] == [
        "今天导出的相册已经转成 webp 了",
        "这片金黄色的晚霞看着真漂亮",
    ]

    # Short conditional lead-in stays joined with its consequence clause.
    cond = "要是下周还想去，就提前买好往返车票吧，省得再排队买票"
    cond_segs = process_reply_bubbles([cond], cfg, reply_style="正常回复")
    assert [s.text for s in cond_segs] == [
        "要是下周还想去，就提前买好往返车票吧",
        "省得再排队买票",
    ]

    # '长回复' preserves the full bubble unsplit, as do prompt tags/URLs.
    long_segs = process_reply_bubbles([casual], cfg, reply_style="长回复")
    assert [s.text for s in long_segs] == [casual]

    tag_bubble = "0.45::artist:sample_artist::，用这组参数试一下日落的效果"
    tag_segs = process_reply_bubbles([tag_bubble], cfg, reply_style="简短表达")
    assert [s.text for s in tag_segs] == [tag_bubble]


def test_explicit_bubbles_overflow_merge_preserves_clause_separator() -> None:
    cfg = PostProcessConfig(max_split_num=4, splitter_enable=True)
    segs = process_reply_bubbles(
        [
            "到了山顶",
            "这一趟爬上来真的很值得",
            "山谷里弥漫着白雾",
            "那边还停着一架小小的直升机",
            "快来看照片吧",
        ],
        cfg,
        reply_style="正常回复",
    )
    assert len(segs) == 4
    joined_all = " | ".join(s.text for s in segs)
    assert "值得山谷" not in joined_all
    assert "白雾那边" not in joined_all
    assert "直升机快来" not in joined_all


def test_typing_time_and_quote_guidance() -> None:
    assert calculate_typing_time("你好世界", typing_speed=0.0) == 0.0
    assert calculate_typing_time("好", typing_speed=1.0) > 1.0
    assert calculate_typing_time("hello", typing_speed=1.0) > 0.0

    never_g = build_quote_guidance(
        is_group=True,
        frequency="never",
        target_distance=5,
        target_text_length=20,
        previous_sender_self=False,
        previous_seconds=5.0,
    )
    assert never_g.recommended is False
    assert never_g.probability == 0.0

    far_g = build_quote_guidance(
        is_group=True,
        frequency="occasionally",
        target_distance=50,
        target_text_length=20,
        previous_sender_self=False,
        previous_seconds=10.0,
        target_found=False,
    )
    assert far_g.recommended is True
    assert far_g.probability == 1.0
