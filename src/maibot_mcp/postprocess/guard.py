"""Draft and reasoning-leak guard ported from MaiBot gemini_output and reply_draft_guard."""

from __future__ import annotations

from typing import Optional, Sequence, Tuple

import base64
import re


class DraftLeakError(ValueError):
    """Raised when reply text contains unclosed or ambiguous reasoning/draft content."""


class SensitiveLeakError(ValueError):
    """Raised when outbound content matches configured secrets, API key patterns, or host file paths."""


_FULLWIDTH_ASCII = str.maketrans({chr(0xFF01 + i): chr(0x21 + i) for i in range(94)})

_SECRET_DLP_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("API Key (sk-*)", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("GitHub Token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b")),
    ("Silica Grant/WebUI Token", re.compile(r"\b(?:mbmcp|mbui)_[A-Za-z0-9_-]{10,}\b")),
    ("Authorization Bearer Token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    ("PEM Private Key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "配置密钥赋值片段",
        re.compile(r"(?i)\b(?:api_key|http_token|ws_token|access_token|secret_key|private_key)\s*[:=]\s*[\"'][^\"'\r\n]{8,}[\"']"),
    ),
    (
        "本机隐藏凭据目录路径",
        re.compile(
            r"(?i)(?:[\\/]\.gemini[\\/]antigravity[\\/]|(?:^|[\s\"'`(])(?:~|/home/[^\s/]+|/root)[\\/](?:\.ssh|\.gemini|\.aws|\.gnupg)(?:[\\/]|$))"
        ),
    ),
)

_HOST_PATH_DLP_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "本机敏感目录路径",
        re.compile(
            r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/](?:Users|Windows|Program\s*Files(?:\s*\(x86\))?|ProgramData|MaiBot(?:-MCP)?)(?:[\\/]|$)"
        ),
    ),
)

_DLP_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = _SECRET_DLP_PATTERNS + _HOST_PATH_DLP_PATTERNS


_HEADER = r"(?:thinking\s+process|thought\s+process|思考过程|思维链)"
_ANGLE_START = re.compile(rf"⌊\s*{_HEADER}\s*(?:⌉|[:：])", re.IGNORECASE)
_PLAIN_START = re.compile(rf"(?:#{{1,6}}\s+)?(?:\*\*)?{_HEADER}(?:\*\*)?\s*[:：]", re.IGNORECASE)
_XML_START = re.compile(r"<(think|thinking|analysis)>", re.IGNORECASE)
_BRACKET_START = re.compile(r"\[:thought\b", re.IGNORECASE)

_WIDTH_TRANSLATION = str.maketrans("［］＜＞：／", "[]<>:/")
_NAME = r"(?:think(?:ing)?|thought|analysis|reasoning)"
_TITLE = (
    r"(?:thinking[ \t]+process|thought[ \t]+process|reasoning[ \t]+process"
    r"|internal[ \t]+(?:analysis|reasoning)|analyze[ \t]+the[ \t]+user(?:['’]s)?[ \t]+message"
    r"|思考过程|思维链|内部分析|回复草稿)"
)
_XML = re.compile(rf"<[ \t]*(/)?[ \t]*({_NAME})[ \t]*>", re.IGNORECASE)
_BRACKET = re.compile(rf"\[[ \t]*(?::{{1,3}}[ \t]*|/[ \t]*|(?={_NAME}[ \t]*\])){_NAME}\b", re.IGNORECASE)
_EMPTY_BRACKET = re.compile(r"\[[ \t]*:[ \t]*thought[ \t\r\n]*\]", re.IGNORECASE)
_BRACKET_END = re.compile(r"(?m)^[ \t]*\][ \t]*\r?$")
_REPLY_TAG_START = re.compile(r"</?reply\b", re.IGNORECASE)
_REPLY = re.compile(r"<reply>(.*?)</reply>", re.IGNORECASE | re.DOTALL)
_KNOWN_PREFIX = re.compile(r"\A(?:(?:🧠[ \t]*💭|\[::(?:-)?\])[ \t\r\n]*(?:\x60{6}[ \t\r\n]*)?)+")
_KNOWN_SUFFIX = re.compile(r"(?:[ \t\r\n]*\[::-\])+\Z")
_BARE_THOUGHT = re.compile(rf"\A{_NAME}[ \t]*(?:[:：]|\r?\n|\Z)", re.IGNORECASE)
_BUBBLE = re.compile(
    rf"🫧[\uFE0E\uFE0F]?(?:[ \t]*{_TITLE}(?!\w)|{_NAME}(?!\w)|[ \t]+{_NAME}(?=[ \t]*(?::|\r?$)))",
    re.IGNORECASE | re.MULTILINE,
)
_BUBBLE_DIVIDER = re.compile(r"🫧(?![\uFE0E\uFE0F\U0001F3FB-\U0001F3FF\u200D])")
_CORNER = re.compile(rf"[⌊⌈][ \t]*{_TITLE}[ \t]*[⌉⌋:]", re.IGNORECASE)
_CORNER_MARKER = re.compile(rf"(?:[⌊⌈][ \t]*{_TITLE}|{_TITLE}[ \t]*[⌉⌋])", re.IGNORECASE)
_CORNER_REPLY = re.compile(r"(?im)^[ \t]*⌈[ \t]*(?:(?:正式回复|最终回复|final answer)[ \t]*[⌋:]|\r?$)")
_HEADING = re.compile(
    rf"^[ \t]*(?:#{{1,6}}[ \t]+|\d+[.)][ \t]+)?(?:\*\*)?{_TITLE}(?:\*\*)?[ \t]*(?::(?:\*\*)?|\r?$)",
    re.IGNORECASE | re.MULTILINE,
)
_FINAL = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*)?(?:最终回复|正式回复|final answer|final reply)"
    r"(?:\*\*)?[ \t]*(?::(?:\*\*)?|\r?$)"
)
_LITERAL = re.compile(
    r"(?ms)^[ \t]*(\x60{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*\r?$"
    r"|(?<!\x60)(\x60+)(?!\x60)[^\r\n]+?(?<!\x60)\2(?!\x60)"
)


