"""Sentence splitting, kaomoji protection, bracket cleanup, and typing time calculation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import random
import re

from maibot_mcp.core.config import PostProcessConfig

from .chinese_typo import apply_typos_to_pairs
from .guard import guard_reply_text


class EmptyReplyError(ValueError):
    """Raised when reply becomes empty after post-processing."""


@dataclass(frozen=True)
class ProcessedSegment:
    """Single bubble produced by reply post-processing."""

    text: str
    quote_previous: bool = False
    separator: str = ""
    is_correction: bool = False


_BRACKET_CHINESE_RE = re.compile(r"[(\[（](?=.*[\u4e00-\u9fff]).*?[)\]）]")
_KAOMOJI_RE = re.compile(
    r"("
    r"[(\[（【]"
    r"[^()\[\]（）【】]*?"
    r"[^\u4e00-\u9fa5a-zA-Z0-9\s]"
    r"[^()\[\]（）【】]*?"
    r"[)\]）】]"
    r")"
    r"|"
    r"([▼▽・ᴥω･﹏^><≧≦￣｀´∀ヮДд︿﹀へ｡ﾟ╥╯╰︶︹•⁄]{2,15})"
)
_QUOTE_CHARS = {'"', "'", "“", "”", "‘", "’", "「", "」", "『", "』"}
_SEPARATORS = {"，", ",", " ", "。", ";", "\n"}
_CJK_BUBBLE_SEPARATORS = {"，", "。", "；", "\n"}
_CJK_BUBBLE_SPLIT_MIN_CHARS = 24
_CJK_BUBBLE_TINY_PART_MAX_CHARS = 5
_CJK_BUBBLE_MERGE_MAX_CHARS = 24
_CJK_CONDITIONAL_PREFIXES = ("如果", "要是", "虽然", "尽管", "既然", "因为", "只要", "除非", "哪怕", "即使")
_CJK_OPEN_PARENS = {"(", "（", "[", "【"}
_CJK_CLOSE_PARENS = {")", "）", "]", "】"}
_NO_CJK_SPLIT_MARKERS = ("```", "http://", "https://", "::")


def is_english_letter(char: str) -> bool:
    return "a" <= char.lower() <= "z"


def get_western_ratio(paragraph: str) -> float:
    alnum_chars = [char for char in paragraph if char.isalnum()]
    if not alnum_chars:
        return 0.0
    western_count = sum(bool(is_english_letter(char)) for char in alnum_chars)
    return western_count / len(alnum_chars)


def protect_kaomoji(sentence: str) -> Tuple[str, Dict[str, str]]:
    """Replace kaomojis with opaque placeholders prior to punctuation/bracket processing."""
    matches = _KAOMOJI_RE.findall(sentence)
    mapping: Dict[str, str] = {}
    for match in matches:
        kaomoji = match[0] or match[1]
        if kaomoji.startswith("[表情包") and kaomoji.endswith("]"):
            continue
        placeholder = f"__KAOMOJI_{len(mapping)}__"
        sentence = sentence.replace(kaomoji, placeholder, 1)
        mapping[placeholder] = kaomoji
    return sentence, mapping


def recover_kaomoji(sentences: List[str], mapping: Dict[str, str]) -> List[str]:
    recovered: List[str] = []
    for sentence in sentences:
        for placeholder, kaomoji in mapping.items():
            sentence = sentence.replace(placeholder, kaomoji)
        recovered.append(sentence)
    return recovered


def _split_into_sentence_segments(text: str, *, rng: Optional[random.Random] = None) -> List[Tuple[str, str]]:
    rand = rng if rng is not None else random
    text = re.sub(r"\n\s*\n+", "\n", text)
    text = re.sub(r"\n\s*([，,。;\s])", r"\n\1", text)
    text = re.sub(r"([，,。;\s])\s*\n", r"\1\n", text)

    len_text = len(text)
    if len_text < 3:
        return [(text, "")]

    inside_quote = [False] * len_text
    in_quote = False
    current_quote_char = ""
    for idx, ch in enumerate(text):
        if ch in _QUOTE_CHARS:
            if not in_quote:
                in_quote = True
                current_quote_char = ch
                inside_quote[idx] = False
            else:
                if ch == current_quote_char or (ch in {'"', "'"} and current_quote_char in {'"', "'"}):
                    in_quote = False
                    current_quote_char = ""
                inside_quote[idx] = False
        else:
            inside_quote[idx] = in_quote

    segments: List[Tuple[str, str]] = []
    current_segment = ""
    for i, char in enumerate(text):
        if char in _SEPARATORS:
            if inside_quote[i]:
                can_split = False
            elif char == "\n":
                can_split = True
            else:
                can_split = True
                if i > 0 and text[i - 1] in {":", "："}:
                    can_split = False
                if i < len_text - 1 and text[i + 1] in {":", "："}:
                    can_split = False
                if can_split and char == " " and 0 < i < len_text - 1:
                    prev_char = text[i - 1]
                    next_char = text[i + 1]
                    if prev_char in {"-", "—"} or next_char in {"-", "—"}:
                        can_split = False
                    else:
                        prev_alnum = prev_char.isdigit() or is_english_letter(prev_char)
                        next_alnum = next_char.isdigit() or is_english_letter(next_char)
                        if prev_alnum and next_alnum:
                            can_split = False
            if can_split:
                if current_segment:
                    segments.append((current_segment, char))
                elif char in {" ", "\n"}:
                    segments.append(("", char))
                current_segment = ""
            else:
                current_segment += char
        else:
            current_segment += char

    if current_segment:
        segments.append((current_segment, ""))

    segments = [(content, sep) for content, sep in segments if content or sep]
    if not segments:
        return [(text, "")] if text else []

    if len_text < 12:
        split_strength = 0.2
    elif len_text < 32:
        split_strength = 0.6
    else:
        split_strength = 0.7
    merge_probability = 1.0 - split_strength

    merged: List[Tuple[str, str]] = []
    idx = 0
    while idx < len(segments):
        current_content, current_sep = segments[idx]
        if idx + 1 < len(segments) and current_content and current_sep != "\n" and rand.random() < merge_probability:
            next_content, next_sep = segments[idx + 1]
            if next_content:
                merged.append((current_content + current_sep + next_content, next_sep))
            else:
                merged.append((current_content, next_sep))
            idx += 2
        else:
            merged.append((current_content, current_sep))
            idx += 1

    result: List[Tuple[str, str]] = []
    for sentence, sep in merged:
        if not sentence.strip():
            continue
        normalized = re.sub(r"[^\S\r\n]*[\r\n]+[^\S\r\n]*", " ", sentence).strip()
        if normalized:
            result.append((normalized, sep))
    return result


_TRAILING_CLAUSE_PUNCT = frozenset("，,。！？!?；;：:、…~\n ")


def _merge_processed_segments_to_max_count(
    segments: List[ProcessedSegment],
    max_count: int,
) -> List[ProcessedSegment]:
    if len(segments) <= max_count:
        return segments
    if max_count <= 0:
        return []

    segment_count = len(segments)
    group_starts = {0}
    for index, segment in enumerate(segments):
        if segment.is_correction or segment.quote_previous:
            group_starts.add(index)
            if index + 1 < segment_count:
                group_starts.add(index + 1)

    evenly_spaced_starts: List[int] = []
    start_index = 0
    for group_index in range(max_count):
        remaining_segments = segment_count - start_index
        remaining_groups = max_count - group_index
        group_size = (remaining_segments + remaining_groups - 1) // remaining_groups
        evenly_spaced_starts.append(start_index)
        start_index += group_size

    for candidate in evenly_spaced_starts:
        if len(group_starts) >= max_count:
            break
        group_starts.add(candidate)

    sorted_starts = sorted(group_starts)
    merged: List[ProcessedSegment] = []
    for group_index, group_start in enumerate(sorted_starts):
        group_end = sorted_starts[group_index + 1] if group_index + 1 < len(sorted_starts) else segment_count
        group = segments[group_start:group_end]
        parts: List[str] = []
        for position, segment in enumerate(group):
            parts.append(segment.text)
            if position < len(group) - 1:
                if segment.separator:
                    parts.append(segment.separator)
                elif segment.text and segment.text[-1] not in _TRAILING_CLAUSE_PUNCT:
                    parts.append("，")
        merged.append(
            ProcessedSegment(
                text="".join(parts),
                quote_previous=group[0].quote_previous,
                separator=group[-1].separator,
                is_correction=group[0].is_correction,
            )
        )
    return merged


def _get_random_default_reply(nickname: str = "", *, rng: Optional[random.Random] = None) -> str:
    """1:1 port of MaiBot utils._get_random_default_reply."""
    picker = rng if rng is not None else random
    nick = nickname.strip() or "麦麦"
    defaults = [
        f"{nick}不知道哦",
        f"{nick}不知道",
        "不知道哦",
        "不知道",
        "不晓得",
        "懒得说",
        "()",
    ]
    return picker.choice(defaults)


def process_reply_text(
    text: str,
    config: PostProcessConfig,
    *,
    enable_splitter: bool = True,
    enable_chinese_typo: bool = True,
    bot_nickname: str = "",
    rng: Optional[random.Random] = None,
) -> List[ProcessedSegment]:
    """Run guard, kaomoji protection, bracket cleanup, length guard, split, typo, and max-bubble merge."""
    if not text or not text.strip():
        raise EmptyReplyError("回复内容为空，已阻止发送。")
    guarded = guard_reply_text(
        text,
        enable_gemini_guard=config.enable_gemini_guard,
        enable_draft_guard=config.enable_draft_guard,
    )
    if not guarded.strip():
        raise EmptyReplyError("回复内容为空，已阻止发送。")

    if not config.enable_post_process:
        return [ProcessedSegment(text=guarded.strip())]

    if config.enable_kaomoji_protection:
        protected, kaomoji_map = protect_kaomoji(guarded)
    else:
        protected = guarded
        kaomoji_map = {}

    cleaned = protected
    if config.remove_bracket_content:
        cleaned = _BRACKET_CHINESE_RE.sub("", protected).strip()

    # Align 1:1 with MaiBot/src/chat/utils/utils.py:458-468
    if not cleaned:
        return [ProcessedSegment(text="呃呃")]

    max_allowed = config.max_length * 2
    if get_western_ratio(cleaned) < 0.1 and len(cleaned) > max_allowed:
        return [ProcessedSegment(text=_get_random_default_reply(bot_nickname, rng=rng))]

    if config.splitter_enable and enable_splitter:
        split_pairs = _split_into_sentence_segments(cleaned, rng=rng)
    else:
        split_pairs = [(cleaned, "")]

    if enable_chinese_typo and config.typo.enabled:
        typo_rows = apply_typos_to_pairs(split_pairs, config.typo, rng=rng)
        segments = [
            ProcessedSegment(text=seg_text, separator=sep, quote_previous=q_prev, is_correction=is_corr)
            for seg_text, sep, q_prev, is_corr in typo_rows
            if seg_text.strip()
        ]
    else:
        segments = [ProcessedSegment(text=sentence, separator=sep) for sentence, sep in split_pairs]

    if len(segments) > config.max_sentence_num:
        if not config.enable_overflow_return_all:
            return [ProcessedSegment(text=_get_random_default_reply(bot_nickname, rng=rng))]
        segments = [ProcessedSegment(text=cleaned)]

    segments = _merge_processed_segments_to_max_count(segments, config.max_split_num)

    if kaomoji_map:
        recovered = recover_kaomoji([seg.text for seg in segments], kaomoji_map)
        segments = [
            ProcessedSegment(
                text=rec_text,
                quote_previous=seg.quote_previous,
                separator=seg.separator,
                is_correction=seg.is_correction,
            )
            for seg, rec_text in zip(segments, recovered, strict=True)
        ]

    segments = [seg for seg in segments if seg.text.strip()]
    if not segments:
        raise EmptyReplyError("后处理完成后无有效消息段，已阻止发送。")
    return segments


def _split_long_cjk_bubble(text: str) -> List[Tuple[str, str]]:
    """Deterministically split an overly long casual Chinese bubble on CJK punctuation only.

    Never splits on spaces or ASCII commas so English/mixed terms like 'nai5' stay intact.
    """
    cleaned = text.strip()
    if len(cleaned) <= _CJK_BUBBLE_SPLIT_MIN_CHARS:
        return [(cleaned, "")]
    if any(marker in cleaned for marker in _NO_CJK_SPLIT_MARKERS):
        return [(cleaned, "")]

    raw_parts: List[Tuple[str, str]] = []
    buf: List[str] = []
    in_quote = False
    quote_char = ""
    paren_depth = 0

    for ch in cleaned:
        if ch in _QUOTE_CHARS:
            if not in_quote:
                in_quote = True
                quote_char = ch
            elif ch == quote_char or (ch in {'"', "'"} and quote_char in {'"', "'"}):
                in_quote = False
                quote_char = ""
            buf.append(ch)
            continue
        if not in_quote:
            if ch in _CJK_OPEN_PARENS:
                paren_depth += 1
                buf.append(ch)
                continue
            if ch in _CJK_CLOSE_PARENS and paren_depth > 0:
                paren_depth -= 1
                buf.append(ch)
                continue
            if paren_depth == 0 and ch in _CJK_BUBBLE_SEPARATORS:
                piece = "".join(buf).strip()
                if piece:
                    raw_parts.append((piece, ch))
                buf = []
                continue
        buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        raw_parts.append((tail, ""))

    if len(raw_parts) <= 1:
        return [(cleaned, "")]

    # Merge tiny leading fragments or short conditional lead-ins with the next clause.
    merged: List[Tuple[str, str]] = []
    idx = 0
    while idx < len(raw_parts):
        piece, sep = raw_parts[idx]
        while idx + 1 < len(raw_parts) and sep != "\n":
            nxt_piece, nxt_sep = raw_parts[idx + 1]
            is_tiny = len(piece) <= _CJK_BUBBLE_TINY_PART_MAX_CHARS
            is_cond = piece.startswith(_CJK_CONDITIONAL_PREFIXES) and len(piece) <= 12
            if (is_tiny or is_cond) and len(piece) + 1 + len(nxt_piece) <= _CJK_BUBBLE_MERGE_MAX_CHARS:
                piece = f"{piece}{sep}{nxt_piece}"
                sep = nxt_sep
                idx += 1
            else:
                break
        merged.append((piece, sep))
        idx += 1

    # Merge tiny trailing fragment back into the previous bubble if still concise.
    if len(merged) >= 2:
        last_piece, last_sep = merged[-1]
        prev_piece, prev_sep = merged[-2]
        if (
            prev_sep != "\n"
            and len(last_piece) <= _CJK_BUBBLE_TINY_PART_MAX_CHARS
            and len(prev_piece) + 1 + len(last_piece) <= _CJK_BUBBLE_MERGE_MAX_CHARS + 2
        ):
            merged[-2] = (f"{prev_piece}{prev_sep}{last_piece}", last_sep)
            merged.pop()

    return merged


def process_reply_bubbles(
    bubbles: List[str],
    config: PostProcessConfig,
    *,
    enable_chinese_typo: bool = True,
    bot_nickname: str = "",
    reply_style: str = "",
    rng: Optional[random.Random] = None,
) -> List[ProcessedSegment]:
    """Run guard & cleanup over explicitly-segmented bubbles.

    For non-'长回复' casual replies, overly long single bubbles containing CJK
    clause punctuation are cleanly split on CJK punctuation (never spaces).
    """
    allow_cjk_split = (
        config.enable_post_process
        and config.splitter_enable
        and reply_style.strip() != "长回复"
    )
    result: List[ProcessedSegment] = []
    for raw in bubbles:
        if not raw or not raw.strip():
            continue
        segs = process_reply_text(
            raw,
            config,
            enable_splitter=False,
            enable_chinese_typo=enable_chinese_typo,
            bot_nickname=bot_nickname,
            rng=rng,
        )
        if allow_cjk_split:
            for seg in segs:
                if seg.is_correction or seg.quote_previous:
                    result.append(seg)
                    continue
                parts = _split_long_cjk_bubble(seg.text)
                if len(parts) <= 1:
                    result.append(seg)
                else:
                    for part_text, part_sep in parts:
                        result.append(ProcessedSegment(text=part_text, separator=part_sep))
        else:
            result.extend(segs)
    if not result:
        raise EmptyReplyError("气泡列表为空，已阻止发送。")
    if len(result) > config.max_split_num:
        result = _merge_processed_segments_to_max_count(result, config.max_split_num)
    return result


def calculate_typing_time(
    input_string: str,
    *,
    typing_speed: float = 1.0,
    chinese_time: float = 0.3,
    english_time: float = 0.15,
    is_emoji: bool = False,
    is_image: bool = False,
) -> float:
    """Ported typing delay formula from MaiBot; 0.0 when typing_speed <= 0."""
    if typing_speed <= 0:
        return 0.0
    chinese_chars = sum("\u4e00" <= char <= "\u9fff" for char in input_string)
    if not (is_emoji or is_image) and chinese_chars == 1 and len(input_string.strip()) == 1:
        return (chinese_time * 3 + 0.3) * typing_speed
    if is_emoji or is_image:
        total_time = 1.0
    else:
        total_time = 0.0
        for char in input_string:
            total_time += chinese_time if "\u4e00" <= char <= "\u9fff" else english_time
    return total_time * typing_speed
