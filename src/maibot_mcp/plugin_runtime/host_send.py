"""Scoped outbound send guard for plugins with image validation, DLP, and self-message history write-back."""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PIL import Image

import asyncio
import base64

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.postprocess.guard import SensitiveLeakError, check_outbound_dlp
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import parse_session_id

logger = get_logger("plugin_runtime.send")

MAX_PLUGIN_IMAGE_BYTES = 15 * 1024 * 1024
MAX_PLUGIN_IMAGE_PIXELS = 6000 * 6000
MAX_PLUGIN_TEXT_CHARS = 4000

_ALLOWED_IMAGE_FORMATS = {"PNG", "JPEG", "WEBP", "GIF"}
_IMAGE_MIME_AND_EXT: Dict[str, Tuple[str, str]] = {
    "PNG": ("image/png", ".png"),
    "JPEG": ("image/jpeg", ".jpg"),
    "WEBP": ("image/webp", ".webp"),
    "GIF": ("image/gif", ".gif"),
}


def validate_plugin_image_bytes(
    raw_bytes: bytes,
    *,
    max_bytes: int = MAX_PLUGIN_IMAGE_BYTES,
    max_pixels: int = MAX_PLUGIN_IMAGE_PIXELS,
    decode_frames: bool = True,
    max_frames: int = 200,
) -> Tuple[str, int, int]:
    """Verify decoded image bytes are a genuine supported image within size, pixel, and frame bounds."""
    if not raw_bytes:
        raise ValueError("图片数据为空")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"图片体积超出上限 ({len(raw_bytes)} > {max_bytes} 字节)")
    try:
        with Image.open(BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            if fmt not in _ALLOWED_IMAGE_FORMATS:
                raise ValueError(f"不支持的图片格式: {fmt or 'unknown'}")
            w, h = img.size
            if w <= 0 or h <= 0 or (w * h) > max_pixels:
                raise ValueError(f"图片尺寸超出限制: {w}x{h}")
            img.verify()
        if decode_frames:
            with Image.open(BytesIO(raw_bytes)) as img_decode:
                n_frames = int(getattr(img_decode, "n_frames", 1) or 1)
                if n_frames > max_frames:
                    raise ValueError(f"图片动画帧数 ({n_frames}) 超出安全上限 ({max_frames})")
                total_pixels = 0
                for frame_idx in range(n_frames):
                    img_decode.seek(frame_idx)
                    fw, fh = img_decode.size
                    if fw <= 0 or fh <= 0 or (fw * fh) > max_pixels:
                        raise ValueError(f"图片帧分辨率 ({fw}x{fh}) 超出像素安全上限")
                    total_pixels += fw * fh
                    if total_pixels > max_pixels * 4:
                        raise ValueError("图片累计动画像素超出安全上限")
                    img_decode.load()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("数据不是有效的 PNG/JPEG/WebP/GIF 图像") from exc
    mime, _ext = _IMAGE_MIME_AND_EXT[fmt]
    return mime, w, h


def image_ext_from_mime(mime: str) -> str:
    """Map canonical image MIME type to file extension."""
    return {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }.get((mime or "").strip().lower(), ".png")


def decode_plugin_image_base64(image_b64: str) -> bytes:
    """Decode raw or data-URI base64 image payload with bounded size check before decode."""
    cleaned = (image_b64 or "").strip()
    if not cleaned:
        raise ValueError("image_base64 不能为空")
    if cleaned.startswith("base64://"):
        cleaned = cleaned[len("base64://") :]
    elif cleaned.startswith("data:") and "," in cleaned:
        cleaned = cleaned.split(",", 1)[1]
    max_b64_chars = (MAX_PLUGIN_IMAGE_BYTES * 4) // 3 + 1024
    if len(cleaned) > max_b64_chars:
        raise ValueError("Base64 图片载荷超出大小上限")
    try:
        return base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise ValueError(f"Base64 图片解码失败: {exc}") from exc


@dataclass(slots=True)
class ScopedSendGuard:
    """Per-invocation send capability strictly bound to one authorized session and revocable on timeout/disable."""

    plugin_id: str
    session_id: str
    display_name: str
    allow_send: bool
    reply_to_msg_id: str = ""
    is_command_context: bool = False
    revoked: bool = False
    sent_count: int = 0
    send_uncertain: bool = False
    is_still_allowed: Optional[Callable[[], bool]] = None
    before_image_send: Optional[Callable[[str], Optional[str]]] = None
    _sent_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def revoke(self) -> None:
        self.revoked = True

    def check_target(self, stream_id: str = "") -> None:
        if self.revoked or (self.is_still_allowed is not None and not self.is_still_allowed()):
            raise PermissionError("当前插件调用发送权限已被撤销或失效")
        if not self.allow_send:
            raise PermissionError("当前授权未开启插件发送权限 (allow_send=false)")
        requested = stream_id.strip()
        if requested and requested != self.session_id:
            raise PermissionError(
                f"安全拦截：插件 {self.plugin_id} 试图向未授权会话 {requested!r} 发送消息（仅允许 {self.session_id!r}）"
            )


class HostSendService:
    """Trusted host-side message sending & MessageRecord write-back for all plugins."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        onebot: OneBotClient,
        focus_manager: FocusManager,
    ) -> None:
        self._config_manager = config_manager
        self._onebot = onebot
        self._focus_manager = focus_manager

    async def send_text(
        self,
        guard: ScopedSendGuard,
        text: str,
        *,
        stream_id: str = "",
        is_command_reply: bool = False,
        literal_text: bool = False,
    ) -> Dict[str, Any]:
        guard.check_target(stream_id)
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("发送文本不能为空")
        if len(cleaned) > MAX_PLUGIN_TEXT_CHARS:
            cleaned = cleaned[:MAX_PLUGIN_TEXT_CHARS]
        secrets = self._config_manager.collect_secrets() + self._config_manager.collect_provider_keys()
        try:
            check_outbound_dlp(cleaned, extra_secrets=secrets)
        except SensitiveLeakError as exc:
            raise PermissionError(f"DLP 敏感信息拦截: {exc}") from exc

        platform, chat_type, target_id = parse_session_id(guard.session_id)
        async with guard._sent_lock:
            guard.check_target(stream_id)
            try:
                if literal_text:
                    res = await self._onebot.send_message(
                        chat_type=chat_type, target_id=target_id, text=cleaned, convert_mentions=False,
                    )
                else:
                    res = await self._onebot.send_message(chat_type=chat_type, target_id=target_id, text=cleaned)
            except Exception:
                guard.send_uncertain = True
                raise
            msg_id = str(res.get("message_id") or "")
            guard.sent_count += 1
            try:
                await self._focus_manager.record_self_message(
                    session_id=guard.session_id,
                    platform=platform,
                    chat_type=chat_type,
                    target_id=target_id,
                    display_name=guard.display_name or guard.session_id,
                    account_id=self._onebot.bot_qq or "",
                    platform_msg_id=msg_id,
                    text=cleaned,
                    segments=[{"type": "text", "data": {"text": cleaned}}],
                    reply_to_msg_id=guard.reply_to_msg_id,
                    is_command=bool(is_command_reply),
                )
            except Exception as rec_exc:
                logger.warning("插件文本发送后写回本地消息历史失败（消息已确认送达, msg_id=%s）: %s", msg_id, rec_exc)
            return {"success": True, "sent": True, "message_id": msg_id}

    async def send_image_bytes(
        self,
        guard: ScopedSendGuard,
        raw_bytes: bytes,
        *,
        stream_id: str = "",
        caption_note: str = "",
        is_command_reply: bool = False,
    ) -> Dict[str, Any]:
        guard.check_target(stream_id)
        mime, width, height = await asyncio.to_thread(validate_plugin_image_bytes, raw_bytes)
        platform, chat_type, target_id = parse_session_id(guard.session_id)
        async with guard._sent_lock:
            guard.check_target(stream_id)
            if guard.before_image_send is not None:
                deny_msg = guard.before_image_send(caption_note)
                if deny_msg:
                    raise PermissionError(deny_msg)
            try:
                res = await self._onebot.send_message(
                    chat_type=chat_type,
                    target_id=target_id,
                    image_bytes=raw_bytes,
                )
            except Exception:
                guard.send_uncertain = True
                raise
            msg_id = str(res.get("message_id") or "")
            guard.sent_count += 1
            placeholder = f"[已发送图片: {caption_note}]" if caption_note.strip() else "[已发送图片]"
            try:
                await self._focus_manager.record_self_message(
                    session_id=guard.session_id,
                    platform=platform,
                    chat_type=chat_type,
                    target_id=target_id,
                    display_name=guard.display_name or guard.session_id,
                    account_id=self._onebot.bot_qq or "",
                    platform_msg_id=msg_id,
                    text=placeholder,
                    segments=[{"type": "image", "data": {"mime": mime, "width": width, "height": height}}],
                    reply_to_msg_id=guard.reply_to_msg_id,
                    is_command=bool(is_command_reply),
                )
            except Exception as rec_exc:
                logger.warning("插件图片发送后写回本地消息历史失败（图片已确认送达, msg_id=%s）: %s", msg_id, rec_exc)
            return {"success": True, "sent": True, "message_id": msg_id, "mime": mime, "width": width, "height": height}

    async def send_image_base64(
        self,
        guard: ScopedSendGuard,
        image_b64: str,
        *,
        stream_id: str = "",
        caption_note: str = "",
    ) -> Dict[str, Any]:
        raw = await asyncio.to_thread(decode_plugin_image_base64, image_b64)
        return await self.send_image_bytes(guard, raw, stream_id=stream_id, caption_note=caption_note)

    async def send_forward(
        self,
        guard: ScopedSendGuard,
        messages: Sequence[Dict[str, Any]],
        *,
        stream_id: str = "",
    ) -> Dict[str, Any]:
        """Validate, DLP-check, and send a merged forward message (`send.forward`) with history write-back."""
        guard.check_target(stream_id)
        if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)) or not messages:
            raise ValueError("messages 必须为非空转发节点列表")
        if len(messages) > 25:
            raise ValueError("单次合并转发节点数量不能超过 25 条")

        secrets = self._config_manager.collect_secrets() + self._config_manager.collect_provider_keys()
        default_uid = (self._onebot.bot_qq or "10000").strip() or "10000"
        default_nick = (self._config_manager.config.personality.nickname or "插件消息").strip() or "插件消息"

        onebot_nodes: List[Dict[str, Any]] = []
        image_count = 0
        text_preview_parts: List[str] = []

        for raw_msg in messages:
            if not isinstance(raw_msg, dict):
                continue
            node_data = raw_msg.get("data") if (raw_msg.get("type") == "node" and isinstance(raw_msg.get("data"), dict)) else raw_msg
            uid = str(node_data.get("user_id") or node_data.get("uin") or default_uid).strip() or default_uid
            nick = str(
                node_data.get("nickname")
                or node_data.get("user_nickname")
                or node_data.get("name")
                or default_nick
            ).strip() or default_nick
            raw_segs = node_data.get("segments")
            if raw_segs is None:
                raw_segs = node_data.get("content")
            if isinstance(raw_segs, str):
                seg_list: List[Dict[str, Any]] = [{"type": "text", "content": raw_segs}]
            elif isinstance(raw_segs, list):
                seg_list = [s for s in raw_segs if isinstance(s, dict)]
            else:
                seg_list = []

            node_segs: List[Dict[str, Any]] = []
            for seg in seg_list:
                stype = str(seg.get("type") or "").strip().lower()
                sdata = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                if stype == "text":
                    txt = str(sdata.get("text") if "text" in sdata else seg.get("content") or "").strip()
                    if not txt:
                        continue
                    if len(txt) > MAX_PLUGIN_TEXT_CHARS:
                        txt = txt[:MAX_PLUGIN_TEXT_CHARS]
                    try:
                        check_outbound_dlp(txt, extra_secrets=secrets)
                    except SensitiveLeakError as exc:
                        raise PermissionError(f"DLP 敏感信息拦截: {exc}") from exc
                    node_segs.append({"type": "text", "data": {"text": txt}})
                    if len(text_preview_parts) < 2:
                        text_preview_parts.append(txt[:40])
                elif stype in {"image", "emoji"}:
                    image_count += 1
                    if image_count > 20:
                        raise ValueError("单次合并转发图片总数不能超过 20 张")
                    img_payload = str(
                        sdata.get("file")
                        or sdata.get("base64")
                        or seg.get("content")
                        or seg.get("data")
                        or ""
                    ).strip()
                    raw_img = await asyncio.to_thread(decode_plugin_image_base64, img_payload)
                    await asyncio.to_thread(validate_plugin_image_bytes, raw_img)
                    encoded_b64 = base64.b64encode(raw_img).decode("ascii")
                    node_segs.append({"type": "image", "data": {"file": f"base64://{encoded_b64}"}})

            if node_segs:
                onebot_nodes.append(
                    {
                        "type": "node",
                        "data": {
                            "user_id": uid,
                            "nickname": nick,
                            "content": node_segs,
                        },
                    }
                )

        if not onebot_nodes:
            raise ValueError("messages 中缺少有效的文本或图片转发节点")

        platform, chat_type, target_id = parse_session_id(guard.session_id)
        async with guard._sent_lock:
            guard.check_target(stream_id)
            try:
                res = await self._onebot.send_forward_messages(
                    chat_type=chat_type,
                    target_id=target_id,
                    nodes=onebot_nodes,
                )
            except Exception:
                guard.send_uncertain = True
                raise
            msg_id = str(res.get("message_id") or "")
            guard.sent_count += 1
            summary = f"[已发送合并转发: {len(onebot_nodes)}条"
            if image_count > 0:
                summary += f", 含{image_count}张图"
            if text_preview_parts:
                summary += f" | {' / '.join(text_preview_parts)}"
            summary += "]"
            try:
                await self._focus_manager.record_self_message(
                    session_id=guard.session_id,
                    platform=platform,
                    chat_type=chat_type,
                    target_id=target_id,
                    display_name=guard.display_name or guard.session_id,
                    account_id=self._onebot.bot_qq or "",
                    platform_msg_id=msg_id,
                    text=summary,
                    segments=[{"type": "forward", "data": {"node_count": len(onebot_nodes), "image_count": image_count}}],
                    reply_to_msg_id=guard.reply_to_msg_id,
                )
            except Exception as rec_exc:
                logger.warning("插件合并转发后写回本地消息历史失败（转发已确认送达, msg_id=%s）: %s", msg_id, rec_exc)
            return {
                "success": True,
                "sent": True,
                "message_id": msg_id,
                "node_count": len(onebot_nodes),
                "image_count": image_count,
            }