def normalize_gemini_reply(text: str) -> str:
    """Strip leading explicitly-bounded Gemini thinking blocks; raise DraftLeakError on ambiguous leaks."""
    remaining = text.strip()
    changed = False
    while remaining:
        angle = _ANGLE_START.match(remaining)
        xml = _XML_START.match(remaining)
        if angle:
            boundary = re.search(r"(?m)^\s*⌈", remaining[angle.end() :])
            if boundary is None:
                raise DraftLeakError("思考块缺少明确正文分界，已阻止发送。")
            remaining = remaining[angle.end() + boundary.end() :].strip()
        elif xml:
            tags = re.finditer(r"</?(?:think|thinking|analysis)>", remaining, re.IGNORECASE)
            stack = []
            end = None
            for tag in tags:
                name = tag.group().strip("</>").lower()
                if tag.group().startswith("</"):
                    if not stack or stack.pop() != name:
                        raise DraftLeakError("思考标签配对错误，已阻止发送。")
                    if not stack:
                        end = tag.end()
                        break
                else:
                    stack.append(name)
            if end is None:
                raise DraftLeakError("思考标签未闭合，已阻止发送。")
            remaining = remaining[end:].strip()
        elif _BRACKET_START.match(remaining):
            boundary = re.search(r"(?m)^[ \t]*\][ \t]*\r?$", remaining)
            if boundary is None:
                raise DraftLeakError("方括号思考块缺少可靠闭合边界，已阻止发送。")
            remaining = remaining[boundary.end() :].strip()
        elif _PLAIN_START.match(remaining):
            raise DraftLeakError("分析标题后缺少可靠正文边界，已阻止发送。")
        else:
            break
        changed = True
    if changed and not remaining:
        raise DraftLeakError("回复内容仅包含思考过程，已阻止发送。")
    return remaining if changed else text


def _analysis_view(text: str) -> str:
    normalized = text.translate(_WIDTH_TRANSLATION)
    return _LITERAL.sub(lambda match: re.sub(r"[^\r\n]", " ", match[0]), normalized)


def _xml_end(view: str) -> Optional[int]:
    stack = []
    for tag in _XML.finditer(view):
        name = tag[2].lower()
        if not tag[1]:
            stack.append(name)
        elif not stack or stack.pop() != name:
            return None
        elif not stack:
            return tag.end()
    return None


def _unique_boundary(pattern: re.Pattern[str], view: str, start: int) -> Optional[int]:
    matches = pattern.finditer(view, start)
    boundary = next(matches, None)
    if boundary is None or next(matches, None) is not None:
        return None
    return boundary.end()


def _draft_end(text: str, view: str) -> Optional[int]:
    if _XML.match(view):
        return _xml_end(view)
    empty = _EMPTY_BRACKET.match(view)
    if empty:
        if re.match(r"[ \t]*\S", text[empty.end() :]) is not None:
            return empty.end()
        return _unique_boundary(_FINAL, view, empty.end())
    bracket = _BRACKET.match(view)
    if bracket:
        return _unique_boundary(_BRACKET_END, view, bracket.end())
    corner = _CORNER.match(view)
    if corner:
        return _unique_boundary(_CORNER_REPLY, view, corner.end())
    bubble = _BUBBLE.match(view)
    if bubble:
        if _FINAL.search(view, bubble.end()):
            return _unique_boundary(_FINAL, view, bubble.end())
        same_line = view.partition("\n")[0]
        if re.match(r"[ \t]*:", same_line[bubble.end() :]):
            boundary = _unique_boundary(_BUBBLE_DIVIDER, same_line, bubble.end())
            if boundary is not None and same_line[bubble.end() : boundary - 1].strip(" \t:\r"):
                return boundary
        return None
    heading = _HEADING.match(view)
    if heading:
        return _unique_boundary(_FINAL, view, heading.end())
    return 0


