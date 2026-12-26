"""Streamable HTTP MCP client and lossless wait_events continuation merger for the headless bridge."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import AsyncExitStack
from itertools import count
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from mcp import ClientSession, types
from mcp.client.streamable_http import streamablehttp_client

import base64
import json
import os

from maibot_mcp.core.logging import get_logger

from .agy_process import isolated_agy_home

logger = get_logger("bridge.mcp_client")

_DEFAULT_MCP_URL = "http://127.0.0.1:18781/mcp"
_CLIENT_ID_BASE_COUNTER = count(100_000_000, 1_000_000)
_SESSION_IDENTITY_KEYS = frozenset({"session_id", "display_name", "chat_type"})


def resolve_mcp_connection(
    *,
    mcp_url: str = "",
    mcp_token: str = "",
    mcp_config_path: Optional[Path] = None,
) -> Tuple[str, str]:
    """Resolve maibot-mcp URL and bearer token from CLI args, env vars, or ~/.gemini/config/mcp_config.json."""
    url = mcp_url.strip() or os.environ.get("MAIBOT_MCP_URL", "").strip()
    token = mcp_token.strip() or os.environ.get("MAIBOT_MCP_TOKEN", "").strip()

    cfg_path = mcp_config_path or ((isolated_agy_home() or Path.home()) / ".gemini" / "config" / "mcp_config.json")
    if (not url or not token) and cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            entry = (raw.get("mcpServers") or {}).get("maibot-mcp")
            if isinstance(entry, dict):
                if not url:
                    url = str(entry.get("serverUrl") or entry.get("url") or "").strip()
                if not token:
                    headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
                    auth_val = str(headers.get("Authorization") or headers.get("authorization") or "").strip()
                    if auth_val.lower().startswith("bearer "):
                        token = auth_val[7:].strip()
                    elif auth_val:
                        token = auth_val
        except (OSError, ValueError) as exc:
            logger.warning("读取 MCP 配置文件失败 (%s): %s", cfg_path, exc)

    final_url = url or _DEFAULT_MCP_URL
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise ValueError(
            "未解析到 Silica MCP 鉴权 Token：请通过 --mcp-token / MAIBOT_MCP_TOKEN 提供，"
            f"或在 {cfg_path} 中配置 mcpServers['maibot-mcp'].headers.Authorization"
        )
    return final_url, token


def _merge_event_list(existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Append events while reassembling multi-part split event texts produced by wait_delivery."""
    out = list(existing)
    for raw_ev in incoming:
        if not isinstance(raw_ev, dict):
            continue
        ev = dict(raw_ev)
        part_idx = ev.get("part_index")
        part_total = ev.get("part_total")
        if (
            isinstance(part_idx, int)
            and isinstance(part_total, int)
            and part_idx > 0
            and out
            and out[-1].get("msg_id") == ev.get("msg_id")
            and out[-1].get("_part_total") == part_total
        ):
            out[-1]["text"] = str(out[-1].get("text") or "") + str(ev.get("text") or "")
            out[-1]["_last_part_index"] = part_idx
            if part_idx + 1 >= part_total:
                out[-1].pop("_part_total", None)
                out[-1].pop("_last_part_index", None)
            continue
        if isinstance(part_idx, int) and isinstance(part_total, int) and part_total > 1:
            ev.pop("part_index", None)
            ev.pop("part_total", None)
            ev["_part_total"] = part_total
            ev["_last_part_index"] = part_idx
        out.append(ev)
    return out


def _merge_pre_injection_list(existing: List[Any], incoming: List[Any]) -> List[Any]:
    """Reassemble list items in pre_injections that wait_delivery split with part_index/part_total."""
    out = list(existing)
    for raw_elem in incoming:
        if not isinstance(raw_elem, dict):
            out.append(raw_elem)
            continue
        elem = dict(raw_elem)
        part_idx = elem.get("part_index")
        part_total = elem.get("part_total")
        if (
            isinstance(part_idx, int)
            and isinstance(part_total, int)
            and part_idx > 0
            and out
            and isinstance(out[-1], dict)
            and out[-1].get("_pi_part_total") == part_total
        ):
            prev = out[-1]
            # Find the differing string field split across chunks (all identity fields match prev).
            str_keys = [
                k
                for k, v in elem.items()
                if k not in ("part_index", "part_total")
                and isinstance(v, str)
                and isinstance(prev.get(k), str)
            ]
            split_key = None
            for k in str_keys:
                if prev.get(k) != elem.get(k):
                    split_key = k
                    break
            if split_key is None and str_keys:
                split_key = max(str_keys, key=lambda k: len(str(prev.get(k) or "")))
            if split_key is not None:
                prev[split_key] = str(prev.get(split_key) or "") + str(elem.get(split_key) or "")
            if part_idx + 1 >= part_total:
                prev.pop("_pi_part_total", None)
            continue
        if isinstance(part_idx, int) and isinstance(part_total, int) and part_total > 1:
            elem.pop("part_index", None)
            elem.pop("part_total", None)
            elem["_pi_part_total"] = part_total
        out.append(elem)
    return out


