"""Per-session asynchronous outbound bubble & voice delivery pacer with delivery truncation journaling."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import asyncio
import time

from maibot_mcp.core.logging import get_logger
from maibot_mcp.focus.group_manager import FocusGroupRuntime, FocusManager
from maibot_mcp.postprocess.splitter import ProcessedSegment, calculate_typing_time
from maibot_mcp.onebot.client import OneBotClient, OneBotError

if TYPE_CHECKING:
    from maibot_mcp.media.tts import VoiceTtsService

logger = get_logger("mcp.delivery_pacer")


@dataclass(slots=True)
class DeliveryTruncationNotice:
    """Explicit ledger entry emitted to the next turn when queued outbound items were cut short or failed."""

    batch_id: str
    plan_id: str
    kind: str  # "reply_bubbles" | "voice_clips"
    reason: str  # "interrupted_by_user" | "superseded" | "stale" | "send_failed" | "cleared" | "shutdown"
    delivered_texts: List[str] = field(default_factory=list)
    unsent_texts: List[str] = field(default_factory=list)
    error: str = ""
    created_at: float = field(default_factory=time.time)

    def to_prompt_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "batch_id": self.batch_id,
            "kind": self.kind,
            "reason": self.reason,
            "delivered_count": len(self.delivered_texts),
            "unsent_count": len(self.unsent_texts),
        }
        if self.delivered_texts:
            out["delivered_texts"] = [t[:120] for t in self.delivered_texts[-4:]]
        if self.unsent_texts:
            out["unsent_texts"] = [t[:120] for t in self.unsent_texts[:4]]
        if self.error:
            out["error"] = self.error[:200]
        return out


@dataclass
class VoiceClipSpec:
    """Validated specification for one voice clip in a batch send_voice call."""

    text: str
    tone: str
    intensity: str = "normal"
    scene: str = ""
    heat: str = ""
    lang: str = ""
    subtitle_text: str = ""
    voice: str = ""
    model: str = ""


@dataclass
class _ActiveJob:
    session_id: str
    batch_id: str
    plan_id: str
    kind: str
    cancel_event: asyncio.Event
    delivered_texts: List[str]
    unsent_texts: List[str]
    interrupt_reason: str = ""
    record_notice_on_interrupt: bool = True
    task: Optional[asyncio.Task[None]] = None


class OutboundDeliveryPacer:
    """Delivers trailing bubbles/voice clips per session off the MCP tool call while tracking exact sent state."""

    def __init__(self, *, max_notices_per_session: int = 4) -> None:
        self._max_notices = max(1, int(max_notices_per_session))
        self._active_jobs: Dict[str, _ActiveJob] = {}
        self._notices: Dict[str, List[DeliveryTruncationNotice]] = {}
        self._stopping = False

    def has_pending(self, session_id: str) -> bool:
        job = self._active_jobs.get(session_id.strip())
        return job is not None and job.task is not None and not job.task.done()

    def peek_notices(self, session_id: str) -> List[Dict[str, Any]]:
        items = self._notices.get(session_id.strip()) or []
        return [n.to_prompt_dict() for n in items]

    def pop_notices(self, session_id: str) -> List[Dict[str, Any]]:
        """Atomically drain pending delivery truncation/failure notices for injection into the next turn."""
        items = self._notices.pop(session_id.strip(), [])
        return [n.to_prompt_dict() for n in items]

    def clear_notices(self, session_id: str) -> None:
        self._notices.pop(session_id.strip(), None)

    def _record_notice(self, session_id: str, notice: DeliveryTruncationNotice) -> None:
        if not notice.unsent_texts and not notice.error:
            return
        bucket = self._notices.setdefault(session_id, [])
        bucket.append(notice)
        if len(bucket) > self._max_notices:
            del bucket[:-self._max_notices]

    def interrupt_batch(self, session_id: str, batch_id: str) -> bool:
        job = self._active_jobs.get(session_id)
        if not batch_id or job is None or job.batch_id != batch_id:
            return False
        return self.interrupt_session(session_id, reason="cancelled_by_operator", record_notice=True)

    def interrupt_session(
        self,
        session_id: str,
        *,
        reason: str = "interrupted_by_user",
        record_notice: bool = True,
    ) -> bool:
        """Signal any in-flight paced tail delivery on session_id to stop before sending further items."""
        sid = session_id.strip()
        if not sid:
            return False
        if not record_notice:
            self._notices.pop(sid, None)
        job = self._active_jobs.get(sid)
        if job is None or (job.task is not None and job.task.done()):
            return False
        if not job.cancel_event.is_set():
            job.interrupt_reason = reason
            job.record_notice_on_interrupt = record_notice
            job.cancel_event.set()
            return True
        return False

    def enqueue_reply_tail(
        self,
        *,
        onebot: OneBotClient,
        focus_manager: FocusManager,
        runtime: FocusGroupRuntime,
        session_id: str,
        platform: str,
        chat_type: str,
        target_id: str,
        display_name: str,
        batch_id: str,
        plan_id: str,
        expected_exec_epoch: int,
        expected_watermark: int,
        max_consecutive_stale: int,
        stale_bypassed: bool,
        typing_speed: float,
        last_sent_msg_id: str,
        already_delivered_texts: Sequence[str],
        remaining_segments: Sequence[ProcessedSegment],
        trailing_emoji: Optional[Tuple[str, str, bytes]] = None,
        on_emoji_sent: Optional[Callable[[str], Awaitable[None]]] = None,
        attached_pic_payloads: Sequence[Tuple[str, bytes]] = (),
        tail_done: Optional[asyncio.Future[bool]] = None,
    ) -> int:
        """Queue remaining reply bubbles (and optional trailing emoji/pics) for paced async delivery."""
        if self._stopping:
            return 0
        tail_segs = list(remaining_segments)
        tail_pics = list(attached_pic_payloads)
        if not tail_segs and trailing_emoji is None and not tail_pics:
            return 0

        self.interrupt_session(session_id, reason="superseded", record_notice=True)

        unsent_labels = [seg.text for seg in tail_segs]
        if trailing_emoji is not None:
            unsent_labels.append(f"[表情包: {trailing_emoji[1] or trailing_emoji[0][:8]}]")
        for _ref, _raw in tail_pics:
            unsent_labels.append("[附图]")

        job = _ActiveJob(
            session_id=session_id,
            batch_id=batch_id,
            plan_id=plan_id,
            kind="reply_bubbles",
            cancel_event=asyncio.Event(),
            delivered_texts=list(already_delivered_texts),
            unsent_texts=unsent_labels,
        )

        async def _run() -> None:
            t0 = time.monotonic()
            prev_msg_id = last_sent_msg_id
            sent_tail_count = 0
            stop_reason = ""
            stop_error = ""
            try:
                for idx_offset, seg in enumerate(tail_segs):
                    delay = calculate_typing_time(seg.text, typing_speed=typing_speed)
                    if delay > 0:
                        cancelled = await FocusGroupRuntime._sleep_or_cancel(delay, job.cancel_event)
                        if cancelled:
                            stop_reason = job.interrupt_reason or "interrupted_by_user"
                            break
                    if job.cancel_event.is_set():
                        stop_reason = job.interrupt_reason or "interrupted_by_user"
                        break
                    if expected_exec_epoch != runtime.clear_epoch(session_id):
                        stop_reason = "cleared"
                        job.record_notice_on_interrupt = False
                        break
                    if (
                        max_consecutive_stale > 0
                        and not stale_bypassed
                        and runtime.is_session_stale(session_id, expected_watermark)
                    ):
                        stop_reason = "stale"
                        break

                    bubble_quote = prev_msg_id if (seg.quote_previous and prev_msg_id) else ""
                    res = await onebot.send_message(
                        chat_type=chat_type,
                        target_id=target_id,
                        text=seg.text,
                        quote_msg_id=bubble_quote,
                    )
                    msg_id = str(res.get("message_id") or "")
                    prev_msg_id = msg_id or prev_msg_id
                    sent_tail_count += 1
                    job.delivered_texts.append(seg.text)
                    if job.unsent_texts:
                        job.unsent_texts.pop(0)
                    try:
                        await focus_manager.record_self_message(
                            session_id=session_id,
                            platform=platform,
                            chat_type=chat_type,
                            target_id=target_id,
                            display_name=display_name,
                            account_id=onebot.bot_qq,
                            platform_msg_id=msg_id,
                            text=str(res.get("display_text") or seg.text),
                            segments=res.get("segments", []),
                            reply_to_msg_id=bubble_quote,
                        )
                        runtime.record_reply_activity(session_id, delivered=True)
                    except Exception as exc:
                        logger.warning(
                            "异步打字尾气泡记录自身历史失败 (session=%s, idx=%d, msg_id=%s): %s",
                            session_id,
                            idx_offset + 1,
                            msg_id,
                            exc,
                        )

                if not stop_reason and trailing_emoji is not None:
                    if job.cancel_event.is_set():
                        stop_reason = job.interrupt_reason or "interrupted_by_user"
                    elif expected_exec_epoch != runtime.clear_epoch(session_id):
                        stop_reason = "cleared"
                        job.record_notice_on_interrupt = False
                    else:
                        emo_hash, emo_desc, emo_bytes = trailing_emoji
                        emo_res = await onebot.send_message(
                            chat_type=chat_type,
                            target_id=target_id,
                            image_bytes=emo_bytes,
                            is_emoji=True,
                        )
                        emo_msg_id = str(emo_res.get("message_id") or "")
                        label = f"[表情包: {emo_desc or emo_hash[:8]}]"
                        job.delivered_texts.append(label)
                        if job.unsent_texts:
                            job.unsent_texts.pop(0)
                        if on_emoji_sent is not None:
                            try:
                                await on_emoji_sent(emo_hash)
                            except Exception as exc:
                                logger.warning("异步尾表情包统计失败 (%s): %s", emo_hash[:12], exc)
                        try:
                            await focus_manager.record_self_message(
                                session_id=session_id,
                                platform=platform,
                                chat_type=chat_type,
                                target_id=target_id,
                                display_name=display_name,
                                account_id=onebot.bot_qq,
                                platform_msg_id=emo_msg_id,
                                text=label,
                                segments=emo_res.get("segments", []),
                            )
                        except Exception as exc:
                            logger.warning("异步尾表情包记录历史失败 (msg_id=%s): %s", emo_msg_id, exc)

                if not stop_reason and tail_pics:
                    for pic_ref_id, pic_bytes in tail_pics:
                        if job.cancel_event.is_set():
                            stop_reason = job.interrupt_reason or "interrupted_by_user"
                            break
                        if expected_exec_epoch != runtime.clear_epoch(session_id):
                            stop_reason = "cleared"
                            job.record_notice_on_interrupt = False
                            break
                        pic_res = await onebot.send_message(
                            chat_type=chat_type,
                            target_id=target_id,
                            image_bytes=pic_bytes,
                            is_emoji=False,
                        )
                        pic_msg_id = str(pic_res.get("message_id") or "")
                        job.delivered_texts.append("[图片]")
                        if job.unsent_texts:
                            job.unsent_texts.pop(0)
                        try:
                            await focus_manager.record_self_message(
                                session_id=session_id,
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
                            logger.warning("异步尾附图记录历史失败 (ref=%s, msg_id=%s): %s", pic_ref_id, pic_msg_id, exc)
            except asyncio.CancelledError:
                stop_reason = job.interrupt_reason or "shutdown"
                raise
            except (OneBotError, Exception) as exc:
                stop_reason = "send_failed"
                stop_error = str(exc)
                logger.error(
                    "异步打字尾气泡发送失败 (session=%s, batch=%s, sent_tail=%d): %s",
                    session_id,
                    batch_id,
                    sent_tail_count,
                    exc,
                )
            finally:
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))
                if stop_reason and job.unsent_texts and job.record_notice_on_interrupt and stop_reason != "shutdown":
                    self._record_notice(
                        session_id,
                        DeliveryTruncationNotice(
                            batch_id=batch_id,
                            plan_id=plan_id,
                            kind="reply_bubbles",
                            reason=stop_reason,
                            delivered_texts=list(job.delivered_texts),
                            unsent_texts=list(job.unsent_texts),
                            error=stop_error,
                        ),
                    )
                    logger.info(
                        "异步尾气泡中止 (session=%s, batch=%s, reason=%s, sent_tail=%d, unsent=%d, elapsed=%dms)",
                        session_id,
                        batch_id,
                        stop_reason,
                        sent_tail_count,
                        len(job.unsent_texts),
                        elapsed_ms,
                    )
                else:
                    logger.debug(
                        "异步尾气泡发送完成 (session=%s, batch=%s, sent_tail=%d, elapsed=%dms)",
                        session_id,
                        batch_id,
                        sent_tail_count,
                        elapsed_ms,
                    )
                if tail_done is not None and not tail_done.done():
                    tail_done.set_result(not stop_reason and not job.cancel_event.is_set() and not job.unsent_texts)
                if self._active_jobs.get(session_id) is job:
                    self._active_jobs.pop(session_id, None)

        task = asyncio.create_task(_run(), name=f"pacer.reply.{session_id}")
        job.task = task
        self._active_jobs[session_id] = job
        return len(tail_segs)

    def enqueue_voice_tail(
        self,
        *,
        voice_tts: "VoiceTtsService",
        onebot: OneBotClient,
        focus_manager: FocusManager,
        runtime: FocusGroupRuntime,
        session_id: str,
        platform: str,
        chat_type: str,
        target_id: str,
        display_name: str,
        batch_id: str,
        expected_exec_epoch: int,
        first_clip_duration_s: float,
        already_delivered_texts: Sequence[str],
        remaining_clips: Sequence[VoiceClipSpec],
        tail_done: Optional[asyncio.Future[bool]] = None,
    ) -> int:
        """Pipeline TTS synthesis and paced delivery for remaining clips of a batch send_voice call."""
        if self._stopping:
            return 0
        tail_clips = list(remaining_clips)
        if not tail_clips:
            return 0

        self.interrupt_session(session_id, reason="superseded", record_notice=True)

        job = _ActiveJob(
            session_id=session_id,
            batch_id=batch_id,
            plan_id="",
            kind="voice_clips",
            cancel_event=asyncio.Event(),
            delivered_texts=list(already_delivered_texts),
            unsent_texts=[c.text for c in tail_clips],
        )

        async def _synth_clip(clip: VoiceClipSpec) -> Tuple[Any, Any]:
            route_plan = voice_tts.plan_route(
                session_id=session_id,
                text=clip.text,
                tone=clip.tone,
                intensity=clip.intensity,
                scene=clip.scene,
                heat=clip.heat,
                voice=clip.voice,
            )
            route_summary = f"{route_plan.effective_scene}:{route_plan.raw_tone}->{route_plan.bucket}"
            synth_res = await voice_tts.synthesize(
                clip.text,
                style=route_summary,
                voice=clip.voice,
                model=clip.model,
                ref_id=route_plan.ref_id,
                max_breath_level=route_plan.breath_level,
                infer_overrides=route_plan.infer_overrides,
                allow_same_bucket_fallback=route_plan.allow_same_bucket_fallback,
                enforce_length=True,
                text_lang=clip.lang,
            )
            return route_plan, synth_res

        async def _run() -> None:
            prev_duration_s = max(0.0, float(first_clip_duration_s))
            sent_tail_count = 0
            stop_reason = ""
            stop_error = ""
            try:
                for clip in tail_clips:
                    if job.cancel_event.is_set():
                        stop_reason = job.interrupt_reason or "interrupted_by_user"
                        break
                    if expected_exec_epoch != runtime.clear_epoch(session_id):
                        stop_reason = "cleared"
                        job.record_notice_on_interrupt = False
                        break

                    # Pipeline: synthesize next clip concurrently while pacing against previous clip's playback duration.
                    pace_wait_s = min(max(0.6, prev_duration_s * 0.65), 8.0)
                    t_step = time.monotonic()

                    async with voice_tts.session_lock(session_id):
                        allowed, deny_reason, _meta = voice_tts.reserve_send_slot(session_id)
                        if not allowed:
                            stop_reason = "send_failed"
                            stop_error = deny_reason or "语音额度或冷却受限"
                            break
                        slot_committed = False
                        try:
                            route_plan, synth_res = await _synth_clip(clip)
                            rem_pace = pace_wait_s - (time.monotonic() - t_step)
                            if rem_pace > 0.05:
                                cancelled = await FocusGroupRuntime._sleep_or_cancel(rem_pace, job.cancel_event)
                                if cancelled:
                                    stop_reason = job.interrupt_reason or "interrupted_by_user"
                                    break
                            if job.cancel_event.is_set():
                                stop_reason = job.interrupt_reason or "interrupted_by_user"
                                break
                            if expected_exec_epoch != runtime.clear_epoch(session_id):
                                stop_reason = "cleared"
                                job.record_notice_on_interrupt = False
                                break

                            send_res = await onebot.send_voice(
                                chat_type=chat_type,
                                target_id=target_id,
                                audio_bytes=synth_res.audio_bytes,
                                transcript=clip.text,
                            )
                            msg_id = str(send_res.get("message_id") or "")
                            try:
                                audio_path = await voice_tts.cache_audio(
                                    synth_res.audio_bytes,
                                    synth_res.mime_type,
                                    session_id=session_id,
                                )
                            except Exception:
                                audio_path = ""

                            voice_tts.router.commit_decision(
                                route_plan,
                                display_name=display_name,
                                actual_ref_id=synth_res.ref_id,
                            )
                            try:
                                await voice_tts.record_sent(
                                    session_id=session_id,
                                    display_name=display_name,
                                    result=synth_res,
                                    source="mcp",
                                    message_id=msg_id,
                                    audio_path=audio_path,
                                    release_reservation=True,
                                )
                                slot_committed = True
                            except Exception as exc:
                                logger.warning("批量语音记录账本失败 (session=%s): %s", session_id, exc)

                            sent_tail_count += 1
                            prev_duration_s = float(synth_res.duration_seconds or 2.0)
                            job.delivered_texts.append(clip.text)
                            if job.unsent_texts:
                                job.unsent_texts.pop(0)
                            try:
                                await focus_manager.record_self_message(
                                    session_id=session_id,
                                    platform=platform,
                                    chat_type=chat_type,
                                    target_id=target_id,
                                    display_name=display_name,
                                    account_id=onebot.bot_qq,
                                    platform_msg_id=msg_id,
                                    text=str(send_res.get("display_text") or f"[语音消息: {clip.text}]"),
                                    segments=send_res.get("segments", []),
                                )
                                runtime.record_reply_activity(session_id, delivered=True)
                            except Exception as exc:
                                logger.warning("批量语音记录自身消息失败 (session=%s): %s", session_id, exc)

                            if clip.subtitle_text:
                                try:
                                    sub_res = await onebot.send_message(
                                        chat_type=chat_type,
                                        target_id=target_id,
                                        text=clip.subtitle_text,
                                    )
                                    await focus_manager.record_self_message(
                                        session_id=session_id,
                                        platform=platform,
                                        chat_type=chat_type,
                                        target_id=target_id,
                                        display_name=display_name,
                                        account_id=onebot.bot_qq,
                                        platform_msg_id=str(sub_res.get("message_id") or ""),
                                        text=str(sub_res.get("display_text") or clip.subtitle_text),
                                        segments=sub_res.get("segments", []),
                                    )
                                except Exception as exc:
                                    if tail_done is not None and not tail_done.done():
                                        tail_done.set_result(False)
                                    logger.warning("批量语音配套字幕发送失败 (session=%s): %s", session_id, exc)
                        finally:
                            if not slot_committed:
                                voice_tts.release_send_slot(session_id)
            except asyncio.CancelledError:
                stop_reason = job.interrupt_reason or "shutdown"
                raise
            except Exception as exc:
                stop_reason = "send_failed"
                stop_error = str(exc)
                logger.error(
                    "批量语音尾片发送失败 (session=%s, batch=%s, sent_tail=%d): %s",
                    session_id,
                    batch_id,
                    sent_tail_count,
                    exc,
                )
            finally:
                if stop_reason and job.unsent_texts and job.record_notice_on_interrupt and stop_reason != "shutdown":
                    self._record_notice(
                        session_id,
                        DeliveryTruncationNotice(
                            batch_id=batch_id,
                            plan_id="",
                            kind="voice_clips",
                            reason=stop_reason,
                            delivered_texts=list(job.delivered_texts),
                            unsent_texts=list(job.unsent_texts),
                            error=stop_error,
                        ),
                    )
                    logger.info(
                        "批量语音尾片中止 (session=%s, batch=%s, reason=%s, sent_tail=%d, unsent=%d)",
                        session_id,
                        batch_id,
                        stop_reason,
                        sent_tail_count,
                        len(job.unsent_texts),
                    )
                if tail_done is not None and not tail_done.done():
                    tail_done.set_result(not stop_reason and not job.cancel_event.is_set() and not job.unsent_texts)
                if self._active_jobs.get(session_id) is job:
                    self._active_jobs.pop(session_id, None)

        task = asyncio.create_task(_run(), name=f"pacer.voice.{session_id}")
        job.task = task
        self._active_jobs[session_id] = job
        return len(tail_clips)

    async def stop(self, *, timeout_seconds: float = 3.0) -> None:
        """Cancel and drain all active pacer tasks cleanly during shutdown."""
        self._stopping = True
        jobs = list(self._active_jobs.values())
        self._active_jobs.clear()
        tasks: List[asyncio.Task[None]] = []
        for job in jobs:
            job.interrupt_reason = "shutdown"
            job.record_notice_on_interrupt = False
            job.cancel_event.set()
            if job.task is not None and not job.task.done():
                job.task.cancel()
                tasks.append(job.task)
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                logger.warning("OutboundDeliveryPacer 停止等待超时 (%.1fs)", timeout_seconds)
