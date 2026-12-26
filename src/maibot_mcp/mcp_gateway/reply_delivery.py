"""Unified reply delivery, host-policy-bound attachment sending, and immediate per-item receipt settlement."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Tuple

import asyncio
import time

from maibot_mcp.core.config import AppConfig
from maibot_mcp.core.logging import get_logger
from maibot_mcp.focus.group_manager import FocusGroupRuntime, FocusManager
from maibot_mcp.plugin_runtime.attachments import AttachmentSend, PendingAttachment
from maibot_mcp.postprocess.splitter import ProcessedSegment, calculate_typing_time
from maibot_mcp.onebot.client import OneBotClient, OneBotError

if TYPE_CHECKING:
    from maibot_mcp.mcp_gateway.delivery_pacer import OutboundDeliveryPacer
    from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager

logger = get_logger("mcp.reply_delivery")


def compact_send_receipt(receipt: Dict[str, Any]) -> Dict[str, Any]:
    """Project a full send_receipt ledger into a compact summary retaining all confirmed delivery counts."""
    compact: Dict[str, Any] = {
        "sent_count": int(receipt.get("sent_count") or 0),
    }
    msg_ids = [
        str(m.get("platform_msg_id") or m.get("message_id") or "")
        for m in (receipt.get("messages") or [])
        if isinstance(m, dict) and (m.get("platform_msg_id") or m.get("message_id"))
    ]
    if msg_ids:
        compact["sent_msg_ids"] = msg_ids
    if receipt.get("quoted_msg_id"):
        compact["quoted_msg_id"] = receipt["quoted_msg_id"]
    if receipt.get("emoji") is not None:
        compact["emoji_sent"] = True
    elif receipt.get("emoji_requested") and not receipt.get("emoji_matched"):
        compact["emoji_sent"] = False
    for field, items in receipt.items():
        if isinstance(items, list) and items and (field.endswith(("_pics", "_images")) or field in receipt.get("attachment_fields", [])):
            compact[f"{field}_sent"] = len(items)
    if receipt.get("partial_sent"):
        compact["partial_sent"] = True
    if int(receipt.get("queued_remaining") or 0) > 0:
        compact["queued_remaining"] = int(receipt["queued_remaining"])
        compact["delivery_mode"] = str(receipt.get("delivery_mode") or "async_pacer")
    if receipt.get("aborted_stale"):
        compact["aborted_stale"] = True
    if receipt.get("replayed"):
        compact["replayed"] = True
    if receipt.get("error"):
        compact["error"] = receipt["error"]
    return compact


async def validate_and_authorize_reply_attachments(
    *,
    plugin_runtime: Optional["PluginRuntimeManager"],
    target_session_id: str,
    display_name: str,
    grant_allow_send: bool,
    attachments: list[PendingAttachment],
) -> dict[str, Any] | None:
    """Fail before sending text if any requested attachment cannot be sent."""
    for pending in attachments:
        spec = pending.spec
        hint = f"batch_id 仍有效，请检查会话权限或移除失效的 {spec.argument} 后重试 execute_reply。"
        if plugin_runtime is None or not plugin_runtime.is_plugin_enabled(pending.plugin_id):
            return {"ok": False, "error_type": "plugin_unavailable", "error": f"{spec.label}插件未启用", "hint": hint}
        guard, denied = plugin_runtime.authorize_attachment_send(
            pending.plugin_id, session_id=target_session_id, display_name=display_name, allow_send=grant_allow_send,
        )
        if guard is None or denied:
            return {"ok": False, "error_type": "plugin_policy_denied", "error": denied or "未授权", "hint": hint}
        guard.revoke()
        pending.ids, pending.skipped = await spec.validate(pending.ids, target_session_id)
        if not pending.ids:
            detail = "; ".join(f"{item[spec.id_field]}: {item['reason']}" for item in pending.skipped)
            return {"ok": False, "error_type": spec.invalid_error, "error": detail or "附件已失效",
                    "skipped": pending.skipped, "hint": hint}
    return None


@dataclass(slots=True)
class ReplyDeliveryOutcome:
    receipt: Dict[str, Any]
    op_status: str
    plan_status: str
    any_delivered: bool
    send_error: Optional[str]
    first_send_at: Optional[float]
    sent_messages: List[Dict[str, Any]]
    sent_pics: List[Dict[str, Any]]
    sent_attachments: dict[str, list[dict[str, Any]]]
    emoji_sent: Optional[Dict[str, Any]]
    last_send_at: Optional[float] = None
    delivery_done_at: float = 0.0
    typing_sleep_ms: int = 0
    queued_remaining: int = 0
    delivery_mode: str = "sync"


async def deliver_execute_reply(
    *,
    cfg: AppConfig,
    onebot: OneBotClient,
    focus_manager: FocusManager,
    plugin_runtime: Optional["PluginRuntimeManager"],
    runtime: FocusGroupRuntime,
    grant_id: str,
    grant_allow_send: bool,
    plan_id: str,
    batch_id: str,
    idempotency_key: str,
    target_session_id: str,
    platform: str,
    chat_type: str,
    target_id: str,
    display_name: str,
    expected_exec_epoch: int,
    expected_watermark: int,
    max_consecutive_stale: int,
    stale_bypassed: bool,
    deadline: float,
    cancel_event: asyncio.Event,
    quote_msg_id: str,
    effective_mentions: Optional[List[str]],
    segments: List[ProcessedSegment],
    emoji_payload: Optional[Tuple[str, str, bytes]],
    emoji_position: str,
    emoji_requested: bool,
    emoji_matched: bool,
    on_emoji_sent: Optional[Callable[[str], Awaitable[None]]] = None,
    attached_pic_payloads: List[Tuple[str, bytes]],
    attachments: tuple[PendingAttachment, ...] = (),
    side_effects: Dict[str, Any],
    pacer: Optional["OutboundDeliveryPacer"] = None,
    tail_done: Optional[asyncio.Future[bool]] = None,
    interrupted: Optional[Callable[[], bool]] = None,
) -> ReplyDeliveryOutcome:
    """Deliver all reply components with immediate per-item settlement and unified receipt ledger."""
    sent_messages: List[Dict[str, Any]] = []
    sent_pics: List[Dict[str, Any]] = []
    sent_attachments = {a.spec.receipt: a.sent for a in attachments}
    emoji_sent: Optional[Dict[str, Any]] = None
    aborted_stale = False
    aborted_cancelled = False
    send_error: Optional[str] = None
    first_send_at: Optional[float] = None
    last_send_at: Optional[float] = None
    typing_sleep_total_s: float = 0.0
    queued_remaining: int = 0
    queued_trailing_items: int = 0
    delivery_mode: str = "sync"

    def _mark_sent() -> None:
        nonlocal first_send_at, last_send_at
        now = time.time()
        if first_send_at is None:
            first_send_at = now
        last_send_at = now

    def _cleared_or_interrupted() -> bool:
        return (cancel_event.is_set() or expected_exec_epoch != runtime.clear_epoch(target_session_id)
                or (interrupted is not None and interrupted()))

    def _is_batch_still_valid() -> bool:
        return not cancel_event.is_set() and not _cleared_or_interrupted()

    async def _send_sticker_once() -> Dict[str, Any]:
        nonlocal first_send_at, last_send_at, emoji_sent
        if _cleared_or_interrupted():
            raise RuntimeError("当前发送已被打断或清空，中止在途表情发送")
        assert emoji_payload is not None
        emo_hash, emo_desc, emo_bytes = emoji_payload
        emo_res = await onebot.send_message(
            chat_type=chat_type,
            target_id=target_id,
            image_bytes=emo_bytes,
            is_emoji=True,
        )
        if first_send_at is None:
            _mark_sent()
        else:
            last_send_at = time.time()
        emo_msg_id = str(emo_res.get("message_id") or "")
        sticker_receipt = {
            "emoji_hash": emo_hash,
            "message_id": emo_msg_id,
            "description": emo_desc,
        }
        emoji_sent = sticker_receipt
        if on_emoji_sent is not None:
            try:
                await on_emoji_sent(emo_hash)
            except Exception as exc:
                logger.warning("记录表情包使用统计失败 (%s): %s", emo_hash[:12], exc)
        try:
            await focus_manager.record_self_message(
                session_id=target_session_id,
                platform=platform,
                chat_type=chat_type,
                target_id=target_id,
                display_name=display_name,
                account_id=onebot.bot_qq,
                platform_msg_id=emo_msg_id,
                text=f"[表情包: {emo_desc or emo_hash[:8]}]",
                segments=emo_res.get("segments", []),
            )
        except Exception as exc:
            logger.warning("记录自身表情包消息历史失败 (msg_id=%s): %s", emo_msg_id, exc)
        return sticker_receipt

    async def _send_bubble(idx: int, bubble_text: str, *, quote_previous: bool = False) -> Dict[str, Any]:
        nonlocal first_send_at, last_send_at
        if _cleared_or_interrupted():
            raise RuntimeError("当前发送已被打断或清空，中止在途回复发送")
        bubble_quote = (
            quote_msg_id
            if idx == 0
            else (
                sent_messages[-1]["message_id"]
                if (quote_previous and sent_messages and sent_messages[-1].get("message_id"))
                else ""
            )
        )
        res = await onebot.send_message(
            chat_type=chat_type,
            target_id=target_id,
            text=bubble_text,
            quote_msg_id=bubble_quote,
            mention_user_ids=effective_mentions if idx == 0 else None,
        )
        if first_send_at is None:
            _mark_sent()
        else:
            last_send_at = time.time()
        msg_id = str(res.get("message_id") or "")
        bubble_receipt = {"bubble_index": idx, "message_id": msg_id, "text": bubble_text}
        sent_messages.append(bubble_receipt)
        try:
            await focus_manager.record_self_message(
                session_id=target_session_id,
                platform=platform,
                chat_type=chat_type,
                target_id=target_id,
                display_name=display_name,
                account_id=onebot.bot_qq,
                platform_msg_id=msg_id,
                text=str(res.get("display_text") or bubble_text),
                segments=res.get("segments", []),
                reply_to_msg_id=bubble_quote,
            )
        except Exception as exc:
            logger.warning("记录自身文本回复历史失败 (msg_id=%s): %s", msg_id, exc)
        return bubble_receipt

    try:
        async def send_attachment(item: PendingAttachment) -> None:
            if _cleared_or_interrupted() or plugin_runtime is None:
                raise RuntimeError("附件已被打断或清空")
            manager = plugin_runtime
            guard, deny = manager.authorize_attachment_send(
                item.plugin_id, session_id=target_session_id, display_name=display_name,
                allow_send=grant_allow_send, is_still_allowed=_is_batch_still_valid,
            )
            if guard is None or deny:
                raise RuntimeError(deny or "附件发送未授权")

            async def send_image(data: bytes, caption_note: str) -> dict[str, Any]:
                return await manager.host_send.send_image_bytes(guard, data, caption_note=caption_note)

            def record(receipt: dict[str, Any]) -> None:
                item.sent.append(receipt)
                _mark_sent()

            async def invoke(name: str, args: dict[str, Any]) -> Any:
                return await manager.call_tool(
                    tool_id=f"{item.plugin_id}.{name}", arguments=args, grant_id=grant_id,
                    session_id=target_session_id, display_name=display_name, allow_send=grant_allow_send,
                    batch_id=batch_id, is_still_allowed=_is_batch_still_valid,
                )

            try:
                await item.spec.send(AttachmentSend(item, target_session_id, _is_batch_still_valid, record, send_image, invoke))
            finally:
                guard.revoke()

        for item in attachments:
            await send_attachment(item)

        if emoji_payload is not None and not segments:
            await _send_sticker_once()
        elif emoji_payload is not None and emoji_position == "parallel" and segments:
            first_res, sticker_res = await asyncio.gather(
                _send_bubble(0, segments[0].text),
                _send_sticker_once(),
                return_exceptions=True,
            )
            parallel_errors: List[str] = []
            if isinstance(first_res, BaseException):
                parallel_errors.append(str(first_res) or type(first_res).__name__)
            if isinstance(sticker_res, BaseException):
                parallel_errors.append(str(sticker_res) or type(sticker_res).__name__)
            if parallel_errors:
                raise RuntimeError("; ".join(parallel_errors))
            if pacer is not None and len(segments) > 1:
                if interrupted and interrupted():
                    raise RuntimeError("续聊被新消息打断，不再排队发送尾气泡")
                queued_remaining = pacer.enqueue_reply_tail(
                    tail_done=tail_done,
                    onebot=onebot,
                    focus_manager=focus_manager,
                    runtime=runtime,
                    session_id=target_session_id,
                    platform=platform,
                    chat_type=chat_type,
                    target_id=target_id,
                    display_name=display_name,
                    batch_id=batch_id,
                    plan_id=plan_id,
                    expected_exec_epoch=expected_exec_epoch,
                    expected_watermark=expected_watermark,
                    max_consecutive_stale=max_consecutive_stale,
                    stale_bypassed=stale_bypassed,
                    typing_speed=cfg.post_process.typing_speed,
                    last_sent_msg_id=str(sent_messages[-1].get("message_id") or "") if sent_messages else "",
                    already_delivered_texts=[str(m.get("text") or "") for m in sent_messages],
                    remaining_segments=segments[1:],
                    attached_pic_payloads=attached_pic_payloads,
                )
                queued_trailing_items = len(attached_pic_payloads)
                delivery_mode = "async_pacer"
            else:
                for idx in range(1, len(segments)):
                    seg = segments[idx]
                    delay = calculate_typing_time(seg.text, typing_speed=cfg.post_process.typing_speed)
                    budget = max(0.0, deadline - time.monotonic() - 2.0)
                    sleep_for = min(delay, budget)
                    if sleep_for > 0:
                        t_sleep = time.monotonic()
                        cancelled = await FocusGroupRuntime._sleep_or_cancel(sleep_for, cancel_event)
                        typing_sleep_total_s += max(0.0, time.monotonic() - t_sleep)
                        if cancelled:
                            aborted_cancelled = True
                            break
                    if (
                        max_consecutive_stale > 0
                        and not stale_bypassed
                        and runtime.is_session_stale(target_session_id, expected_watermark)
                    ):
                        aborted_stale = True
                        break
                    await _send_bubble(idx, seg.text, quote_previous=seg.quote_previous)
        else:
            if emoji_payload is not None and emoji_position == "before":
                await _send_sticker_once()
            if pacer is not None and len(segments) > 1:
                await _send_bubble(0, segments[0].text, quote_previous=segments[0].quote_previous)
                trailing_emoji = emoji_payload if (emoji_payload is not None and emoji_position == "after") else None
                if interrupted and interrupted():
                    raise RuntimeError("续聊被新消息打断，不再排队发送尾气泡")
                queued_remaining = pacer.enqueue_reply_tail(
                    tail_done=tail_done,
                    onebot=onebot,
                    focus_manager=focus_manager,
                    runtime=runtime,
                    session_id=target_session_id,
                    platform=platform,
                    chat_type=chat_type,
                    target_id=target_id,
                    display_name=display_name,
                    batch_id=batch_id,
                    plan_id=plan_id,
                    expected_exec_epoch=expected_exec_epoch,
                    expected_watermark=expected_watermark,
                    max_consecutive_stale=max_consecutive_stale,
                    stale_bypassed=stale_bypassed,
                    typing_speed=cfg.post_process.typing_speed,
                    last_sent_msg_id=str(sent_messages[-1].get("message_id") or "") if sent_messages else "",
                    already_delivered_texts=[str(m.get("text") or "") for m in sent_messages],
                    remaining_segments=segments[1:],
                    trailing_emoji=trailing_emoji,
                    on_emoji_sent=on_emoji_sent,
                    attached_pic_payloads=attached_pic_payloads,
                )
                queued_trailing_items = (1 if trailing_emoji is not None else 0) + len(attached_pic_payloads)
                delivery_mode = "async_pacer"
            else:
                for idx, seg in enumerate(segments):
                    if idx > 0:
                        delay = calculate_typing_time(seg.text, typing_speed=cfg.post_process.typing_speed)
                        budget = max(0.0, deadline - time.monotonic() - 2.0)
                        sleep_for = min(delay, budget)
                        if sleep_for > 0:
                            t_sleep = time.monotonic()
                            cancelled = await FocusGroupRuntime._sleep_or_cancel(sleep_for, cancel_event)
                            typing_sleep_total_s += max(0.0, time.monotonic() - t_sleep)
                            if cancelled:
                                aborted_cancelled = True
                                break
                        if (
                            max_consecutive_stale > 0
                            and not stale_bypassed
                            and runtime.is_session_stale(target_session_id, expected_watermark)
                        ):
                            aborted_stale = True
                            break
                    await _send_bubble(idx, seg.text, quote_previous=seg.quote_previous)
                if (
                    emoji_payload is not None
                    and emoji_position == "after"
                    and not aborted_stale
                    and not aborted_cancelled
                ):
                    await _send_sticker_once()

        if attached_pic_payloads and delivery_mode != "async_pacer" and not aborted_stale and not aborted_cancelled:
            for pic_ref_id, pic_bytes in attached_pic_payloads:
                if _cleared_or_interrupted():
                    raise RuntimeError("当前发送已被打断或清空，中止在途附图发送")
                pic_res = await onebot.send_message(
                    chat_type=chat_type,
                    target_id=target_id,
                    image_bytes=pic_bytes,
                    is_emoji=False,
                )
                if first_send_at is None:
                    _mark_sent()
                else:
                    last_send_at = time.time()
                pic_msg_id = str(pic_res.get("message_id") or "")
                sent_pics.append({"ref": pic_ref_id, "message_id": pic_msg_id})
                try:
                    await focus_manager.record_self_message(
                        session_id=target_session_id,
                        platform=platform,
                        chat_type=chat_type,
                        target_id=target_id,
                        display_name=display_name,
                        account_id=onebot.bot_qq,
                        platform_msg_id=pic_msg_id,
                        text="[图片]",
                        segments=pic_res.get("segments", []),
                    )
                except Exception as exc:
                    logger.warning("记录自身附图历史失败 (msg_id=%s): %s", pic_msg_id, exc)
    except (OneBotError, Exception) as exc:
        send_error = str(exc)
        logger.error(
            "execute_reply 发送失败 (plan_id=%s, sent=%d, attachments=%d, emoji=%s): %s",
            plan_id,
            len(sent_messages),
            sum(map(len, sent_attachments.values())),
            bool(emoji_sent),
            exc,
        )

    any_delivered = (
        bool(sent_messages)
        or (emoji_sent is not None)
        or bool(sent_pics)
        or any(sent_attachments.values())
    )
    total_planned = (
        len(segments)
        + sum(len(a.ids) for a in attachments)
        + len(attached_pic_payloads)
        + (1 if emoji_payload is not None else 0)
    )
    total_delivered = (
        len(sent_messages)
        + sum(map(len, sent_attachments.values()))
        + len(sent_pics)
        + (1 if emoji_sent is not None else 0)
    )
    total_accounted = total_delivered + queued_remaining + queued_trailing_items
    partial_sent = (0 < total_accounted < total_planned) or (bool(send_error) and any_delivered)

    receipt: Dict[str, Any] = {
        "plan_id": plan_id,
        "batch_id": batch_id,
        "idempotency_key": idempotency_key,
        "session_id": target_session_id,
        "display_name": display_name,
        "quoted_msg_id": quote_msg_id if sent_messages else "",
        "sent_count": len(sent_messages),
        "total_bubbles": len(segments),
        **({"queued_remaining": queued_remaining, "delivery_mode": delivery_mode} if queued_remaining > 0 else {}),
        "partial_sent": partial_sent,
        "emoji": emoji_sent,
        "emoji_requested": emoji_requested,
        "emoji_matched": emoji_matched,
        "attached_pics": sent_pics,
        **sent_attachments,
        **({"attachment_fields": list(sent_attachments)} if sent_attachments else {}),
        **{a.spec.receipt + "_skipped": a.skipped for a in attachments if a.skipped},
        **{k: v for a in attachments for k, v in a.extra.items()},
        "has_newer_events": runtime.is_session_stale(target_session_id, expected_watermark),
        "stale_bypassed": stale_bypassed,
        "aborted_stale": aborted_stale,
        "aborted_cancelled": aborted_cancelled,
        "side_effects": side_effects,
        "messages": sent_messages,
        "replayed": False,
    }
    if send_error:
        receipt["error"] = send_error
        op_status = "UNKNOWN" if any_delivered else "FAILED"
        plan_status = "COMPLETED" if any_delivered else "CANCELLED"
    else:
        op_status = "SUCCEEDED" if any_delivered else "CANCELLED"
        plan_status = "COMPLETED"

    return ReplyDeliveryOutcome(
        receipt=receipt,
        op_status=op_status,
        plan_status=plan_status,
        any_delivered=any_delivered,
        send_error=send_error,
        first_send_at=first_send_at,
        sent_messages=sent_messages,
        sent_pics=sent_pics,
        sent_attachments=sent_attachments,
        emoji_sent=emoji_sent,
        last_send_at=last_send_at,
        delivery_done_at=time.time(),
        typing_sleep_ms=int(round(typing_sleep_total_s * 1000)),
        queued_remaining=queued_remaining,
        delivery_mode=delivery_mode,
    )