def _merge_pre_injection_dict(
    existing: Dict[str, Any],
    incoming: Dict[str, Any],
    nested_str_parts: Dict[str, List[Tuple[int, str]]],
) -> Dict[str, Any]:
    """Merge a sub-dict inside pre_injections, preserving list chunks and `_part` split string fields."""
    out = dict(existing)
    part_meta = incoming.get("_part") if isinstance(incoming.get("_part"), dict) else None
    part_field = str(part_meta.get("field") or "") if part_meta is not None else ""
    part_idx = int(part_meta.get("part_index") or 0) if part_meta is not None else 0

    for k2, v2 in incoming.items():
        if k2 == "_part":
            continue
        if part_meta is not None and k2 == part_field and isinstance(v2, str):
            nested_str_parts.setdefault(k2, []).append((part_idx, v2))
            continue
        if isinstance(v2, list) and isinstance(out.get(k2), list):
            out[k2] = _merge_pre_injection_list(out[k2], v2)
        elif isinstance(v2, dict) and isinstance(out.get(k2), dict):
            out[k2] = {**out[k2], **v2}
        else:
            out[k2] = list(v2) if isinstance(v2, list) else (dict(v2) if isinstance(v2, dict) else v2)
    return out


def merge_wait_event_pages(pages: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Losslessly merge 1+ paginated compact wait_events payloads into a single dictionary."""
    if not pages:
        return {"status": "idle"}
    if len(pages) == 1:
        single = dict(pages[0])
        single.pop("continuation", None)
        single.pop("prompt_field_parts", None)
        return single

    merged: Dict[str, Any] = {}
    chat_prompt: Dict[str, Any] = {}
    chat_prompt_parts: Dict[str, List[Tuple[int, str]]] = {}
    chat_prompts_whole: Dict[str, Any] = {}
    chat_prompts_parts: Dict[str, List[Tuple[int, str]]] = {}
    sessions_map: OrderedDict[str, Dict[str, Any]] = OrderedDict()
    pre_injections: Dict[str, Any] = {}
    pre_inj_str_parts: Dict[str, List[Tuple[int, str]]] = {}
    pre_inj_nested_parts: Dict[str, Dict[str, List[Tuple[int, str]]]] = {}
    plugin_tools: List[Any] = []

    for page in pages:
        if not isinstance(page, dict):
            continue
        for key, val in page.items():
            if key in ("continuation", "prompt_field_parts", "chat_prompt", "sessions", "pre_injections", "plugin_tools"):
                continue
            merged[key] = val

        # Merge chat_prompt (including split top-level strings AND split per-session chat_prompts entries)
        part_meta = page.get("prompt_field_parts") if isinstance(page.get("prompt_field_parts"), dict) else {}
        cp = page.get("chat_prompt")
        if isinstance(cp, dict):
            for ck, cv in cp.items():
                meta = part_meta.get(ck) if isinstance(part_meta.get(ck), dict) else None
                if ck == "chat_prompts" and isinstance(cv, dict):
                    if meta is not None:
                        p_idx = int(meta.get("part_index") or 0)
                        for sid_k, sid_v in cv.items():
                            if isinstance(sid_v, str):
                                chat_prompts_parts.setdefault(sid_k, []).append((p_idx, sid_v))
                            else:
                                chat_prompts_whole[sid_k] = sid_v
                    else:
                        chat_prompts_whole.update(cv)
                elif meta is not None and isinstance(cv, str):
                    p_idx = int(meta.get("part_index") or 0)
                    chat_prompt_parts.setdefault(ck, []).append((p_idx, cv))
                else:
                    chat_prompt[ck] = cv

        # Merge sessions (including split session header list/string/dict fields)
        for raw_sess in page.get("sessions") or []:
            if not isinstance(raw_sess, dict):
                continue
            sid = str(raw_sess.get("session_id") or "")
            if not sid:
                continue
            if sid not in sessions_map:
                sessions_map[sid] = dict(raw_sess)
                sessions_map[sid]["events"] = _merge_event_list([], list(raw_sess.get("events") or []))
            else:
                cur = sessions_map[sid]
                for sk, sv in raw_sess.items():
                    if sk == "events":
                        cur["events"] = _merge_event_list(list(cur.get("events") or []), list(sv or []))
                    elif sk == "recent_dialogue":
                        cur.setdefault("recent_dialogue", []).extend(sv or [])
                    elif sk in _SESSION_IDENTITY_KEYS:
                        if sk not in cur or cur[sk] in (None, ""):
                            cur[sk] = sv
                    elif sk not in cur or cur[sk] in (None, "", [], {}):
                        cur[sk] = list(sv) if isinstance(sv, list) else (dict(sv) if isinstance(sv, dict) else sv)
                    elif isinstance(cur[sk], list) and isinstance(sv, list):
                        cur[sk].extend(sv)
                    elif isinstance(cur[sk], str) and isinstance(sv, str):
                        cur[sk] = cur[sk] + sv
                    elif isinstance(cur[sk], dict) and isinstance(sv, dict):
                        cur[sk].update(sv)

        # Merge pre_injections (including split lists, split nested dicts with `_part`, and split top-level strings)
        pi = page.get("pre_injections")
        if isinstance(pi, dict):
            part_marker_keys = {k for k in pi if k.endswith("_part") and isinstance(pi.get(k), dict)}
            for pk, pv in pi.items():
                if pk in part_marker_keys:
                    continue
                str_part_meta = pi.get(f"{pk}_part") if isinstance(pi.get(f"{pk}_part"), dict) else None
                if str_part_meta is not None and isinstance(pv, str):
                    p_idx = int(str_part_meta.get("part_index") or 0)
                    pre_inj_str_parts.setdefault(pk, []).append((p_idx, pv))
                    continue
                if isinstance(pv, list):
                    existing_l = pre_injections.get(pk) if isinstance(pre_injections.get(pk), list) else []
                    pre_injections[pk] = _merge_pre_injection_list(existing_l, pv)
                elif isinstance(pv, dict):
                    existing_d = pre_injections.get(pk) if isinstance(pre_injections.get(pk), dict) else {}
                    nested_parts = pre_inj_nested_parts.setdefault(pk, {})
                    pre_injections[pk] = _merge_pre_injection_dict(existing_d, pv, nested_parts)
                else:
                    pre_injections[pk] = pv

        # Merge plugin_tools
        pt = page.get("plugin_tools")
        if isinstance(pt, list):
            plugin_tools.extend(pt)

    for ck, pieces in chat_prompt_parts.items():
        pieces.sort(key=lambda item: item[0])
        chat_prompt[ck] = "".join(text for _, text in pieces)
    if chat_prompts_whole or chat_prompts_parts:
        assembled_cp = dict(chat_prompts_whole)
        for sid_k, pieces in chat_prompts_parts.items():
            pieces.sort(key=lambda item: item[0])
            assembled_cp[sid_k] = "".join(text for _, text in pieces)
        chat_prompt["chat_prompts"] = assembled_cp

    for pk, pieces in pre_inj_str_parts.items():
        pieces.sort(key=lambda item: item[0])
        pre_injections[pk] = "".join(text for _, text in pieces)
    for pk, fields_map in pre_inj_nested_parts.items():
        if fields_map:
            target = pre_injections.setdefault(pk, {})
            if isinstance(target, dict):
                for fk, pieces in fields_map.items():
                    pieces.sort(key=lambda item: item[0])
                    target[fk] = "".join(text for _, text in pieces)
    # Strip internal reassembly markers from pre_injections list elements
    for pv in pre_injections.values():
        if isinstance(pv, list):
            for elem in pv:
                if isinstance(elem, dict):
                    elem.pop("_pi_part_total", None)

    if chat_prompt:
        merged["chat_prompt"] = chat_prompt
    if sessions_map:
        for sess in sessions_map.values():
            for ev in sess.get("events") or []:
                if isinstance(ev, dict):
                    ev.pop("_part_total", None)
                    ev.pop("_last_part_index", None)
        merged["sessions"] = list(sessions_map.values())
    if pre_injections:
        merged["pre_injections"] = pre_injections
    if plugin_tools:
        merged["plugin_tools"] = plugin_tools
    return merged


def _parse_call_tool_result(result: types.CallToolResult) -> Tuple[Dict[str, Any], List[Tuple[bytes, str]]]:
    """Decode JSON text payload and base64 ImageContent attachments from an MCP tool result."""
    text_chunks: List[str] = []
    images: List[Tuple[bytes, str]] = []
    for item in result.content:
        if isinstance(item, types.TextContent):
            text_chunks.append(item.text)
        elif isinstance(item, types.ImageContent):
            try:
                raw_bytes = base64.b64decode(item.data)
                images.append((raw_bytes, item.mimeType or "image/jpeg"))
            except Exception as exc:
                logger.warning("解码 MCP 图片附件失败: %s", exc)
    raw_text = "\n".join(text_chunks).strip()
    if not raw_text:
        return ({"ok": False, "error": "MCP 工具返回空文本"} if result.isError else {}), images
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            return parsed, images
        return {"ok": not result.isError, "data": parsed}, images
    except ValueError:
        return {"ok": not result.isError, "raw_text": raw_text}, images


class McpBridgeClient:
    """Async context-managed Streamable HTTP client for a single maibot-mcp connection."""

    def __init__(
        self,
        *,
        url: str,
        token: str,
        request_timeout_seconds: float = 240.0,
        sse_read_timeout_seconds: float = 360.0,
    ) -> None:
        self.url = url
        self.token = token
        self.request_timeout_seconds = max(30.0, float(request_timeout_seconds))
        self.sse_read_timeout_seconds = max(self.request_timeout_seconds + 30.0, float(sse_read_timeout_seconds))
        self._stack: Optional[AsyncExitStack] = None
        self._session: Optional[ClientSession] = None

    async def __aenter__(self) -> "McpBridgeClient":
        stack = AsyncExitStack()
        try:
            headers = {"Authorization": f"Bearer {self.token}"}
            read_stream, write_stream, _get_sid = await stack.enter_async_context(
                streamablehttp_client(
                    self.url,
                    headers=headers,
                    timeout=self.request_timeout_seconds,
                    sse_read_timeout=self.sse_read_timeout_seconds,
                )
            )
            session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
            # Assign each bridge connection a disjoint JSON-RPC id range so concurrent channel
            # watchers and agy child processes sharing one grant_id never collide on request ids.
            session._request_id = next(_CLIENT_ID_BASE_COUNTER)
            await session.initialize()
            self._stack = stack
            self._session = session
            return self
        except BaseException:
            await stack.aclose()
            raise

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._session = None
        if self._stack is not None:
            stack = self._stack
            self._stack = None
            await stack.aclose()

    async def call_tool(
        self,
        name: str,
        arguments: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], List[Tuple[bytes, str]]]:
        if self._session is None:
            raise RuntimeError("McpBridgeClient 尚未建立连接")
        result = await self._session.call_tool(name, arguments=arguments or {})
        return _parse_call_tool_result(result)

    async def list_focus_chats(self) -> Dict[str, Any]:
        payload, _imgs = await self.call_tool("list_focus_chats", {})
        return payload

    async def wait_events_merged(
        self,
        *,
        session_id: str,
        timeout_seconds: float = 180.0,
        known_prompt_version: str = "",
        compact_wait_result: bool = True,
        session_epoch: int = 0,
        max_continuation_pages: int = 24,
    ) -> Tuple[Dict[str, Any], List[Tuple[bytes, str]]]:
        """Call wait_events and transparently fetch any continuation pages in pure Python (0 LLM tokens)."""
        args: Dict[str, Any] = {
            "session_id": session_id,
            "timeout_seconds": timeout_seconds,
            "known_prompt_version": known_prompt_version,
            "compact_wait_result": compact_wait_result,
        }
        if session_epoch > 0:
            args["session_epoch"] = int(session_epoch)
        first_page, images = await self.call_tool("wait_events", args)
        pages: List[Dict[str, Any]] = [first_page]
        cur = first_page
        for _ in range(max_continuation_pages):
            cont = cur.get("continuation") if isinstance(cur.get("continuation"), dict) else None
            if not cont or not cont.get("has_more"):
                break
            cont_bid = str(cont.get("batch_id") or "").strip()
            next_off = int(cont.get("next_offset") or 0)
            if not cont_bid:
                break
            next_page, extra_imgs = await self.call_tool(
                "wait_events",
                {
                    "session_id": session_id,
                    "continue_batch_id": cont_bid,
                    "continue_offset": next_off,
                    "compact_wait_result": compact_wait_result,
                },
            )
            if extra_imgs:
                images.extend(extra_imgs)
            if next_page.get("ok") is False:
                err_msg = str(next_page.get("error") or "unknown continuation error")
                logger.warning("wait_events 续读分页失败 (sid=%s, cont=%s): %s", session_id, cont_bid, err_msg)
                raise RuntimeError(f"wait_events 续读分页失败 ({cont_bid}): {err_msg}")
            pages.append(next_page)
            cur = next_page
        return merge_wait_event_pages(pages), images