def visible_reply(text: str) -> Optional[str]:
    """Return safe sendable text or None when draft/reasoning leak has no reliable boundary."""
    remaining = text.lstrip()
    while remaining:
        view = _analysis_view(remaining)
        boundary = _draft_end(remaining, view)
        if boundary is None:
            return None
        if boundary == 0:
            if any(pattern.search(view) for pattern in (_XML, _BRACKET, _CORNER_MARKER, _BUBBLE, _HEADING)):
                return None
            return text if remaining == text.lstrip() else remaining.rstrip()
        remaining = remaining[boundary:].lstrip()
    return None if text.strip() else text


def clean_reply_body(text: str) -> Optional[str]:
    """Strip recognized draft prefixes/suffixes and enforce visible_reply boundaries."""
    body = _KNOWN_PREFIX.sub("", text.strip())
    body = _KNOWN_SUFFIX.sub("", body).strip()
    if not body:
        return None
    bare_thought = _BARE_THOUGHT.match(body)
    if bare_thought:
        boundary = _unique_boundary(_FINAL, _analysis_view(body), bare_thought.end())
        if boundary is None:
            return None
        body = body[boundary:].strip()
        if not body or _BARE_THOUGHT.match(body):
            return None
    return visible_reply(body)


def extract_tagged_reply(text: str) -> Optional[str]:
    """Extract body when wrapped in a unique valid <reply>...</reply> pair."""
    if len(_REPLY_TAG_START.findall(text)) != 2:
        return None
    match = _REPLY.search(text)
    if match is None:
        return None
    return clean_reply_body(match[1])


def guard_reply_text(
    text: str,
    *,
    enable_gemini_guard: bool = True,
    enable_draft_guard: bool = True,
) -> str:
    """Validate and clean reply text; raises DraftLeakError if internal thoughts might leak."""
    current = text
    if enable_draft_guard and _REPLY_TAG_START.search(current):
        extracted = extract_tagged_reply(current)
        if extracted is None:
            raise DraftLeakError("检测到不完整或包含残留草稿的 <reply> 标签，已阻止发送。")
        current = extracted
    if enable_gemini_guard:
        current = normalize_gemini_reply(current)
    if enable_draft_guard:
        cleaned = clean_reply_body(current)
        if cleaned is None:
            raise DraftLeakError("检测到思考过程/回复草稿残留且缺少明确边界，已阻止发送。")
        current = cleaned
    return current


def _check_dlp_patterns(
    text: str,
    *,
    extra_secrets: Sequence[str],
    patterns: Tuple[Tuple[str, re.Pattern[str]], ...],
) -> None:
    if not text:
        return
    normalized = text.translate(_FULLWIDTH_ASCII)
    lower_norm = normalized.lower()

    for raw_secret in extra_secrets:
        secret = raw_secret.strip()
        if len(secret) < 4:
            continue
        if secret in text or secret in normalized:
            raise SensitiveLeakError("检测到待发送内容包含已配置的真实密钥/Token，已硬拦截。")
        b64_token = base64.b64encode(secret.encode("utf-8")).decode("ascii").rstrip("=")
        if len(b64_token) >= 5 and b64_token in normalized:
            raise SensitiveLeakError("检测到待发送内容包含编码后的真实密钥/Token，已硬拦截。")
        hex_token = secret.encode("utf-8").hex()
        if len(hex_token) >= 8 and hex_token in lower_norm:
            raise SensitiveLeakError("检测到待发送内容包含十六进制编码的真实密钥/Token，已硬拦截。")

    for label, pattern in patterns:
        if pattern.search(normalized):
            raise SensitiveLeakError(f"检测到疑似敏感信息（{label}），服务端已硬拦截。")


def check_outbound_dlp(text: str, *, extra_secrets: Sequence[str] = ()) -> None:
    """Deterministically block outbound text containing live secrets, token patterns, or local host paths."""
    _check_dlp_patterns(text, extra_secrets=extra_secrets, patterns=_DLP_PATTERNS)


def check_secret_dlp(text: str, *, extra_secrets: Sequence[str] = ()) -> None:
    """Block configured secrets, key/token patterns, and hidden credential dirs without blocking normal local paths."""
    _check_dlp_patterns(text, extra_secrets=extra_secrets, patterns=_SECRET_DLP_PATTERNS)
