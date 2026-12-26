"""Foreground MCP protocol tools: wait_events, plan_reply, send_and_wait, and history/forward tools."""

from __future__ import annotations

from maibot_mcp.plugin_runtime.native import agent_features

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from mcp import types
from sqlmodel import or_, select

import asyncio
import base64
import datetime
import json
import random
import re
import time

if TYPE_CHECKING:
    from maibot_mcp.core.llm_client import OpenAICompatClient
    from maibot_mcp.core.schedule import ScheduleService
    from maibot_mcp.emoji.manager import EmojiManager
    from maibot_mcp.learning.service import LearningService
    from maibot_mcp.media.files import ChatFileManager
    from maibot_mcp.media.local_dirs import LocalDirectoryService
    from maibot_mcp.memory.service import MemoryService
    from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager

from maibot_mcp.core.config import AppConfig, AttentionDriftConfig, ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import (
    ChatSessionRecord,
    ExpressionRecord,
    McpGrantRecord,
    McpOperationRecord,
    McpPlanRecord,
    MessageRecord,
    ReasoningTraceRecord,
)
from maibot_mcp.core.turn_control import delivery_stop, read_succeeded
from maibot_mcp.focus.group_manager import MAX_CHAT_CONTINUES, FocusBatch, FocusGroupRuntime, FocusManager
from maibot_mcp.focus.sharing import resolve_effective_talk_value, rule_matches
from maibot_mcp.learning.expression_selector import (
    sample_expression_candidates,
    select_mmr_diverse_expressions,
)
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.media.tts import (
    GPT_SOVITS_MODEL_IDS,
    TTS_TEXT_LANGS,
    VoiceTtsError,
    VoiceTtsService,
    validate_voice_id,
)
from maibot_mcp.media.tts_router import (
    INT_TO_HEAT,
    TTS_HEATS,
    TTS_INTENSITIES,
    TTS_SCENES,
    TTS_TONES,
    TtsRoutingError,
)
from maibot_mcp.memory.injection import is_lightweight_private_chat_for_config
from maibot_mcp.plugin_runtime.attachments import PendingAttachment
from maibot_mcp.plugin_runtime.contracts import (
    BatchContextView,
    BatchUserMessageView,
    PluginToolResult,
)
from maibot_mcp.postprocess.anti_slop import (
    GateClass,
    OutboundSlopRadar,
    SessionExpressionTracker,
    TurnObservation,
    analyze_outbound_bubbles,
    classify_batch_gate,
    is_cliche_expression,
    sanitize_historical_bot_line,
)
from maibot_mcp.postprocess.chinese_typo import build_keyword_reaction_prompt
from maibot_mcp.postprocess.guard import DraftLeakError, SensitiveLeakError, check_outbound_dlp, guard_reply_text
from maibot_mcp.postprocess.quote import build_quote_guidance
from maibot_mcp.postprocess.splitter import (
    EmptyReplyError,
    calculate_typing_time,
    process_reply_bubbles,
    process_reply_text,
)
from maibot_mcp.onebot.client import OneBotClient, OneBotError
from maibot_mcp.onebot.models import InboundEvent, InboundFile, InboundImage, parse_session_id

from .auth import parse_grant_allowed_sids
from .interests import change_interest, recall_interest
from .delivery_pacer import OutboundDeliveryPacer, VoiceClipSpec
from .reply_delivery import (
    compact_send_receipt,
    deliver_execute_reply,
    validate_and_authorize_reply_attachments,
)
from .wait_delivery import (
    COMPACT_MAX_TEXT_BYTES,
    DEFAULT_CONTEXT_BUDGET_CHARS,
    WaitDeliveryController,
    apply_context_budget,
    build_authorized_chat_prompt,
    infer_focus_group_chat_type,
    measure_mcp_json_bytes,
)

logger = get_logger("mcp.protocol")

PreInjectionHook = Callable[[FocusBatch], Awaitable[Dict[str, Any]]]

MCP_INSTRUCTIONS = (
    "你是通过 Silica 接入 QQ 聊天流的外部主脑。支持单层通道直回协议（推荐）与两阶段/双层协议：\n"
    "1. 新窗口首次启动按所属通道调用 wait_events(session_id=..., known_prompt_version='', compact_wait_result=true) 获取完整提示词与冷启动交接；后续调用回传服务端返回的 prompt_version；status='idle' 时继续调用 wait_events。\n"
    "2. 收到 status='events' 与 batch_id 后，每个会话条目已预注入 recent_dialogue、expression_candidates、quote_guidance 及记忆/图片记忆/黑话画像（若 lightweight_mode=true 则为轻量化私聊，按需手动查记忆）：\n"
    "   - 若决定沉默或稍后再看，调用 plan_reply(batch_id=..., action='silence'|'wait', wait_session_id=..., compact_wait_result=true) 原地继续等待下一批消息。\n"
    "   - 单层通道直回模式（方案 A）：常规对话直接调用 execute_reply(batch_id=..., session_id=..., text/bubbles=..., emoji_emotion=..., emoji_content=..., context_emoji=..., attach_pics=..., wait_after_send=true, wait_session_id=..., compact_wait_result=true)，"
    "一次调用完成防连发活锁校验、表情包语义采样或上下文转发表情/原图、文本拆句发送，并在同一调用内原地阻塞等待同通道下一批消息。\n"
    "   - 亦兼容双层 Replier 模式（wait_after_send=false）及传统两步调用：plan_reply(action='reply') -> send_and_wait(plan_id, idempotency_key, ...)。\n"
    "   - 表情包节奏克制：正常对话以纯文字为主，只有情绪转折、整活吐槽或接表情包时才配发；若事件中已内联 known_description（[表情包: ...]），直接看文字描述即可，无需重复看图。\n"
    "3. 支持按需调用 schedule（定时提醒）、recall_message（仅限撤回白名单群内机器人自己刚发的消息；/clear 仅限授权管理员通过聊天指令触发，不向模型开放）。\n"
    "4. 若返回 stale=true，说明目标会话收到新消息，请基于返回的 updated_chat 重新规划（execute_reply 内置连发防活锁上限）。\n"
    "5. 严禁把思考过程或草稿混入回复正文。"
)

LONG_POLL_TOOLS = frozenset({"wait_events", "plan_reply", "send_and_wait", "execute_reply", "wait_reply_task"})
_BG_HINT_COOLDOWN_SECONDS = 600.0
_PRIVATE_HOT_DIALOGUE_MAX_MSGS = 28
_PRIVATE_HOT_DIALOGUE_MAX_BYTES = 1800
_PRIVATE_HANDOFF_DEDICATED_BYTES = 5600
_PRIVATE_HANDOFF_SHARED_BYTES = 2800
_PRIVATE_HANDOFF_MAX_MSGS = 140
_PRIVATE_HANDOFF_RAW_RECENT_MSGS = 28
_PRIVATE_HANDOFF_TIMELINE_DEDICATED_CHARS = 900
_PRIVATE_HANDOFF_TIMELINE_SHARED_CHARS = 650
_PRIVATE_PROFILE_REFRESH_BATCHES = 8


@dataclass
class _WarmReplierWaiter:
    channel: str
    deadline_mono: float
    future: asyncio.Future[Dict[str, Any]]


class McpProtocolService:
    """Stateless-friendly tool dispatcher bound to FocusManager, OneBotClient, and SQLite."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        db: DatabaseManager,
        focus_manager: FocusManager,
        onebot: OneBotClient,
        image_pipeline: ImagePipeline,
        memory_service: Optional["MemoryService"] = None,
        emoji_manager: Optional["EmojiManager"] = None,
        learning_service: Optional["LearningService"] = None,
        llm_client: Optional["OpenAICompatClient"] = None,
        chat_files: Optional["ChatFileManager"] = None,
        local_dirs: Optional["LocalDirectoryService"] = None,
        schedule_service: Optional["ScheduleService"] = None,
        plugin_runtime: Optional["PluginRuntimeManager"] = None,
        voice_tts: Optional[VoiceTtsService] = None,
    ) -> None:
        self._config_manager = config_manager
        self._db = db
        self._focus_manager = focus_manager
        self._onebot = onebot
        self._image_pipeline = image_pipeline
        self._memory = memory_service
        self._emoji = emoji_manager
        self._learning = learning_service
        self._llm = llm_client
        self._chat_files = chat_files
        self._local_dirs = local_dirs
        self._schedule = schedule_service
        self._plugin_runtime = plugin_runtime
        self._voice_tts = voice_tts
        self._wait_delivery = WaitDeliveryController()
        self._pre_injection_hooks: List[PreInjectionHook] = []
        self._state_injections: dict[str, None] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._expr_vec_cache: Dict[str, List[float]] = {}
        self._staged_batch_notes: Dict[str, Dict[str, str]] = {}
        self._delivered_expr_state: Dict[Tuple[str, str], Tuple[str, int]] = {}
        self._channel_delivered_expr_ids: Dict[Tuple[str, str], Dict[int, None]] = {}
        self._delivered_plugin_catalog_ver: Dict[Tuple[str, str], str] = {}
        self._prompt_deferred_scopes: set[Tuple[str, str]] = set()
        self._delivered_session_prompts: Dict[Tuple[str, str], Dict[str, str]] = {}
        self._handed_off_sids: Dict[Tuple[str, str], set[str]] = {}
        self._delivered_profiles: Dict[Tuple[str, str, str, str], Tuple[str, int]] = {}
        self._pending_continuation_commits: Dict[Tuple[str, str], Dict[str, Any]] = {}
        # Survives a model/bridge restart, never a host restart or /clear.
        self._conversation_notes: Dict[Tuple[str, str], Tuple[float, Dict[str, str]]] = {}
        self._scope_session_epochs: Dict[Tuple[str, str], int] = {}
        self._delivered_dialogue_db_ids: Dict[Tuple[str, str, str], int] = {}
        self._delivered_pre_inj_hashes: Dict[Tuple[str, str, str], str] = {}
        self._batch_timing_anchors: Dict[str, Dict[str, Any]] = {}
        self._last_expr_metrics: Dict[str, Dict[str, Any]] = {}
        self._private_event_seqs: Dict[Tuple[str, str, str], int] = {}
        self._reply_waiters: Dict[str, List[_WarmReplierWaiter]] = {}
        self._pending_reply_tasks: Dict[str, List[Tuple[float, Dict[str, Any]]]] = {}
        self._replier_warm_streak: Dict[str, int] = {}
        self._cold_wake_notices: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._verified_nested_forwards: Dict[Tuple[str, str], int] = {}
        self._last_bg_hint_at: float | None = None
        self._anti_slop_radar = OutboundSlopRadar()
        self._expr_exposure = SessionExpressionTracker()
        self._delivery_pacer = OutboundDeliveryPacer()
        self._wait_delivery.record_prompt_baselines(self._config_manager.config)
        focus_manager.register_session_clear_hook(self.on_session_cleared)
        focus_manager.register_pre_ingest_hook(self._on_inbound_event_interrupt_pacer)

    async def _on_inbound_event_interrupt_pacer(self, event: InboundEvent) -> None:
        if not event.is_self and event.event_kind == "message" and not event.is_notify and not event.is_command:
            self._delivery_pacer.interrupt_session(event.session_id, reason="interrupted_by_user", record_notice=True)

    async def close(self) -> None:
        await self._delivery_pacer.stop()
        bg = list(self._bg_tasks)
        for t in bg:
            if not t.done():
                t.cancel()
        if bg:
            await asyncio.gather(*bg, return_exceptions=True)
        self._bg_tasks.clear()

    def on_session_cleared(self, session_id: str) -> None:
        cleaned = session_id.strip()
        if not cleaned:
            return
        self._delivery_pacer.interrupt_session(cleaned, reason="cleared", record_notice=False)
        for key in [key for key in self._conversation_notes if key[1] == cleaned]:
            self._conversation_notes.pop(key, None)
        self._wait_delivery.invalidate_session(cleaned)
        self._pending_reply_tasks.pop(cleaned, None)
        self._replier_warm_streak.pop(cleaned, None)
        self._anti_slop_radar.clear_session(cleaned)
        self._expr_exposure.clear_session(cleaned)
        for key in [k for k in self._delivered_expr_state if k[1] == cleaned]:
            self._delivered_expr_state.pop(key, None)
        for key in [k for k in self._channel_delivered_expr_ids if k[1] == cleaned]:
            self._channel_delivered_expr_ids.pop(key, None)
        for key in [k for k in self._delivered_plugin_catalog_ver if k[1] == cleaned]:
            self._delivered_plugin_catalog_ver.pop(key, None)
        for sp_map in self._delivered_session_prompts.values():
            sp_map.pop(cleaned, None)
        for handed in self._handed_off_sids.values():
            handed.discard(cleaned)
        for key in [k for k in self._delivered_profiles if k[2] == cleaned]:
            self._delivered_profiles.pop(key, None)
        for key in [k for k in self._pending_continuation_commits if cleaned in self._pending_continuation_commits[k].get("handoff_sids", set())]:
            self._pending_continuation_commits[key]["handoff_sids"].discard(cleaned)
        for key in [k for k in self._private_event_seqs if k[2] == cleaned]:
            self._private_event_seqs.pop(key, None)
        for key in [k for k in self._delivered_dialogue_db_ids if k[2] == cleaned]:
            self._delivered_dialogue_db_ids.pop(key, None)
        for key in [k for k in self._delivered_pre_inj_hashes if k[1] == cleaned]:
            self._delivered_pre_inj_hashes.pop(key, None)
        if self._memory is not None:
            self._memory.clear_delivered_profiles(cleaned)
        if self._learning is not None:
            self._learning.clear_delivered_jargons(cleaned)
        for key in [k for k in self._verified_nested_forwards if k[0] == cleaned]:
            self._verified_nested_forwards.pop(key, None)
        waiters = self._reply_waiters.pop(cleaned, [])
        for waiter in waiters:
            if not waiter.future.done():
                waiter.future.set_result({"_cleared": True, "session_id": cleaned})

    def anti_slop_status(self) -> Dict[str, Any]:
        return self._anti_slop_radar.snapshot_status(self._config_manager.config.post_process.anti_slop)

    def warmup_recent_sessions_sync(self, max_sessions: int = 12) -> int:
        anti_cfg = self._config_manager.config.post_process.anti_slop
        if not anti_cfg.enabled or not anti_cfg.radar_enabled:
            return 0
        with self._db.session(auto_commit=False) as session:
            sids = list(
                session.exec(
                    select(ChatSessionRecord.session_id)
                    .order_by(ChatSessionRecord.last_active_at.desc())  # type: ignore[union-attr]
                    .limit(max_sessions)
                ).all()
            )
        warmed = 0
        for sid in sids:
            if not sid or self._anti_slop_radar.is_warmed_up(sid):
                continue
            hist = self._load_radar_warmup_sync(sid, anti_cfg.window_turns)
            warmed += self._anti_slop_radar.warmup_from_history(sid, hist)
        return warmed

    def _load_radar_warmup_sync(
        self,
        session_id: str,
        max_turns: int,
        exclude_platform_ids: Optional[set[str]] = None,
    ) -> List[TurnObservation]:
        try:
            plat, chat_type, tid = parse_session_id(session_id)
        except ValueError:
            plat, chat_type, tid = "qq", "group", session_id
        is_group = chat_type == "group"
        fetch_limit = max(80, max_turns * 6)
        with self._db.session(auto_commit=False) as session:
            clear_id = self._latest_clear_marker_id_sync(session, session_id)
            stmt = select(MessageRecord).where(
                MessageRecord.session_id == session_id,
                MessageRecord.event_kind == "message",
                MessageRecord.is_notify == False,  # noqa: E712
                MessageRecord.is_command == False,  # noqa: E712
                MessageRecord.recalled == False,  # noqa: E712
            )
            if clear_id is not None:
                stmt = stmt.where(MessageRecord.id > clear_id)  # type: ignore[operator]
            stmt = stmt.order_by(MessageRecord.id.desc()).limit(fetch_limit)  # type: ignore[union-attr]
            rows = list(reversed(list(session.exec(stmt).all())))

        observations: List[TurnObservation] = []
        pending_user_evs: List[InboundEvent] = []
        bot_run: List[MessageRecord] = []
        excluded = exclude_platform_ids or set()

        def _flush_bot_run() -> None:
            nonlocal bot_run, pending_user_evs
            if not bot_run:
                return
            gate_cls, _reason = (
                classify_batch_gate(pending_user_evs[-8:], is_group=is_group)
                if pending_user_evs
                else ("UNKNOWN", "no_user")
            )
            last_rec = bot_run[-1]
            obs = analyze_outbound_bubbles(
                turn_key=f"hist:{last_rec.id or 0}",
                bubbles=[r.plain_text for r in bot_run],
                submitted_bubbles=len(bot_run),
                partial_sent=False,
                gate_class=gate_cls,
                timestamp=last_rec.timestamp,
            )
            if obs is not None:
                observations.append(obs)
            bot_run = []
            pending_user_evs = []

        for rec in rows:
            if rec.platform_msg_id and rec.platform_msg_id in excluded:
                continue
            if rec.is_self:
                if bot_run and (rec.timestamp - bot_run[-1].timestamp) > 25.0:
                    _flush_bot_run()
                bot_run.append(rec)
            else:
                if bot_run:
                    _flush_bot_run()
                files_list: List[InboundFile] = []
                if rec.media_json and '"file"' in rec.media_json:
                    files_list.append(InboundFile(index=0, file_id="hist_file", file_name="attachment"))
                pending_user_evs.append(
                    InboundEvent(
                        event_kind="message",
                        session_id=session_id,
                        platform=plat,
                        chat_type=chat_type,
                        target_id=tid,
                        display_name="",
                        account_id="",
                        platform_msg_id=rec.platform_msg_id,
                        sender_id=rec.sender_id,
                        sender_name=rec.sender_name,
                        sender_card=rec.sender_card,
                        is_self=False,
                        is_at_bot=rec.is_at_bot,
                        reply_to_msg_id=rec.reply_to_msg_id,
                        plain_text=rec.plain_text,
                        pure_text=rec.plain_text,
                        files=files_list,
                        timestamp=rec.timestamp,
                    )
                )
        if bot_run:
            _flush_bot_run()
        return observations[-max_turns:] if max_turns > 0 else observations

    async def _record_outbound_radar_turn(
        self,
        *,
        session_id: str,
        batch_id: str,
        turn_key: str,
        sent_messages: List[Dict[str, Any]],
        submitted_bubbles: int,
        session_events: Optional[List[InboundEvent]] = None,
    ) -> Dict[str, Any]:
        anti_cfg = self._config_manager.config.post_process.anti_slop
        if not sent_messages or not anti_cfg.enabled or not anti_cfg.radar_enabled:
            return {"recorded": False}
        if not self._anti_slop_radar.is_warmed_up(session_id):
            just_sent_ids = {str(m.get("message_id") or "") for m in sent_messages if m.get("message_id")}
            hist = await asyncio.to_thread(
                self._load_radar_warmup_sync,
                session_id,
                anti_cfg.window_turns,
                just_sent_ids,
            )
            self._anti_slop_radar.warmup_from_history(session_id, hist)
        gate_cls: GateClass = self._anti_slop_radar.lookup_batch_gate(session_id, batch_id)
        if gate_cls == "UNKNOWN" and session_events:
            try:
                _p, ct, _t = parse_session_id(session_id)
            except ValueError:
                ct = "group"
            gate_cls, _ = classify_batch_gate(session_events, is_group=(ct == "group"))
        partial = 0 < len(sent_messages) < submitted_bubbles
        obs = analyze_outbound_bubbles(
            turn_key=turn_key,
            bubbles=[str(m.get("text") or "") for m in sent_messages],
            submitted_bubbles=submitted_bubbles,
            partial_sent=partial,
            gate_class=gate_cls,
        )
        res = self._anti_slop_radar.record_outbound_turn(session_id, obs, anti_cfg)
        res["gate_class"] = gate_cls
        return res

    def register_pre_injection_hook(self, hook: PreInjectionHook, *, state_key: str = "") -> None:
        """Stateful hooks may opt into delta delivery and channel handoff."""
        if state_key:
            self._state_injections[state_key] = None
        if hook not in self._pre_injection_hooks:
            self._pre_injection_hooks.append(hook)

    def _all_dlp_secrets(self) -> List[str]:
        secrets = self._config_manager.collect_secrets() + self._config_manager.collect_provider_keys()
        if self._plugin_runtime is not None:
            secrets.extend(self._plugin_runtime.collect_plugin_secrets())
        return secrets

    def _enforce_outbound_dlp(self, *texts: str) -> None:
        secrets = self._all_dlp_secrets()
        for item in texts:
            if item:
                check_outbound_dlp(item, extra_secrets=secrets)

    def tool_definitions(self, grant: McpGrantRecord) -> List[types.Tool]:
        """Return MCP tool schemas scoped by grant permissions."""
        chat_options = {
            "continue_chat": {"type": "boolean", "description": "本次发送并结算后，自己还有话想聊才传 true。默认仅私聊，最多续三轮。"},
            "interest": {"type": "string", "maxLength": 100, "description": "仅私聊，自己还惦记的事。配 interest_id 更新，空串配 id 结束。"},
            "interest_id": {"type": "string", "description": "只在更新或结束已有 bot_interests 条目时填写。"},
        }
        tools: List[types.Tool] = [
            types.Tool(
                name="list_focus_chats",
                description="列出当前授权 Focus 会话组内的群聊/私聊名称、session_id、水位线和活跃状态。",
                inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
                annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
            ),
            types.Tool(
                name="wait_events",
                description=(
                    "阻塞等待当前 Focus 会话组的下一批聚合消息（默认 140 秒，上限 150 秒）。"
                    "空闲超时返回 status='idle'；有新事件返回 status='events'、batch_id 及可选图片内容。"
                    "支持传入 after_batch_id 先等待指定批次完成发送落库后再进入下一批监听。"
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "timeout_seconds": {
                            "type": "number",
                            "description": "等待超时秒数（默认 140，最大 150）。",
                        },
                        "known_prompt_version": {
                            "type": "string",
                            "description": "新窗口首次调用传空串 '' 以获取完整提示词与冷启动交接；后续传入服务端返回的 prompt_version 以省略重复 chat_prompt。",
                        },
                        "after_batch_id": {
                            "type": "string",
                            "description": "可选：先等待该 batch_id 完成 execute_reply/plan_reply 落库结算后再读取下一批消息。",
                        },
                        "after_batch_timeout_seconds": {
                            "type": "number",
                            "default": 90.0,
                            "description": "等待 after_batch_id 结算的最大秒数（默认 90，最大 140）。",
                        },
                        "session_id": {
                            "type": "string",
                            "description": "可选：对齐原版 MaiBot 单会话独立心流，仅监听指定 session_id 的新消息而不受其他群聊/私聊阻塞。",
                        },
                        "chat_type": {
                            "type": "string",
                            "enum": ["private", "group"],
                            "description": "可选：按会话场景类型过滤监听（'private' 或 'group'）。",
                        },
                        "compact_wait_result": {
                            "type": "boolean",
                            "default": False,
                            "description": "可选：单层常驻通道模式开启精简回包（省略冗余元数据并按配置提示后台积压）。",
                        },
                        "session_epoch": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "可选：常驻桥接通道的进程纪元号（进程轮换或重启后递增；同纪元内服务端仅下发增量对话与变更状态，新纪元自动重发完整冷启动基线）。",
                        },
                        "continue_batch_id": {
                            "type": "string",
                            "description": "可选：当上一次 wait_events 返回 continuation.has_more=true 时，传入原 batch_id 续读后续分页。",
                        },
                        "continue_offset": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "可选：配合 continue_batch_id 传入 continuation.next_offset 读取下一页。",
                        },
                    },
                    "additionalProperties": False,
                },
                annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
            ),
            types.Tool(
                name="plan_reply",
                description=(
                    "两阶段协议第一步：基于 batch_id 决策 reply / silence / wait。"
                    "当 action='reply' 时校验目标会话新鲜度并签发 plan_id、引用建议与表达风格；"
                    "当 action='silence' 或 'wait' 时提交水位线并原地阻塞等待下一批消息（单轮完成）。"
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "batch_id": {"type": "string", "description": "wait_events 或上轮 wait_result 返回的批次 ID。"},
                        "action": {
                            "type": "string",
                            "enum": ["reply", "silence", "wait"],
                            "default": "reply",
                            "description": "决策动作：reply（进入发送阶段）、silence（保持沉默并继续等）、wait（延迟后再等）。",
                        },
                        "session_id": {
                            "type": "string",
                            "description": "目标会话 ID（action='reply' 且批次含多个会话时必填）。",
                        },
                        "target_msg_id": {
                            "type": "string",
                            "description": "优先回复或引用的平台消息 ID（留空默认该会话本批最后一条非自身消息）。",
                        },
                        "intent": {"type": "string", "description": "简短的回复意图说明（仅用于记录与计划）。"},
                        "reply_style": {"type": "string", "description": "期望的回复语气（如 正常回复/调侃/认真解答）。"},
                        "reactions": {
                            "type": "array",
                            "description": "可选：顺带执行的 QQ 消息贴表情列表。",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "message_id": {"type": "string"},
                                    "emoji_id": {"type": "string"},
                                    "set": {"type": "boolean", "default": True},
                                },
                                "required": ["message_id", "emoji_id"],
                            },
                        },
                        "poke": {
                            "type": "object",
                            "description": "可选：顺带执行的戳一戳动作。",
                            "properties": {
                                "session_id": {"type": "string"},
                                "user_id": {"type": "string"},
                            },
                            "required": ["session_id", "user_id"],
                        },
                        "wait_seconds": {
                            "type": "number",
                            "description": "仅 action='wait' 时生效，推迟收批的秒数（最大 120）。",
                        },
                        "wait_timeout_seconds": {
                            "type": "number",
                            "description": "当 action='silence'|'wait' 时的总等待上限秒数（默认 140，最大 150）。",
                        },
                        "ignore_other_sessions": {
                            "type": "boolean",
                            "default": False,
                            "description": "多会话同批时，发送完当前目标会话后是否顺带将本批其余会话标记为已读。",
                        },
                        "image_captions": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                            "description": "可选：前台刚看过图片后顺手回传的 {sha256: '一句话客观描述'}，服务端异步入库不增加额外延迟。",
                        },
                        "wait_session_id": {
                            "type": "string",
                            "description": "可选：当 action='silence'|'wait' 继续原地等待时，仅监听指定 session_id。",
                        },
                        "wait_chat_type": {
                            "type": "string",
                            "enum": ["private", "group"],
                            "description": "可选：当 action='silence'|'wait' 继续原地等待时，仅监听指定 chat_type。",
                        },
                        "compact_wait_result": {
                            "type": "boolean",
                            "default": False,
                            "description": "可选：当 action='silence'|'wait' 继续原地等待时，返回精简 wait_result。",
                        },
                        "wait_after_action": {
                            "type": "boolean",
                            "default": True,
                            "description": "可选：当 action='silence'|'wait' 时是否在结算后原地阻塞等待下一批（默认 true；外部桥接器传 false 可结算后立即返回）。",
                        },
                    },
                    "required": ["batch_id"],
                    "additionalProperties": False,
                },
                annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
            ),
            types.Tool(
                name="get_recent_messages",
                description="读取指定会话的最近历史消息（支持向前翻页、按关键词和时间窗口筛选，默认过滤已撤回消息）。",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "目标会话 session_id。"},
                        "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 200},
                        "before_msg_id": {"type": "string", "description": "可选：仅返回该平台消息 ID 之前的记录。"},
                        "keyword": {"type": "string", "description": "可选：按子串关键词筛选历史文本消息。"},
                        "since_hours": {
                            "type": "number",
                            "minimum": 0.1,
                            "maximum": 720,
                            "description": "可选：仅返回最近 N 小时内的历史消息。",
                        },
                        "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID，用于严格限定跨会话隔离校验。"},
                    },
                    "required": ["session_id"],
                    "additionalProperties": False,
                },
                annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
            ),
            types.Tool(
                name="read_forward",
                description="按需展开 QQ 合并转发消息内容（带节点数与字符数硬上限）。",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "转发消息所属会话 session_id。"},
                        "forward_id": {"type": "string", "description": "事件中 forward_ids 给出的合并转发 ID。"},
                        "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 80},
                        "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID，用于严格限定跨会话隔离校验。"},
                    },
                    "required": ["session_id", "forward_id"],
                    "additionalProperties": False,
                },
                annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
            ),
        ]
        cfg = self._config_manager.config
        allow_group_reply_at = (
            cfg.reply_timing.enable_reply_at and (grant.allowed_chat_type or "").strip().lower() != "private"
        )
        if grant.allow_send:
            tools.insert(
                3,
                types.Tool(
                    name="send_and_wait",
                    description=(
                        "两阶段协议第二步：凭 plan_id 与 idempotency_key 提交正式回复。"
                        "服务端执行草稿护栏、颜文字保护、拆句与打字节奏发送（支持气泡间新消息中断），"
                        "并在同一调用内原地继续等待下一批消息。"
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "plan_id": {"type": "string", "description": "plan_reply(action='reply') 返回的 plan_id。"},
                            "idempotency_key": {"type": "string", "description": "幂等键，网络重试时复放结果绝不重复发送。"},
                            "text": {"type": "string", "description": "单段文本（服务端按配置自动拆句）；与 bubbles 二选一。"},
                            "bubbles": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "已手动分好气泡的文本列表；传入时跳过自动拆句但仍执行护栏校验。",
                            },
                            "quote": {
                                "type": "boolean",
                                "description": "是否引用目标消息（省略则采用 plan_reply 计算的 quote_guidance 推荐）。",
                            },
                            "mention_user_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "可选：首条气泡 @ 的 QQ 号列表。",
                            },
                            "wait_timeout_seconds": {
                                "type": "number",
                                "description": "本次调用总时间上限秒数（含发送与后续原地等待，默认 140，最大 150）。",
                            },
                            "known_prompt_version": {
                                "type": "string",
                                "description": "客户端已缓存的 prompt_version。",
                            },
                            "wait_session_id": {
                                "type": "string",
                                "description": "可选：发送后原地等待时仅监听指定 session_id。",
                            },
                            "wait_chat_type": {
                                "type": "string",
                                "enum": ["private", "group"],
                                "description": "可选：发送后原地等待时仅监听指定 chat_type。",
                            },
                            "compact_wait_result": {
                                "type": "boolean",
                                "default": False,
                                "description": "可选：返回精简 send_receipt 与 wait_result。",
                            },
                        },
                        "required": ["plan_id", "idempotency_key"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                ),
            )
            tools.insert(
                4,
                types.Tool(
                    name="execute_reply",
                    description=(
                        "一体化回复执行工具（支持单层通道直回与双层 Replier 模式）："
                        "凭 batch_id 一次调用完成新鲜度与连发防活锁校验、草稿护栏、拆句打字发送与表情包/附图配发；"
                        "单层模式设 wait_after_send=true 并指定 wait_session_id/wait_chat_type 原地等待同通道下一批消息。"
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            **chat_options,
                            "conversation_note": {
                                "type": "object",
                                "description": "私聊换窗交接。仅话题或约定变化时更新完整快照，传空对象清除。",
                                "properties": {
                                    key: {"type": "string", "maxLength": 80}
                                    for key in ("topic", "agreed", "pending")
                                },
                                "additionalProperties": False,
                            },
                            "a_reply_style": {
                                "type": "string",
                                "enum": ["简短表达", "正常回复", "长回复"],
                                "description": (
                                    "前置篇幅档位（按字母序排在 bubbles 之前，与 reply_style 等价，二者填其一即可）："
                                    "日常闲聊、接话、附和、随口吐槽默认用 '简短表达'；"
                                    "仅一句短话交代不清具体问题时用 '正常回复'；仅复杂解释/步骤/深入对比用 '长回复'。"
                                ),
                            },
                            **(
                                {
                                    "attach_at": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "default": [],
                                        "description": (
                                            "可选。随本次群聊回复 at 一个或多个目标消息的发送者，填写目标 msg_id（也兼容对方 QQ 号）。"
                                        ),
                                    }
                                }
                                if allow_group_reply_at
                                else {}
                            ),
                            "batch_id": {"type": "string", "description": "wait_events 或 updated_chat 返回的活跃 batch_id。"},
                            "session_id": {"type": "string", "description": "目标会话 ID（单会话批次可省略）。"},
                            "target_msg_id": {"type": "string", "description": "目标平台消息 ID（留空默认本批最后一条对方消息）。"},
                            "idempotency_key": {"type": "string", "description": "可选幂等键；省略时按批次与载荷自动派生。"},
                            "text": {"type": "string", "description": "自然口语回复文本（服务端自动过护栏与拆句）；纯发表情包时可省略。"},
                            "bubbles": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "可选：手动拆分好的气泡文本列表（与 text 二选一）。",
                            },
                            "emoji_query": {
                                "type": "string",
                                "description": "可选：要配发的表情包情绪关键词（兼容旧参数，等价于 emoji_emotion），服务端按原版双轴 Softmax 随机抽样。",
                            },
                            "emoji_emotion": {
                                "type": "string",
                                "description": "可选：表情包情绪词（支持单/多词，逗号、空格或斜杠分隔，如 '开心 可爱'；单填情绪轴同样正常满分匹配，库中无匹配时会自动跳过不乱发）。",
                            },
                            "emoji_content": {
                                "type": "string",
                                "description": "可选：表情包画面元素或动作描述（支持单/多词，逗号、空格或斜杠分隔，如 '二次元少女 比心'；与 emoji_emotion 可单独或组合使用）。",
                            },
                            "emoji_hash": {
                                "type": "string",
                                "description": "可选：直接指定已注册表情包的 emoji_hash（若已通过 search_emoji 选定目标图，推荐直接传 emoji_hash 一步发送，避免重复向量检索）。",
                            },
                            "context_emoji": {
                                "type": "object",
                                "description": "可选：直接借用当前聊天上下文某条消息中的表情包复读（对齐原版 attach_emoji {msg_id, index}）。",
                                "properties": {
                                    "msg_id": {"type": "string"},
                                    "index": {"type": "integer", "default": 0, "minimum": 0},
                                },
                                "required": ["msg_id"],
                            },
                            "attach_pics": {
                                "type": "array",
                                "description": "可选：附带转发聊天记录中的图片列表（对齐原版 attach_pic [{msg_id, index}]）。",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "msg_id": {"type": "string"},
                                        "index": {"type": "integer", "default": 0, "minimum": 0},
                                    },
                                    "required": ["msg_id"],
                                },
                            },
                            **{
                                key: definition
                                for _, spec in (self._plugin_runtime.reply_attachments().values() if self._plugin_runtime else ())
                                for key, definition in spec.schema.items()
                            },
                            "emoji_position": {
                                "type": "string",
                                "enum": ["parallel", "before", "after"],
                                "default": "parallel",
                                "description": "表情包与首条文字气泡的发送时序：parallel（并发齐发，默认）、before（先表情后字）、after（先字后表情）。",
                            },
                            "quote": {
                                "type": "boolean",
                                "description": (
                                    "可选：是否附带引用回复条。常规群聊/私聊请省略此参数，由服务端按 quote_guidance 与引用频率配置自动决定；"
                                    "仅在确需跨多条插话指定旧消息时显式传 true。"
                                ),
                            },
                            **(
                                {
                                    "mention_user_ids": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "description": "可选（与 attach_at 等价合并）：首条气泡开头 @ 的目标列表（支持目标 msg_id 或对方 QQ 号）。",
                                    }
                                }
                                if allow_group_reply_at
                                else {}
                            ),
                            "chat_anlyze": {
                                "type": "string",
                                "description": (
                                    "可选：用一段精炼的话描述当前对话局面与查到的关键事实（梳理上文核心逻辑与查证结论，"
                                    "不列编号提纲，不构想或指导如何回复）。"
                                ),
                            },
                            "reply_style": {
                                "type": "string",
                                "enum": ["简短表达", "正常回复", "长回复"],
                                "description": (
                                    "控制本次回复篇幅：对方发言偏短或日常闲聊/抛梗时用 '简短表达' 或 '正常回复'；"
                                    "仅当需要详细解释复杂问题或深入对比分析时用 '长回复'。"
                                ),
                            },
                            "reactions": {
                                "type": "array",
                                "description": "可选：顺带执行的 QQ 贴表情列表。",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "message_id": {"type": "string"},
                                        "emoji_id": {"type": "string"},
                                        "set": {"type": "boolean", "default": True},
                                    },
                                    "required": ["message_id", "emoji_id"],
                                },
                            },
                            "poke": {
                                "type": "object",
                                "description": "可选：顺带执行的戳一戳动作。",
                                "properties": {
                                    "session_id": {"type": "string"},
                                    "user_id": {"type": "string"},
                                },
                                "required": ["session_id", "user_id"],
                            },
                            "image_captions": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "可选：{'0': '一句话客观描述'}（按本批图片序号或 sha256）异步沉淀看图记忆。",
                            },
                            "ignore_other_sessions": {"type": "boolean", "default": False},
                            "max_consecutive_stale": {
                                "type": "integer",
                                "default": 0,
                                "minimum": 0,
                                "maximum": 5,
                                "description": (
                                    "同一会话收到普通新消息时允许打断作废的最大连续次数（默认 0 对齐原版 MaiBot："
                                    "新消息不作废已生成回复，直接发出并按距离自动补引用、下一拍紧接处理新消息）。"
                                ),
                            },
                            "wait_after_send": {
                                "type": "boolean",
                                "default": False,
                                "description": "发送完成后是否原地阻塞等待下一批消息（单层模式设为 true；双层 Replier 设为 false）。",
                            },
                            "wait_timeout_seconds": {"type": "number", "description": "wait_after_send=true 时的等待超时秒数。"},
                            "wait_session_id": {
                                "type": "string",
                                "description": "可选：wait_after_send=true 原地等待时仅监听指定 session_id，避免跨通道抢批。",
                            },
                            "wait_chat_type": {
                                "type": "string",
                                "enum": ["private", "group"],
                                "description": "可选：wait_after_send=true 原地等待时仅监听指定 chat_type（'private' 或 'group'）。",
                            },
                            "compact_wait_result": {
                                "type": "boolean",
                                "default": False,
                                "description": "可选：开启单层常驻精简回包模式（精简 send_receipt 与 wait_result，减少长会话历史累积）。",
                            },
                            "known_prompt_version": {
                                "type": "string",
                                "description": "传入已缓存的 prompt_version 以省略重复 chat_prompt（新窗口首次调用 wait_events 传空串 ''）。",
                            },
                            "wait_next_task_seconds": {
                                "type": "number",
                                "default": 0.0,
                                "description": (
                                    "双层架构零尾回合常驻参数：独立 Replier 发送完气泡并结算 batch_id 后，"
                                    "原地挂起等待同会话下一笔 Planner 派单的秒数（建议 250，上限 280；0 表示立即退出）。"
                                ),
                            },
                            "max_warm_streak": {
                                "type": "integer",
                                "default": 10,
                                "minimum": 1,
                                "maximum": 20,
                                "description": "连续热挂起处理回复的最大轮数上限，达到后自动返回 next_reply_task=null 以便轮换清空上下文。",
                            },
                        },
                        "required": ["batch_id"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                ),
            )
            tools.insert(
                5,
                types.Tool(
                    name="stage_batch_notes",
                    description=(
                        "双层架构轻量预登记工具：供 Planner 在派发 Replier 的同一轮并行调用，"
                        "直接按图片序号（如 '0'）异步沉淀图片记忆并预存本批 chat_anlyze / reply_style，"
                        "使 Replier 调用 execute_reply 时无需再重复回传长字段与 64 位哈希。"
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "batch_id": {"type": "string", "description": "当前批次 batch_id。"},
                            "session_id": {"type": "string", "description": "可选：目标会话 ID（单会话批次可省略）。"},
                            "target_msg_id": {
                                "type": "string",
                                "description": "可选：群聊明确要回复/引用的目标消息 msg_id（留空表示不针对单条消息引用）。",
                            },
                            "chat_anlyze": {"type": "string", "description": "可选：本批精炼情境摘要（预存供审计记录合并）。"},
                            "reply_style": {
                                "type": "string",
                                "enum": ["简短表达", "正常回复", "长回复"],
                                "description": "可选：本批篇幅档位。",
                            },
                            "image_captions": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "可选：{'0': '一句话客观画面描述'}（支持图片序号 '0'/'#0' 或 sha256）。",
                            },
                        },
                        "required": ["batch_id"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=False),
                ),
            )
            tools.insert(
                6,
                types.Tool(
                    name="dispatch_reply_task",
                    description=(
                        "对齐原版 MaiBot reply 工具的双层零拷贝派单接口：Planner 仅传入 batch_id、reply_style、chat_anlyze 及可选附件/表情意图，"
                        "服务端自动在内存拼装近期对话、新消息、表达方式候选与引用建议并毫秒级唤醒热挂起的 Replier（无需 Planner 复抄聊天记录）。"
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "batch_id": {"type": "string", "description": "当前批次 batch_id。"},
                            "session_id": {"type": "string", "description": "目标会话 ID（单会话批次可省略）。"},
                            "target_msg_id": {"type": "string", "description": "可选：要回复/引用的目标消息 msg_id。"},
                            "reply_style": {
                                "type": "string",
                                "enum": ["简短表达", "正常回复", "长回复"],
                                "default": "正常回复",
                                "description": "回复篇幅档位。",
                            },
                            "chat_anlyze": {
                                "type": "string",
                                "description": "简短客观梳理当前对话局面与查证到的关键事实（不复述原文、不写回复台词）。",
                            },
                            "emoji_emotion": {"type": "string", "description": "可选：建议配发表情包的情绪描述。"},
                            "emoji_content": {"type": "string", "description": "可选：建议配发表情包的画面描述。"},
                            "context_emoji": {
                                "type": "object",
                                "properties": {
                                    "msg_id": {"type": "string"},
                                    "index": {"type": "integer", "default": 0, "minimum": 0},
                                },
                                "required": ["msg_id"],
                            },
                            "attach_pics": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "msg_id": {"type": "string"},
                                        "index": {"type": "integer", "default": 0, "minimum": 0},
                                    },
                                    "required": ["msg_id"],
                                },
                            },
                            "mention_user_ids": {"type": "array", "items": {"type": "string"}},
                            "reactions": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "message_id": {"type": "string"},
                                        "emoji_id": {"type": "string"},
                                        "set": {"type": "boolean", "default": True},
                                    },
                                    "required": ["message_id", "emoji_id"],
                                },
                            },
                            "poke": {
                                "type": "object",
                                "properties": {
                                    "session_id": {"type": "string"},
                                    "user_id": {"type": "string"},
                                },
                                "required": ["session_id", "user_id"],
                            },
                            "image_captions": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                            },
                            "expect_warm": {
                                "type": "boolean",
                                "default": False,
                                "description": "若 Planner 依据 replier_warm_waiting=true 未发 send_message，设为 true；一旦热投递落空服务端将立即提醒补唤醒。",
                            },
                        },
                        "required": ["batch_id"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                ),
            )
            tools.insert(
                7,
                types.Tool(
                    name="wait_reply_task",
                    description="独立 Replier 接收指定 session_id 待处理回复任务的阻塞拉取接口（优先秒取已入队任务，否则阻塞等待）。",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "session_id": {"type": "string", "description": "当前 Replier 绑定的目标会话 session_id。"},
                            "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID（混合授权等待私聊回复任务时必填）。"},
                            "timeout_seconds": {"type": "number", "default": 120.0, "description": "最大阻塞等待秒数（上限 135）。"},
                        },
                        "required": ["session_id"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                ),
            )
        if self._memory is not None:
            tools.extend(
                [
                    types.Tool(
                        name="search_memory",
                        description=(
                            "在 A_Memorix 长期记忆库中按语义/关键词/时间/情节检索当前会话的历史记忆（按配置遵守跨会话召回开关）。"
                        ),
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "检索关键词或自然语言查询。"},
                                "session_id": {"type": "string", "description": "必填：限定检索所属会话 session_id。"},
                                "batch_id": {"type": "string", "description": "当前活跃批次 ID（混合授权访问私聊会话时必填）。"},
                                "mode": {
                                    "type": "string",
                                    "enum": ["search", "time", "hybrid", "episode", "aggregate"],
                                    "default": "search",
                                },
                                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
                                "person_id": {"type": "string", "description": "可选：按人物 ID 过滤（如 qq:12345）。"},
                                "time_start": {"type": "string", "description": "可选：起始时间（ISO 或时间戳）。"},
                                "time_end": {"type": "string", "description": "可选：结束时间（ISO 或时间戳）。"},
                            },
                            "required": ["query", "session_id"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                    types.Tool(
                        name="search_person_profile",
                        description="查询指定人物（QQ号、昵称、群名片或 person_id）在长期记忆中的人物画像与特征。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "person_query": {"type": "string", "description": "QQ号、昵称、群名片或 person_id。"},
                                "session_id": {"type": "string", "description": "可选：当前会话 session_id。"},
                            },
                            "required": ["person_query"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                    types.Tool(
                        name="search_image_memory",
                        description="检索当前会话的历史图片记忆（支持按画面文本描述检索，或凭图片 sha256 检索历史相似图）。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "画面内容或关键词描述。"},
                                "session_id": {"type": "string", "description": "必填：限定会话范围 session_id。"},
                                "batch_id": {"type": "string", "description": "当前活跃批次 ID（混合授权访问私聊会话时必填）。"},
                                "image_sha256": {"type": "string", "description": "可选：事件 image_refs 中返回的 64 位十六进制 sha256。"},
                                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 15},
                            },
                            "required": ["session_id"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                ]
            )
        if self._emoji is not None:
            tools.append(
                types.Tool(
                    name="search_emoji",
                    description="按情绪/画面双轴语义检索已注册表情包（对齐原版 MaiBot 双轴余弦 + Softmax 随机抽样），返回候选列表与抽中 selected_hash。",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "兼容参数：情绪描述（等价于 emotion）。"},
                            "emotion": {"type": "string", "description": "可选：情绪维度描述（如 吐槽/得意/委屈）。"},
                            "content": {"type": "string", "description": "可选：画面内容描述（如 猫/白发女孩/敲键盘）。"},
                            "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
                        },
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                )
            )
            if grant.allow_send:
                tools.append(
                    types.Tool(
                        name="send_emoji",
                        description="向指定会话发送表情包：支持直接传 emoji_hash、按 emotion/content 双轴随机抽样，或传 context_emoji {msg_id, index} 复读上下文表情。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "session_id": {"type": "string", "description": "目标会话 session_id。"},
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID（混合授权发送至私聊时必填）。"},
                                "emoji_hash": {"type": "string", "description": "可选：已注册表情包的 emoji_hash。"},
                                "emotion": {"type": "string", "description": "可选：按情绪维度双轴随机抽样发送。"},
                                "content": {"type": "string", "description": "可选：按画面内容维度双轴随机抽样发送。"},
                                "context_emoji": {
                                    "type": "object",
                                    "description": "可选：复读上下文某条消息中的表情包。",
                                    "properties": {
                                        "msg_id": {"type": "string"},
                                        "index": {"type": "integer", "default": 0, "minimum": 0},
                                    },
                                    "required": ["msg_id"],
                                },
                            },
                            "required": ["session_id"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                    )
                )
        if self._learning is not None and grant.allow_background_tasks:
            tools.extend(
                [
                    types.Tool(
                        name="claim_background_tasks",
                        description=(
                            "仅供独立后台学习 Worker 使用：批量领取待处理的聊天总结/表达黑话学习（chat_learn）、"
                            "离线补识图（image_caption）、偷图表情打标（emoji_tag）或文本学习候选抽取（text_learn）任务。"
                        ),
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 10},
                                "task_types": {
                                    "type": "array",
                                    "items": {
                                        "type": "string",
                                        "enum": ["chat_learn", "image_caption", "emoji_tag", "text_learn", "memory_extract"],
                                    },
                                },
                                "continue_task_id": {
                                    "type": "string",
                                    "description": "可选：当单条长任务返回 continuation.has_more=true 时，传入原 task_id 续读后续片段。",
                                },
                                "continue_lease_token": {
                                    "type": "string",
                                    "description": "可选：配合 continue_task_id 必填该任务的原 lease_token（防跨租约串线）。",
                                },
                                "continue_offset": {
                                    "type": "integer",
                                    "minimum": 0,
                                    "description": "可选：配合 continue_task_id 传入 continuation.next_offset 续读后续行。",
                                },
                            },
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=False),
                    ),
                    types.Tool(
                        name="submit_background_results",
                        description="仅供独立后台学习 Worker 使用：提交 claim_background_tasks 的处理结果（总结、人物事实、图片描述、表情标签、表达与黑话）。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "results": {
                                    "type": "array",
                                    "items": {"type": "object"},
                                    "description": "每项包含 task_id 及对应结果字段。",
                                }
                            },
                            "required": ["results"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=False),
                    ),
                ]
            )
        cfg = self._config_manager.config
        if self._chat_files is not None and cfg.files.enabled and grant.allow_files:
            tools.extend(
                [
                    types.Tool(
                        name="list_chat_files",
                        description="列出最近收发的 QQ 聊天文件附件元数据（包含 file_id、文件名、发送人、大小与是否已本地缓存）。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "session_id": {"type": "string", "description": "可选：按会话 session_id 过滤。"},
                                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID，用于严格限定跨会话隔离校验。"},
                            },
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                    types.Tool(
                        name="read_chat_file",
                        description="分页读取已缓存聊天附件的文本内容（默认每次最多 2600 字且自动按内联字节上限安全切分防落盘；若返回 has_more=true 请用 offset=next_offset 续读）。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "file_id": {"type": "string", "description": "list_chat_files 或事件 file_refs 中的 file_id。"},
                                "session_id": {
                                    "type": "string",
                                    "description": "可选：所属会话 session_id（传入时会校验与附件归属一致）。",
                                },
                                "offset": {
                                    "type": "integer",
                                    "default": 0,
                                    "minimum": 0,
                                    "description": "可选：起始字符偏移量（默认 0；续读时传上次返回的 next_offset）。",
                                },
                                "max_chars": {
                                    "type": "integer",
                                    "default": 2600,
                                    "minimum": 500,
                                    "maximum": 12000,
                                    "description": "可选：单次读取最大字符数（默认 2600，服务端同时按 JSON 字节上限安全裁剪防落盘）。",
                                },
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID，用于严格限定跨会话隔离校验。"},
                            },
                            "required": ["file_id"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                ]
            )
            if grant.allow_send and cfg.files.allow_outbound_send:
                tools.append(
                    types.Tool(
                        name="send_chat_file",
                        description="向指定 QQ 会话发送文本或 Base64 编码的文件附件。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "session_id": {"type": "string", "description": "目标会话 session_id。"},
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID（混合授权发送至私聊时必填）。"},
                                "file_name": {"type": "string", "description": "发送的文件名（含后缀，如 notes.md）。"},
                                "text_content": {"type": "string", "description": "纯文本文件内容（与 data_base64 二选一）。"},
                                "data_base64": {"type": "string", "description": "Base64 编码的二进制内容（与 text_content 二选一）。"},
                            },
                            "required": ["session_id", "file_name"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                    )
                )
        if self._grant_can_use_local_dirs(grant):
            assert self._local_dirs is not None
            tools.extend(
                [
                    types.Tool(
                        name="list_local_files",
                        description="列出本机已授权白名单目录根列表（不传 root_id/rel_path）或列出指定目录内的文件与子目录（仅限已授权私聊会话）。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "session_id": {"type": "string", "description": "当前私聊会话 session_id。"},
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID（混合授权私聊场景必填）。"},
                                "root_id": {"type": "string", "description": "可选：白名单目录 ID 或名称；留空且 rel_path 为空时返回所有已授权目录。"},
                                "rel_path": {"type": "string", "description": "可选：目录内相对路径（留空则列根目录）。"},
                                "limit": {
                                    "type": "integer",
                                    "default": 100,
                                    "minimum": 1,
                                    "maximum": 500,
                                    "description": "可选：最多返回条目数。",
                                },
                            },
                            "required": ["session_id"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                    types.Tool(
                        name="search_local_files",
                        description="在本机白名单目录内按文件名或相对路径关键词/通配符检索文件（仅限已授权私聊会话）。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "session_id": {"type": "string", "description": "当前私聊会话 session_id。"},
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID（混合授权私聊场景必填）。"},
                                "query": {"type": "string", "minLength": 1, "description": "文件名/路径子串或通配符（如 *.png、笔记）。"},
                                "root_id": {"type": "string", "description": "可选：限定在某个白名单目录 ID 或名称内搜索。"},
                                "rel_path": {"type": "string", "description": "可选：限定在某个子目录内搜索。"},
                                "max_results": {
                                    "type": "integer",
                                    "default": 50,
                                    "minimum": 1,
                                    "maximum": 200,
                                    "description": "可选：最多返回命中条目数。",
                                },
                            },
                            "required": ["session_id", "query"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                    types.Tool(
                        name="read_local_file",
                        description="分页读取本机白名单目录内的纯文本文件内容（自动按内联字节上限安全裁剪并过敏感凭据拦截）；若是图片/音频/PDF 则返回元数据与可供 read_file 查看的 read_file_path。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "session_id": {"type": "string", "description": "当前私聊会话 session_id。"},
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID（混合授权私聊场景必填）。"},
                                "path": {"type": "string", "minLength": 1, "description": "目标文件相对路径（搭配 root_id）或带目录别名前缀的路径。"},
                                "root_id": {"type": "string", "description": "可选：白名单目录 ID 或名称。"},
                                "offset": {
                                    "type": "integer",
                                    "default": 0,
                                    "minimum": 0,
                                    "description": "可选：起始字符偏移量（续读时传上次返回的 next_offset）。",
                                },
                                "max_chars": {
                                    "type": "integer",
                                    "default": 2600,
                                    "minimum": 200,
                                    "maximum": 12000,
                                    "description": "可选：单次读取最大字符数（默认 2600）。",
                                },
                            },
                            "required": ["session_id", "path"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                ]
            )
            if self._local_dirs.has_writable_dirs():
                tools.append(
                    types.Tool(
                        name="write_local_file",
                        description="向已显式开启可写权限的本机白名单目录写入文本文件（只读目录会被硬拒绝，仅限已授权私聊会话）。",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "session_id": {"type": "string", "description": "当前私聊会话 session_id。"},
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID（混合授权私聊场景必填）。"},
                                "path": {"type": "string", "minLength": 1, "description": "目标文件相对路径。"},
                                "content": {"type": "string", "description": "要写入的 UTF-8 文本内容。"},
                                "root_id": {"type": "string", "description": "可选：白名单目录 ID 或名称。"},
                                "mode": {
                                    "type": "string",
                                    "enum": ["overwrite", "append", "create_only"],
                                    "default": "overwrite",
                                    "description": "写入模式：overwrite（覆盖，默认）、append（追加）、create_only（仅新建不覆盖）。",
                                },
                                "create_dirs": {
                                    "type": "boolean",
                                    "default": False,
                                    "description": "父目录不存在时是否自动在白名单目录内创建。",
                                },
                            },
                            "required": ["session_id", "path", "content"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=False),
                    )
                )
        plugin_top_level_names: set[str] = set()
        grant_chat_scope = (grant.allowed_chat_type or "").strip().lower()
        if self._plugin_runtime is not None:
            for spec in self._plugin_runtime.list_top_level_tool_specs():
                top_name = spec.top_level_name.strip()
                if not top_name:
                    continue
                if (
                    grant_chat_scope in ("group", "private")
                    and spec.chat_scope in ("group", "private")
                    and spec.chat_scope != grant_chat_scope
                ):
                    continue
                plugin_top_level_names.add(top_name)
                tools.append(
                    types.Tool(
                        name=top_name,
                        description=spec.description or spec.brief_description,
                        inputSchema=spec.parameters_schema,
                        annotations=types.ToolAnnotations(
                            readOnlyHint=spec.read_only_hint,
                            openWorldHint=spec.open_world_hint,
                        ),
                    )
                )
        if self._voice_tts is not None and grant.allow_send and cfg.voice.tts.enabled:
            send_voice_props: Dict[str, Any] = {
                **chat_options,
                "session_id": {"type": "string", "description": "目标会话 session_id。"},
                "batch_id": {
                    "type": "string",
                    "description": "当前活跃批次 ID（混合授权发私聊时必填；传入且 settle_batch=true 时发送成功后自动结算该批次）。",
                },
                "text": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 500,
                    "description": "要说出的纯口语台词（默认中文，指定 lang='ja' 时写日语台词；不要带括号旁白、表情符号或英文标签）；一段话里情绪明显变化时拆成同一 batch_id 多次调用。",
                },
                "lang": {
                    "type": "string",
                    "enum": list(TTS_TEXT_LANGS),
                    "description": "可选：显式指定台词语种（zh/ja/en）；说日语时建议显式传 ja，防止纯汉字短句被误判成中文。",
                },
                "subtitle_text": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "可选：语音发送成功后立即由服务端自动补发的纯中文台词气泡（非中文语音如日语配音时填写，确保先发语音再补中文）。",
                },
                "tone": {
                    "type": "string",
                    "enum": list(TTS_TONES),
                    "description": "本句台词的说话动作（不是人设形容词）；没有明显情绪动作时才用 plain。",
                },
                "intensity": {
                    "type": "string",
                    "enum": list(TTS_INTENSITIES),
                    "description": "可选：本句情绪力度（默认 normal）。",
                },
                "scene": {
                    "type": "string",
                    "enum": list(TTS_SCENES),
                    "description": "可选：声学氛围（daily 日常 / bedtime 睡前 / intimate 亲密），仅在氛围切换时填写，后续自动沿用。",
                },
                "heat": {
                    "type": "string",
                    "enum": list(TTS_HEATS),
                    "description": "可选：亲密呼吸梯度（L0 零喘→L4 急喘），仅在私聊 intimate 氛围内随互动逐级升降有效。",
                },
                "settle_batch": {
                    "type": "boolean",
                    "default": True,
                    "description": "默认 true：发送成功后自动结算当前 batch_id，无需再调 execute_reply/plan_reply；若后面还需补发语音或文字请传 false。",
                },
                "clips": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 6,
                    "description": (
                        "可选：一次批量提交多条连续语音（如跨情绪转折或连发 2~6 句，与顶层 text+tone 二选一）。"
                        "首条立即合成发送并结算，其余由服务端后台按播放节奏顺序合成发送，若期间用户发来新消息自动中止并回报未发条数。"
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string", "minLength": 1, "maxLength": 500},
                            "tone": {"type": "string", "enum": list(TTS_TONES)},
                            "intensity": {"type": "string", "enum": list(TTS_INTENSITIES)},
                            "scene": {"type": "string", "enum": list(TTS_SCENES)},
                            "heat": {"type": "string", "enum": list(TTS_HEATS)},
                            "lang": {"type": "string", "enum": list(TTS_TEXT_LANGS)},
                            "subtitle_text": {"type": "string", "maxLength": 500},
                        },
                        "required": ["text", "tone"],
                        "additionalProperties": False,
                    },
                },
            }
            if cfg.voice.tts.allow_agent_voice_switch:
                send_voice_props["voice"] = {
                    "type": "string",
                    "maxLength": 128,
                    "description": "可选：临时指定本次使用的本地 GPT-SoVITS 音色 ID（留空使用默认音色）。",
                }
                send_voice_props["model"] = {
                    "type": "string",
                    "maxLength": 80,
                    "description": "可选：临时指定推理档位（gpt-sovits-local 标准质量 / gpt-sovits-fast 16 步提速）。",
                }
            tools.append(
                types.Tool(
                    name="send_voice",
                    description=(
                        "将简短口语台词通过本地 GPT-SoVITS 合成为 QQ 语音消息并发送到指定会话（支持单条 text+tone，或一次传入 clips 批量连发 2~6 条跨情绪语音）。"
                        "发送成功后返回 audio_path 与当前生效 scene；默认 settle_batch=true 一步结算当前 batch_id，若后面还需补发文字请传 false。"
                        "若被冷却、额度或权限拦截，请改用 execute_reply 发普通文字。"
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": send_voice_props,
                        "required": ["session_id"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                )
            )
        if self._schedule is not None and cfg.modules.schedule_enabled:
            tools.append(
                types.Tool(
                    name="schedule",
                    description=(
                        "为当前真实聊天创建、查询、修改、取消或完成持久化单次日程，到期自动唤醒当前会话提醒。"
                        "新增必须填写 text 和未来时间（delay_seconds 或 ISO 8601 due_at 二选一）。"
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": ["add", "list", "update", "cancel", "complete"]},
                            "session_id": {"type": "string", "description": "目标聊天 session_id。"},
                            "batch_id": {"type": "string", "description": "当前活跃批次 ID（混合授权操作私聊日程时必填）。"},
                            "text": {"type": "string", "minLength": 1, "maxLength": 200, "description": "到期要执行的任务内容。"},
                            "delay_seconds": {"type": "number", "exclusiveMinimum": 0, "description": "从现在起多少秒后唤醒。"},
                            "due_at": {"type": "string", "description": "未来 ISO 8601 时间（如 2026-11-24T09:00:00+08:00）。"},
                            "todo_id": {"type": "string", "minLength": 1, "description": "查询返回的真实日程 todo_id。"},
                            "include_completed": {"type": "boolean", "default": False},
                            "requester_msg_id": {
                                "type": "string",
                                "description": "可选：触发此日程的用户消息 msg_id，用于精准记录发起人并在群聊到期时自动 @ 发起人。",
                            },
                            "creator_user_id": {
                                "type": "string",
                                "description": "可选：显式指定日程发起人用户 ID（省略时自动从当前批次或最近消息解析）。",
                            },
                            "creator_name": {
                                "type": "string",
                                "description": "可选：日程发起人昵称。",
                            },
                        },
                        "required": ["action", "session_id"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=False),
                )
            )
        if self._plugin_runtime is not None:
            tools.extend(
                [
                    types.Tool(
                        name="describe_plugin_tool",
                        description=(
                            "查询当前已启用并授权给本会话的插件工具目录或指定工具的完整参数 Schema（只读，无副作用）。"
                            "省略 tool_id 返回可用插件工具短目录；传入 tool_id 返回完整 JSON Schema。"
                        ),
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "tool_id": {"type": "string", "description": "可选：插件工具 ID；留空列出全部可用工具。"},
                                "session_id": {"type": "string", "description": "可选：限定按目标会话权限过滤。"},
                                "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID。"},
                            },
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
                    ),
                    types.Tool(
                        name="call_plugin_tool",
                        description=(
                            "调用已启用插件注册的动态工具（若上下文或指令已提供 tool_id 与参数结构可直接调用；仅对未知插件工具再查 describe_plugin_tool）。"
                            "宿主负责权限、私聊跨会话隔离、/clear 竞态与参数 Schema 严格校验。"
                        ),
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "tool_id": {"type": "string", "description": "必填：插件工具 ID。"},
                                "arguments": {"type": "object", "description": "传给该插件工具的 JSON 参数对象。"},
                                "session_id": {"type": "string", "description": "可选：目标 QQ 会话 session_id（涉及发图/发消息的工具必填）。"},
                                "batch_id": {"type": "string", "description": "可选：当前活跃未结算批次 ID（私聊操作时必填）。"},
                                "schema_version": {"type": "string", "description": "可选：预期的插件目录版本号。"},
                            },
                            "required": ["tool_id"],
                            "additionalProperties": False,
                        },
                        annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                    ),
                ]
            )
        if grant.allow_send and cfg.modules.recall_message_enabled:
            tools.append(
                types.Tool(
                    name="recall_message",
                    description="撤回一条机器人自己刚发送的 QQ 消息（禁止撤回其他用户的消息）。",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "msg_id": {"type": "string", "description": "要撤回的平台消息 ID。"},
                            "session_id": {"type": "string", "description": "可选：所属会话 session_id。"},
                            "batch_id": {"type": "string", "description": "可选：当前活跃批次 ID（混合授权撤回私聊消息时必填）。"},
                        },
                        "required": ["msg_id"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                )
            )
        return tools

    async def cancel_bridge_turn(self, session_id: str, batch_id: str) -> bool:
        """Fence one worker batch, never an entire grant or a newer inbound message."""
        sid, bid = session_id.strip(), batch_id.strip()
        if not sid or not bid:
            return False
        for runtime in self._focus_manager.list_runtimes():
            batch = runtime.get_batch(bid)
            if batch is None:
                continue
            # Embedded bridge workers obtain one session per wait. Never settle
            # a multi-session batch originating from an unrelated MCP client.
            if set(batch.session_watermarks) != {sid} or runtime.clear_epoch(sid) != batch.session_clear_epochs.get(sid, 0):
                return False
            batch.control.cancel()
            batch.interrupted = True
            self._delivery_pacer.interrupt_batch(sid, bid)
            self._wait_delivery.invalidate_batch(bid)
            pending = self._pending_reply_tasks.get(sid)
            if pending:
                pending[:] = [entry for entry in pending if entry[1].get("batch_id") != bid]
            if not batch.settled:
                await runtime.acknowledge_sessions({sid: batch.session_watermarks[sid]})
                runtime.mark_batch_settled(bid)
            await asyncio.to_thread(self._close_ready_plans, sid, bid)
            return True
        return False

    def _close_ready_plans(self, session_id: str, batch_id: str) -> None:
        with self._db.session() as session:
            for plan in session.exec(select(McpPlanRecord).where(
                McpPlanRecord.batch_id == batch_id,
                McpPlanRecord.target_session_id == session_id,
                McpPlanRecord.status == "READY",
            )).all():
                plan.status = "CANCELLED"
                session.add(plan)

    async def call_tool(
        self,
        *,
        grant: McpGrantRecord,
        name: str,
        arguments: Dict[str, Any],
        cancel_event: asyncio.Event,
    ) -> List[types.TextContent | types.ImageContent]:
        if cancel_event.is_set():
            return self._json_result({"ok": False, "cancelled": True, "error": "请求已取消或授权已撤销。"})
        args = arguments if isinstance(arguments, dict) else {}
        runtime = self._focus_manager.get_runtime(grant.focus_group_id)
        if runtime is None:
            return self._json_result(
                {"ok": False, "error": f"授权绑定的 Focus 会话组 {grant.focus_group_id!r} 不存在，请检查配置。"}
            )

        sid = str(args.get("session_id") or "").strip()
        bid = str(args.get("batch_id") or "").strip()
        if name == "send_and_wait" and (plan_id := str(args.get("plan_id") or "").strip()):
            plan = await asyncio.to_thread(self._get_plan_sync, plan_id)
            if plan and plan.grant_id == grant.grant_id and plan.focus_group_id == runtime.group_id:
                sid, bid = plan.target_session_id, plan.batch_id
        batch = runtime.get_batch(bid) if bid else None
        if not bid and (sid or name in ("search_emoji", "describe_plugin_tool")) and name not in (
            "wait_events", "wait_reply_task", "list_focus_chats", "clear_context"
        ):
            batch = runtime.current_batch_for(grant.grant_id, sid)
        if batch is None or (sid and sid not in batch.session_watermarks):
            return await self._dispatch_tool(grant, runtime, name, args, cancel_event)
        if not sid and len(batch.session_watermarks) == 1:
            sid = next(iter(batch.session_watermarks))
        control = batch.control
        cancelled = {"ok": False, "cancelled": True, "error": "本轮已取消，不要重新发送。"}
        if control.stop.is_set() or cancel_event.is_set():
            return self._build_content_list(cancelled, [])
        token = delivery_stop.set(control.stop)
        control.requests.add(cancel_event)
        try:
            count = control.read_counter(grant.grant_id, sid, name, args)
            if count is None or batch.settled:
                result = await self._dispatch_tool(grant, runtime, name, args, cancel_event)
                if name == "plan_reply" and control.stop.is_set():
                    await asyncio.to_thread(self._close_ready_plans, sid, batch.batch_id)
                    return self._build_content_list(cancelled, [])
                if name in ("save_memory", "write_local_file") and result and read_succeeded(result[0]):
                    control.reads.clear()
                return result
            async with count.lock:
                if cancel_event.is_set() or control.stop.is_set():
                    return self._build_content_list(cancelled, [])
                if count.successes >= 2:
                    return self._build_content_list({
                        "ok": False, "reuse_previous": True,
                        "hint": "本轮同参数已查询两次，请复用已有结果或调整查询。",
                    }, [])
                result = await self._dispatch_tool(grant, runtime, name, args, cancel_event)
                if not cancel_event.is_set() and result and read_succeeded(result[0]):
                    count.successes += 1
                return result
        finally:
            control.requests.discard(cancel_event)
            delivery_stop.reset(token)

    async def _dispatch_tool(
        self, grant: McpGrantRecord, runtime: FocusGroupRuntime, name: str,
        args: Dict[str, Any], cancel_event: asyncio.Event,
    ) -> List[types.TextContent | types.ImageContent]:
        if name == "list_focus_chats":
            return await self._handle_list_focus_chats(grant, runtime)
        if name == "wait_events":
            return await self._handle_wait_events(grant, runtime, args, cancel_event)
        if name == "plan_reply":
            return await self._handle_plan_reply(grant, runtime, args, cancel_event)
        if name == "send_and_wait":
            return await self._handle_send_and_wait(grant, runtime, args, cancel_event)
        if name == "execute_reply":
            return await self._handle_execute_reply(grant, runtime, args, cancel_event)
        if name == "stage_batch_notes":
            return await self._handle_stage_batch_notes(grant, runtime, args)
        if name == "dispatch_reply_task":
            return await self._handle_dispatch_reply_task(grant, runtime, args)
        if name == "wait_reply_task":
            return await self._handle_wait_reply_task(grant, runtime, args, cancel_event)
        if name == "get_recent_messages":
            return await self._handle_get_recent_messages(grant, runtime, args)
        if name == "read_forward":
            return await self._handle_read_forward(grant, runtime, args)
        if name == "search_memory":
            return await self._handle_search_memory(grant, runtime, args)
        if name == "search_person_profile":
            return await self._handle_search_person_profile(grant, runtime, args)
        if name == "search_image_memory":
            return await self._handle_search_image_memory(grant, runtime, args)
        if name == "save_memory":
            return await self._handle_save_memory(runtime, args)
        if name == "search_emoji":
            return await self._handle_search_emoji(args)
        if name == "send_emoji":
            return await self._handle_send_emoji(grant, runtime, args)
        if name == "send_voice":
            return await self._handle_send_voice(grant, runtime, args, cancel_event=cancel_event)
        if name == "claim_background_tasks":
            return await self._handle_claim_background_tasks(grant, runtime, args)
        if name == "submit_background_results":
            return await self._handle_submit_background_results(grant, runtime, args)
        if name == "list_chat_files":
            return await self._handle_list_chat_files(grant, runtime, args)
        if name == "read_chat_file":
            return await self._handle_read_chat_file(grant, runtime, args)
        if name == "send_chat_file":
            return await self._handle_send_chat_file(grant, runtime, args)
        if name == "list_local_files":
            return await self._handle_list_local_files(grant, runtime, args)
        if name == "search_local_files":
            return await self._handle_search_local_files(grant, runtime, args)
        if name == "read_local_file":
            return await self._handle_read_local_file(grant, runtime, args)
        if name == "write_local_file":
            return await self._handle_write_local_file(grant, runtime, args)
        if self._plugin_runtime is not None and self._plugin_runtime.has_top_level_tool(name):
            return await self._handle_top_level_plugin_tool(grant, runtime, name, args, cancel_event=cancel_event)
        if name == "schedule":
            return await self._handle_schedule(grant, runtime, args)
        if name == "describe_plugin_tool":
            return await self._handle_describe_plugin_tool(grant, runtime, args)
        if name == "call_plugin_tool":
            return await self._handle_call_plugin_tool(grant, runtime, args, cancel_event=cancel_event)
        if name == "recall_message":
            return await self._handle_recall_message(grant, runtime, args)
        if name == "clear_context":
            return await self._handle_clear_context(runtime, args)
        return self._json_result({"ok": False, "error": f"未知工具: {name}"})

    async def _handle_list_focus_chats(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
    ) -> List[types.TextContent | types.ImageContent]:
        db_sessions = await asyncio.to_thread(self._focus_manager.list_sessions_for_group_sync, runtime.group_id)
        snap = runtime.snapshot()
        live_map = {item["session_id"]: item for item in snap["sessions"]}
        merged: List[Dict[str, Any]] = []
        seen = set()
        for item in db_sessions:
            sid = item["session_id"]
            if not self._session_allowed_for_grant(grant, runtime, sid):
                continue
            seen.add(sid)
            live = live_map.get(sid, {})
            merged.append(
                {
                    "session_id": sid,
                    "display_name": item["display_name"],
                    "chat_type": item["chat_type"],
                    "target_id": item["target_id"],
                    "last_active_at": item["last_active_at"],
                    "latest_seq": live.get("latest_seq", 0),
                    "considered_seq": live.get("considered_seq", 0),
                    "pending_count": live.get("pending_count", 0),
                }
            )
        for sid, live in live_map.items():
            if sid not in seen and self._session_allowed_for_grant(grant, runtime, sid):
                merged.append(live)

        return self._json_result(
            {
                "ok": True,
                "group_id": runtime.group_id,
                "group_name": runtime.config.name,
                "paused": runtime.paused,
                "prompt_version": self._config_manager.config.prompt_version(),
                "sessions": merged,
            }
        )

    def _resolve_wait_scope(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        scope_sid: str,
        scope_type: str,
    ) -> Tuple[str, str, Optional[str]]:
        if scope_type and scope_type not in ("private", "group"):
            return scope_sid, scope_type, f"无效的 chat_type: {scope_type!r}，仅支持 private/group。"
        grant_ct = (grant.allowed_chat_type or "").strip().lower()
        allowed_sids = parse_grant_allowed_sids(grant)
        if not scope_sid:
            if len(allowed_sids) == 1:
                scope_sid = next(iter(allowed_sids))
            elif len(allowed_sids) > 1:
                return scope_sid, scope_type, "当前授权绑定了多个指定会话，请显式指定 session_id。"
        if scope_sid:
            if not self._session_allowed_for_grant(grant, runtime, scope_sid):
                return scope_sid, scope_type, f"会话 {scope_sid!r} 不在当前授权或 Focus 会话组允许范围内。"
            try:
                _, sid_ct, _ = parse_session_id(scope_sid)
            except ValueError:
                return scope_sid, scope_type, f"无效的会话 ID: {scope_sid!r}"
            if scope_type and sid_ct != scope_type:
                return scope_sid, scope_type, f"会话 {scope_sid!r} 类型与请求的 chat_type={scope_type!r} 不一致。"
        focus_ct = infer_focus_group_chat_type(runtime)
        if focus_ct in ("group", "private"):
            if scope_type and scope_type != focus_ct:
                return scope_sid, scope_type, f"当前 Focus 会话组仅允许监听 {focus_ct!r} 类型会话。"
            if not scope_sid and not scope_type:
                scope_type = focus_ct
        if grant_ct in ("group", "private"):
            if scope_type and scope_type != grant_ct:
                return scope_sid, scope_type, f"当前授权仅允许监听 {grant_ct!r} 类型会话。"
            if not scope_sid:
                scope_type = grant_ct
        return scope_sid, scope_type, None

    @staticmethod
    def _compact_send_receipt(receipt: Dict[str, Any]) -> Dict[str, Any]:
        return compact_send_receipt(receipt)

    async def _handle_wait_events(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        cancel_event: asyncio.Event,
    ) -> List[types.TextContent | types.ImageContent]:
        continue_batch_id = str(args.get("continue_batch_id") or "").strip()
        if continue_batch_id:
            page, cont_err = self._wait_delivery.get_continuation_page(
                grant_id=grant.grant_id,
                cont_id=continue_batch_id,
                offset=int(args.get("continue_offset") or 0),
                runtime=runtime,
                is_session_allowed=lambda sid: self._session_allowed_for_grant(grant, runtime, sid),
                grant_chat_type=grant.allowed_chat_type,
                focus_chat_type=infer_focus_group_chat_type(runtime),
            )
            if cont_err is not None or page is None:
                return self._json_result(
                    {"ok": False, "error_type": "continuation_invalid", "error": cont_err or "续读分页无效。"}
                )
            cont_key = (grant.grant_id, continue_batch_id)
            pending_cont = self._pending_continuation_commits.get(cont_key)
            if pending_cont is not None:
                rem_profiles, rem_handoffs = self._commit_delivered_profiles_and_handoffs(
                    page,
                    grant_id=grant.grant_id,
                    scope_key=pending_cont["scope_key"],
                    pending_profiles=pending_cont["pending_profiles"],
                    handoff_sids=pending_cont["handoff_sids"],
                )
                has_more = bool((page.get("continuation") or {}).get("has_more"))
                if has_more and (rem_profiles or rem_handoffs):
                    pending_cont["pending_profiles"] = rem_profiles
                    pending_cont["handoff_sids"] = rem_handoffs
                else:
                    self._pending_continuation_commits.pop(cont_key, None)
            return self._json_result(page)
        timeout = self._clamp_timeout(args.get("timeout_seconds"))
        known_ver = str(args.get("known_prompt_version") or "").strip()
        scope_sid = str(args.get("session_id") or "").strip()
        scope_type = str(args.get("chat_type") or "").strip().lower()
        compact_wait = bool(args.get("compact_wait_result", False))
        try:
            session_epoch = max(0, int(args.get("session_epoch") or 0))
        except (TypeError, ValueError):
            session_epoch = 0
        scope_sid, scope_type, scope_err = self._resolve_wait_scope(grant, runtime, scope_sid, scope_type)
        if scope_err:
            return self._json_result({"ok": False, "error": scope_err})
        deadline = time.monotonic() + timeout
        after_batch_id = str(args.get("after_batch_id") or "").strip()
        if after_batch_id:
            wake_notice = self._cold_wake_notices.pop((grant.grant_id, after_batch_id), None)
            if wake_notice is not None:
                return self._json_result(wake_notice)
            raw_after_timeout = args.get("after_batch_timeout_seconds")
            try:
                after_timeout = max(1.0, min(float(90.0 if raw_after_timeout is None else raw_after_timeout), 140.0))
            except (TypeError, ValueError):
                after_timeout = 90.0
            await runtime.wait_for_batch_settled(
                after_batch_id,
                timeout=min(after_timeout, max(1.0, deadline - time.monotonic())),
                cancel_event=cancel_event,
            )
            wake_notice = self._cold_wake_notices.pop((grant.grant_id, after_batch_id), None)
            if wake_notice is not None:
                return self._json_result(wake_notice)
        batch = await runtime.wait_for_batch(
            grant_id=grant.grant_id,
            deadline_monotonic=deadline,
            cancel_event=cancel_event,
            session_id=scope_sid,
            chat_type=scope_type,
            session_epoch=session_epoch,
        )
        if batch is not None and batch.continue_depth:
            # Reuse the worker's hot context. No fake user message, history replay,
            # plugin wakeup or second memory extraction.
            kind = parse_session_id(scope_sid)[1]
            entry: Dict[str, Any] = {
                "session_id": scope_sid, "chat_type": kind,
                "display_name": batch.session_names[scope_sid], "events": [],
            }
            if kind == "private" and batch.new_interest:
                entry["bot_interests"] = [batch.new_interest]
                batch.new_interest = None
            logger.info("自主续聊 (session=%s, batch=%s, depth=%d)", scope_sid, batch.batch_id, batch.continue_depth)
            return self._build_content_list({
                "status": "events", "batch_id": batch.batch_id, "sessions": [entry],
                "continue_chat": {"depth": batch.continue_depth, "remaining": MAX_CHAT_CONTINUES - batch.continue_depth},
            }, [])
        payload, image_contents = await self._render_wait_outcome(
            grant=grant,
            runtime=runtime,
            batch=batch,
            known_prompt_version=known_ver,
            compact=compact_wait,
            scope_sid=scope_sid,
            scope_type=scope_type,
            session_epoch=session_epoch,
        )
        return self._build_content_list(payload, image_contents)

    async def _handle_plan_reply(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        cancel_event: asyncio.Event,
    ) -> List[types.TextContent | types.ImageContent]:
        wait_timeout = self._clamp_timeout(args.get("wait_timeout_seconds"))
        deadline = time.monotonic() + wait_timeout
        batch_id = str(args.get("batch_id") or "").strip()
        action = str(args.get("action") or "reply").strip().lower()
        if action not in ("reply", "silence", "wait"):
            return self._json_result({"ok": False, "error": f"无效的 action: {action!r}，仅支持 reply/silence/wait"})

        batch = runtime.get_batch(batch_id)
        if batch is None:
            if runtime.is_batch_cleared(batch_id):
                return self._json_result(
                    {
                        "ok": False,
                        "clear_context_triggered": True,
                        "rotate_context": True,
                        "error": "目标会话刚刚执行了 /clear 清理上下文，当前批次已作废。",
                    }
                )
            return self._json_result(
                {"ok": False, "error": "batch_id 无效或已过期，请重新调用 wait_events 获取最新消息。"}
            )
        if runtime.is_batch_settled(batch_id):
            return self._json_result(
                {
                    "ok": False,
                    "already_settled": True,
                    "error": f"batch_id={batch_id!r} 已结算，请勿重复操作。",
                }
            )

        if action in ("silence", "wait"):
            for sid in batch.session_watermarks:
                if not self._session_allowed_for_grant(grant, runtime, sid):
                    return self._json_result({"ok": False, "error": f"会话 {sid!r} 不在当前授权允许范围内。"})
                if batch.session_clear_epochs.get(sid, 0) != runtime.clear_epoch(sid):
                    return self._json_result(
                        {
                            "ok": False,
                            "clear_context_triggered": True,
                            "rotate_context": True,
                            "error": "目标会话刚刚执行了 /clear 清理上下文，当前批次已作废。",
                        }
                    )
            wait_scope_sid = str(args.get("wait_session_id") or "").strip()
            wait_scope_type = str(args.get("wait_chat_type") or "").strip().lower()
            compact_wait = bool(args.get("compact_wait_result", False))
            wait_after_action = bool(args.get("wait_after_action", True))
            if wait_after_action:
                wait_scope_sid, wait_scope_type, scope_err = self._resolve_wait_scope(
                    grant, runtime, wait_scope_sid, wait_scope_type
                )
                if scope_err:
                    return self._json_result({"ok": False, "error": scope_err})
            side_effects = await self._execute_side_effects(grant, runtime, args, batch=batch)
            queued_caps = self._queue_batch_image_captions(
                grant=grant,
                runtime=runtime,
                batch=batch,
                raw_captions=args.get("image_captions"),
            )
            if queued_caps > 0:
                side_effects["image_captions_queued"] = queued_caps
            await runtime.acknowledge_sessions(batch.session_watermarks)
            runtime.mark_batch_settled(batch_id)
            self._wait_delivery.invalidate_batch(batch_id)
            for sid, seq in batch.session_watermarks.items():
                if not runtime.is_session_stale(sid, seq):
                    runtime.reset_stale_count(sid)
            if action == "wait":
                wait_seconds = min(max(0.0, float(args.get("wait_seconds") or 0.0)), 120.0)
                if wait_seconds > 0:
                    for sid in batch.session_watermarks:
                        runtime.set_session_wait(sid, wait_seconds)
            elif not batch.continue_depth:
                backoff_sec = 0.0
                for sid in batch.session_watermarks:
                    backoff_sec = max(backoff_sec, runtime.record_session_silence(sid))
                if backoff_sec > 0:
                    side_effects["no_action_backoff_seconds"] = round(backoff_sec, 2)
            await asyncio.to_thread(
                self._insert_plan_sync,
                McpPlanRecord(
                    plan_id=f"pln_{uuid4().hex[:12]}",
                    grant_id=grant.grant_id,
                    focus_group_id=runtime.group_id,
                    batch_id=batch_id,
                    action=action,
                    intent=str(args.get("intent") or ""),
                    status="COMPLETED",
                    payload_json=json.dumps({"side_effects": side_effects}, ensure_ascii=False),
                    created_at=time.time(),
                    expires_at=time.time(),
                ),
            )
            intent_str = str(args.get("intent") or "").strip()
            for sid in batch.session_watermarks:
                await self._record_trace(
                    session_id=sid,
                    display_name=batch.session_names.get(sid, sid),
                    stage="plan_reply",
                    action=action,
                    summary=f"{'暂缓等待' if action == 'wait' else '选择沉默'}: {intent_str[:140] or '无附加说明'}",
                    detail={
                        "intent": intent_str,
                        "wait_seconds": args.get("wait_seconds"),
                        "side_effects": side_effects,
                    },
                    batch_id=batch_id,
                    grant_id=grant.grant_id,
                )
            if not wait_after_action:
                out_nonblock: Dict[str, Any] = {
                    "ok": True,
                    "action": action,
                    "acknowledged_watermarks": batch.session_watermarks,
                }
                if side_effects:
                    out_nonblock["side_effects"] = side_effects
                return self._json_result(out_nonblock)
            next_batch = await runtime.wait_for_batch(
                grant_id=grant.grant_id,
                deadline_monotonic=deadline,
                cancel_event=cancel_event,
                session_id=wait_scope_sid,
                chat_type=wait_scope_type,
            )
            out_shell: Dict[str, Any] = {
                "ok": True,
                "action": action,
                "wait_result": {},
            }
            if not compact_wait:
                out_shell["acknowledged_watermarks"] = batch.session_watermarks
                out_shell["side_effects"] = side_effects
            elif side_effects:
                out_shell["side_effects"] = side_effects
            wait_budget = self._compact_wait_budget_for_envelope(out_shell) if compact_wait else COMPACT_MAX_TEXT_BYTES
            wait_payload, image_contents = await self._render_wait_outcome(
                grant=grant,
                runtime=runtime,
                batch=next_batch,
                known_prompt_version=self._config_manager.config.prompt_version(),
                compact=compact_wait,
                scope_sid=wait_scope_sid,
                scope_type=wait_scope_type,
                max_wait_bytes=wait_budget,
            )
            out_shell["wait_result"] = wait_payload
            return self._build_content_list(
                out_shell,
                image_contents,
            )

        # action == "reply"
        if not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送权限 (allow_send=false)。"})

        requested_session_id = str(args.get("session_id") or "").strip()
        if not requested_session_id:
            if len(batch.session_watermarks) == 1:
                target_session_id = next(iter(batch.session_watermarks))
            else:
                return self._json_result(
                    {
                        "ok": False,
                        "error": "当前批次包含多个会话，调用 plan_reply(action='reply') 时必须明确指定 session_id。",
                        "available_sessions": [
                            {"session_id": sid, "display_name": batch.session_names.get(sid, sid)}
                            for sid in batch.session_watermarks
                        ],
                    }
                )
        else:
            target_session_id = requested_session_id
            if target_session_id not in batch.session_watermarks:
                return self._json_result(
                    {"ok": False, "error": f"会话 {target_session_id!r} 不在当前批次 {batch_id!r} 的事件范围内。"}
                )
        if not self._session_allowed_for_grant(grant, runtime, target_session_id):
            return self._json_result({"ok": False, "error": f"会话 {target_session_id!r} 不在当前授权允许范围内。"})
        if batch.session_clear_epochs.get(target_session_id, 0) != runtime.clear_epoch(target_session_id):
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话刚刚执行了 /clear 清理上下文，当前批次已作废。",
                }
            )

        side_effects = await self._execute_side_effects(grant, runtime, args, batch=batch)
        queued_caps = self._queue_batch_image_captions(
            grant=grant,
            runtime=runtime,
            batch=batch,
            raw_captions=args.get("image_captions"),
            only_session_id=target_session_id,
        )
        if queued_caps > 0:
            side_effects["image_captions_queued"] = queued_caps

        expected_watermark = batch.session_watermarks.get(target_session_id, 0)
        if runtime.is_session_stale(target_session_id, expected_watermark):
            recovery = runtime.create_recovery_batch_for_session(target_session_id)
            updated_payload, images = await self._render_wait_outcome(
                grant=grant,
                runtime=runtime,
                batch=recovery,
                known_prompt_version=self._config_manager.config.prompt_version(),
                scope_sid=target_session_id,
                consume_rotation=False,
            )
            return self._build_content_list(
                {
                    "ok": False,
                    "stale": True,
                    "session_id": target_session_id,
                    "reason": "目标会话在你规划期间收到了新消息，请基于 updated_chat 重新调用 plan_reply。",
                    "side_effects": side_effects,
                    "updated_chat": updated_payload,
                },
                images,
            )

        target_msg_id = str(args.get("target_msg_id") or "").strip()
        session_events = [ev for ev in batch.events if ev.session_id == target_session_id and not ev.is_self]
        _, chat_type, _ = parse_session_id(target_session_id)
        if not target_msg_id and chat_type == "private" and session_events:
            target_msg_id = session_events[-1].platform_msg_id

        quote_guidance = await asyncio.to_thread(
            self._compute_quote_guidance_sync,
            target_session_id,
            chat_type == "group",
            target_msg_id,
        )
        cfg = self._config_manager.config
        runtime.reset_session_backoff(target_session_id)
        context_text = " ".join(ev.plain_text.strip() for ev in session_events[-5:] if ev.plain_text.strip())
        expressions = await self._select_expressions_for_reply(
            target_session_id,
            context_text,
            cfg.learning.expression_plan_limit,
        )
        alternate_style_hint: Optional[str] = None
        alt_styles = [s.strip() for s in cfg.personality.multiple_reply_style if s.strip()]
        if alt_styles and cfg.personality.multiple_probability > 0 and random.random() < cfg.personality.multiple_probability:
            alternate_style_hint = random.choice(alt_styles)

        drift_cfg = (
            cfg.reply_timing.group_attention_drift
            if chat_type == "group"
            else cfg.reply_timing.private_attention_drift
        )
        drift_guidance = self._format_attention_drift(drift_cfg) if drift_cfg.enabled else None

        now = time.time()
        batch_clear_epoch = batch.session_clear_epochs.get(target_session_id, 0)
        if batch_clear_epoch != runtime.clear_epoch(target_session_id):
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话刚刚执行了 /clear 清理上下文，当前批次已作废。",
                }
            )
        plan_id = f"pln_{uuid4().hex[:12]}"
        payload_data = {
            "batch_watermarks": batch.session_watermarks,
            "ignore_other_sessions": bool(args.get("ignore_other_sessions", False)),
            "quote_guidance": quote_guidance,
            "display_name": batch.session_names.get(target_session_id, target_session_id),
            "clear_epoch": batch_clear_epoch,
        }
        plan = McpPlanRecord(
            plan_id=plan_id,
            grant_id=grant.grant_id,
            focus_group_id=runtime.group_id,
            batch_id=batch_id,
            action="reply",
            target_session_id=target_session_id,
            target_msg_id=target_msg_id,
            target_watermark=expected_watermark,
            intent=str(args.get("intent") or ""),
            reply_style=str(args.get("reply_style") or "正常回复"),
            status="READY",
            payload_json=json.dumps(payload_data, ensure_ascii=False),
            created_at=now,
            expires_at=now + cfg.server.plan_ttl_seconds,
        )
        await asyncio.to_thread(self._insert_plan_sync, plan)
        await self._record_trace(
            session_id=target_session_id,
            display_name=payload_data["display_name"],
            stage="plan_reply",
            action="reply",
            summary=f"规划回复 ({plan.reply_style}): {plan.intent[:140] or '准备回复'}",
            detail={
                "intent": plan.intent,
                "reply_style": plan.reply_style,
                "target_msg_id": target_msg_id,
                "quote_recommended": bool(quote_guidance.get("recommended")),
                "expression_count": len(expressions),
                "side_effects": side_effects,
            },
            batch_id=batch_id,
            plan_id=plan_id,
            grant_id=grant.grant_id,
        )
        if batch_clear_epoch != runtime.clear_epoch(target_session_id):
            await asyncio.to_thread(self._update_plan_status_sync, plan_id, "CANCELLED")
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话刚刚执行了 /clear 清理上下文，当前批次与规划已作废。",
                }
            )

        result_body: Dict[str, Any] = {
            "ok": True,
            "action": "reply",
            "plan_id": plan_id,
            "session_id": target_session_id,
            "display_name": payload_data["display_name"],
            "target_msg_id": target_msg_id,
            "expires_in_seconds": cfg.server.plan_ttl_seconds,
            "quote_guidance": quote_guidance,
            "expressions": expressions,
            "side_effects": side_effects,
            "suggested_idempotency_key": f"idem_{plan_id}",
            "next_call": "请调用 send_and_wait 提交正式回复，并携带 plan_id 与 idempotency_key。",
        }
        if alternate_style_hint:
            result_body["alternate_reply_style"] = alternate_style_hint
        if drift_guidance:
            result_body["attention_drift"] = drift_guidance
        return self._json_result(result_body)

    async def _handle_send_and_wait(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        cancel_event: asyncio.Event,
    ) -> List[types.TextContent | types.ImageContent]:
        wait_timeout = self._clamp_timeout(args.get("wait_timeout_seconds"))
        deadline = time.monotonic() + wait_timeout

        if not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送权限 (allow_send=false)。"})

        plan_id = str(args.get("plan_id") or "").strip()
        idempotency_key = str(args.get("idempotency_key") or "").strip()
        if not plan_id or not idempotency_key:
            return self._json_result({"ok": False, "error": "plan_id 和 idempotency_key 均为必填项。"})

        text = str(args.get("text") or "")
        bubbles_arg = args.get("bubbles")
        bubbles: Optional[List[str]] = [str(item) for item in bubbles_arg] if isinstance(bubbles_arg, list) else None
        quote_arg = args.get("quote")
        mention_arg = args.get("mention_user_ids")
        mention_ids: List[str] = [str(uid).strip() for uid in mention_arg if str(uid).strip()] if isinstance(mention_arg, list) else []
        known_ver = str(args.get("known_prompt_version") or self._config_manager.config.prompt_version()).strip()
        wait_scope_sid = str(args.get("wait_session_id") or "").strip()
        wait_scope_type = str(args.get("wait_chat_type") or "").strip().lower()
        compact_wait = bool(args.get("compact_wait_result", False))
        wait_scope_sid, wait_scope_type, scope_err = self._resolve_wait_scope(
            grant, runtime, wait_scope_sid, wait_scope_type
        )
        if scope_err:
            return self._json_result({"ok": False, "error": scope_err})

        req_hash = _hash_send_request(plan_id, text, bubbles, quote_arg, mention_ids)
        existing_op = await asyncio.to_thread(self._get_operation_sync, grant.grant_id, idempotency_key)
        if existing_op is not None:
            if existing_op.request_hash != req_hash:
                return self._json_result(
                    {
                        "ok": False,
                        "idempotency_conflict": True,
                        "error": f"idempotency_key={idempotency_key!r} 已绑定不同的请求载荷。",
                    }
                )
            if existing_op.status == "EXECUTING":
                return self._json_result(
                    {
                        "ok": False,
                        "in_progress": True,
                        "error": "该 idempotency_key 正在发送执行中，请勿并发重复提交。",
                    }
                )
            cached_receipt = json.loads(existing_op.receipt_json or "{}")
            cached_receipt["replayed"] = True
            cached_receipt["operation_status"] = existing_op.status
            next_batch = await runtime.wait_for_batch(
                grant_id=grant.grant_id,
                deadline_monotonic=deadline,
                cancel_event=cancel_event,
                session_id=wait_scope_sid,
                chat_type=wait_scope_type,
            )
            out_rcpt = self._compact_send_receipt(cached_receipt) if compact_wait else cached_receipt
            out_shell = {
                "ok": existing_op.status == "SUCCEEDED",
                "send_receipt": out_rcpt,
                "wait_result": {},
            }
            wait_budget = self._compact_wait_budget_for_envelope(out_shell) if compact_wait else COMPACT_MAX_TEXT_BYTES
            wait_payload, image_contents = await self._render_wait_outcome(
                grant=grant,
                runtime=runtime,
                batch=next_batch,
                known_prompt_version=known_ver,
                compact=compact_wait,
                scope_sid=wait_scope_sid,
                scope_type=wait_scope_type,
                max_wait_bytes=wait_budget,
            )
            out_shell["wait_result"] = wait_payload
            return self._build_content_list(out_shell, image_contents)

        plan = await asyncio.to_thread(self._get_plan_sync, plan_id)
        if plan is None or plan.grant_id != grant.grant_id or plan.focus_group_id != runtime.group_id:
            return self._json_result({"ok": False, "error": f"plan_id {plan_id!r} 不存在或不属于当前授权。"})
        if plan.action != "reply":
            return self._json_result({"ok": False, "error": f"plan_id {plan_id!r} 不是可发送的 reply 计划。"})
        if plan.status != "READY":
            return self._json_result({"ok": False, "error": f"plan_id {plan_id!r} 当前状态为 {plan.status}，无法重复执行。"})
        if time.time() > plan.expires_at:
            await asyncio.to_thread(self._update_plan_status_sync, plan_id, "EXPIRED")
            return self._json_result({"ok": False, "error": "plan_id 已过期，请重新 wait_events 并 plan_reply。"})
        if not self._session_allowed_for_grant(grant, runtime, plan.target_session_id):
            await asyncio.to_thread(self._update_plan_status_sync, plan_id, "CANCELLED")
            return self._json_result({"ok": False, "error": f"会话 {plan.target_session_id!r} 不在当前授权允许范围内。"})
        plan_payload_pre = json.loads(plan.payload_json or "{}")
        expected_clear_epoch = int(plan_payload_pre.get("clear_epoch", 0))
        if expected_clear_epoch != runtime.clear_epoch(plan.target_session_id):
            await asyncio.to_thread(self._update_plan_status_sync, plan_id, "CANCELLED")
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话刚刚执行了 /clear 清理上下文，旧计划已作废。",
                }
            )

        if runtime.is_session_stale(plan.target_session_id, plan.target_watermark):
            await asyncio.to_thread(self._update_plan_status_sync, plan_id, "CANCELLED")
            recovery = runtime.create_recovery_batch_for_session(plan.target_session_id)
            updated_payload, images = await self._render_wait_outcome(
                grant=grant,
                runtime=runtime,
                batch=recovery,
                known_prompt_version=known_ver,
                scope_sid=plan.target_session_id,
                consume_rotation=False,
            )
            return self._build_content_list(
                {
                    "ok": False,
                    "stale": True,
                    "sent_count": 0,
                    "reason": "发送前目标会话收到新消息，已安全中止本次发送，请基于 updated_chat 重新规划。",
                    "updated_chat": updated_payload,
                },
                images,
            )

        cfg = self._config_manager.config
        try:
            if bubbles is not None:
                self._enforce_outbound_dlp(*bubbles)
                segments = process_reply_bubbles(bubbles, cfg.post_process, bot_nickname=cfg.personality.nickname)
            else:
                self._enforce_outbound_dlp(text)
                segments = process_reply_text(text, cfg.post_process, bot_nickname=cfg.personality.nickname)
            self._enforce_outbound_dlp(*(seg.text for seg in segments))
        except SensitiveLeakError as exc:
            logger.warning("send_and_wait 触发出站敏感信息硬拦截 (plan_id=%s): %s", plan_id, exc)
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "sensitive_leak",
                    "error": str(exc),
                    "hint": "plan_id 仍有效；严禁在回复中包含密钥、Token 或本机敏感路径，请改用安全内容重试。",
                }
            )
        except DraftLeakError as exc:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "draft_leak",
                    "error": str(exc),
                    "hint": "plan_id 仍有效，请去掉思考/草稿残留后使用新的 idempotency_key 重新调用 send_and_wait。",
                }
            )
        except EmptyReplyError as exc:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "empty_reply",
                    "error": str(exc),
                    "hint": "plan_id 仍有效，请提供有效可见文本后重新调用 send_and_wait。",
                }
            )

        op = McpOperationRecord(
            grant_id=grant.grant_id,
            idempotency_key=idempotency_key,
            plan_id=plan_id,
            operation_type="send_reply",
            target_session_id=plan.target_session_id,
            request_hash=req_hash,
            status="EXECUTING",
            created_at=time.time(),
            updated_at=time.time(),
        )
        op_id = await asyncio.to_thread(self._start_operation_sync, op, plan_id)

        payload_meta = json.loads(plan.payload_json or "{}")
        display_name = str(payload_meta.get("display_name") or plan.target_session_id)
        quote_guidance = payload_meta.get("quote_guidance") or {}
        should_quote = bool(quote_guidance.get("recommended", False)) if quote_arg is None else bool(quote_arg)
        quote_msg_id = plan.target_msg_id if (should_quote and plan.target_msg_id) else ""
        if quote_msg_id and runtime.is_message_recalled(plan.target_session_id, quote_msg_id):
            quote_msg_id = ""
        platform, chat_type, target_id = parse_session_id(plan.target_session_id)
        if chat_type == "group" and cfg.reply_timing.enable_reply_at:
            plan_batch = runtime.get_batch(plan.batch_id) if plan.batch_id else None
            if plan_batch is not None:
                bot_self_qq_sw = (self._onebot.bot_qq or cfg.onebot.bot_qq or "").strip()
                for cid in self._extract_schedule_creator_ids(
                    plan_batch.events,
                    plan.target_session_id,
                    bot_self_qq=bot_self_qq_sw,
                ):
                    if cid not in mention_ids:
                        mention_ids.append(cid)
        effective_mentions = mention_ids if (mention_ids and chat_type == "group" and cfg.reply_timing.enable_reply_at) else None
        sent_messages: List[Dict[str, Any]] = []
        aborted_stale = False
        aborted_cancelled = False
        send_error: Optional[str] = None

        try:
            for idx, seg in enumerate(segments):
                if idx > 0:
                    delay = calculate_typing_time(seg.text, typing_speed=cfg.post_process.typing_speed)
                    budget = max(0.0, deadline - time.monotonic() - 2.0)
                    sleep_for = min(delay, budget)
                    if sleep_for > 0:
                        if await FocusGroupRuntime._sleep_or_cancel(sleep_for, cancel_event):
                            aborted_cancelled = True
                            break
                    if runtime.is_session_stale(plan.target_session_id, plan.target_watermark):
                        aborted_stale = True
                        break
                if cancel_event.is_set() or expected_clear_epoch != runtime.clear_epoch(plan.target_session_id):
                    aborted_cancelled = True
                    break

                bubble_quote = (
                    quote_msg_id
                    if idx == 0
                    else (sent_messages[-1]["message_id"] if (seg.quote_previous and sent_messages and sent_messages[-1].get("message_id")) else "")
                )
                res = await self._onebot.send_message(
                    chat_type=chat_type,
                    target_id=target_id,
                    text=seg.text,
                    quote_msg_id=bubble_quote,
                    mention_user_ids=effective_mentions if idx == 0 else None,
                )
                msg_id = str(res.get("message_id") or "")
                await self._focus_manager.record_self_message(
                    session_id=plan.target_session_id,
                    platform=platform,
                    chat_type=chat_type,
                    target_id=target_id,
                    display_name=display_name,
                    account_id=self._onebot.bot_qq,
                    platform_msg_id=msg_id,
                    text=str(res.get("display_text") or seg.text),
                    segments=res.get("segments", []),
                    reply_to_msg_id=bubble_quote,
                )
                sent_messages.append({"bubble_index": idx, "message_id": msg_id, "text": seg.text})
        except (OneBotError, Exception) as exc:
            send_error = str(exc)
            logger.error("send_and_wait 发送失败 (plan_id=%s, sent=%d): %s", plan_id, len(sent_messages), exc)

        receipt: Dict[str, Any] = {
            "plan_id": plan_id,
            "idempotency_key": idempotency_key,
            "session_id": plan.target_session_id,
            "display_name": display_name,
            "quoted_msg_id": quote_msg_id if sent_messages else "",
            "sent_count": len(sent_messages),
            "total_bubbles": len(segments),
            "partial_sent": 0 < len(sent_messages) < len(segments),
            "aborted_stale": aborted_stale,
            "aborted_cancelled": aborted_cancelled,
            "messages": sent_messages,
            "replayed": False,
        }
        if send_error:
            receipt["error"] = send_error
            op_status = "UNKNOWN" if sent_messages else "FAILED"
            plan_status = "COMPLETED" if sent_messages else "CANCELLED"
        else:
            op_status = "SUCCEEDED" if sent_messages else "CANCELLED"
            plan_status = "COMPLETED"

        await asyncio.to_thread(
            self._finish_operation_sync,
            op_id,
            plan_id,
            op_status,
            plan_status,
            json.dumps(receipt, ensure_ascii=False),
            send_error or "",
        )
        radar_rec = await self._record_outbound_radar_turn(
            session_id=plan.target_session_id,
            batch_id=plan.batch_id,
            turn_key=plan_id,
            sent_messages=sent_messages,
            submitted_bubbles=len(segments),
        )
        sw_latency = int(max(0.0, (time.time() - plan.created_at) * 1000))
        sw_preview = " / ".join(str(m.get("text") or "")[:40] for m in sent_messages[:3])
        await self._record_trace(
            session_id=plan.target_session_id,
            display_name=display_name,
            stage="send_and_wait",
            action="sent" if sent_messages else ("error" if send_error else "cancelled"),
            summary=f"发送 {len(sent_messages)} 条气泡: {sw_preview}" if sent_messages else (send_error or "未发送"),
            detail={
                "sent_count": len(sent_messages),
                "total_bubbles": len(segments),
                "bubbles": [m.get("text", "") for m in sent_messages],
                "quoted_msg_id": receipt.get("quoted_msg_id", ""),
                "aborted_stale": aborted_stale,
                "anti_slop_radar": radar_rec,
                "error": send_error or "",
            },
            batch_id=plan.batch_id,
            plan_id=plan_id,
            grant_id=grant.grant_id,
            latency_ms=sw_latency,
        )

        if send_error and not sent_messages:
            runtime.mark_batch_settled(plan.batch_id)
            return self._json_result({"ok": False, "send_receipt": receipt, "error": send_error})

        if sent_messages:
            runtime.record_reply_activity(plan.target_session_id, delivered=True)

        ack_map: Dict[str, int] = {plan.target_session_id: plan.target_watermark}
        if payload_meta.get("ignore_other_sessions") and isinstance(payload_meta.get("batch_watermarks"), dict):
            for sid, seq in payload_meta["batch_watermarks"].items():
                sid_str = str(sid)
                if self._session_allowed_for_grant(grant, runtime, sid_str) and not self._is_private_cross_session_blocked(
                    grant, runtime, sid_str, batch_id=plan.batch_id
                ):
                    ack_map[sid_str] = int(seq)
        await runtime.acknowledge_sessions(ack_map)

        if aborted_stale:
            runtime.flush_session(plan.target_session_id)

        runtime.mark_batch_settled(plan.batch_id)

        next_batch = await runtime.wait_for_batch(
            grant_id=grant.grant_id,
            deadline_monotonic=deadline,
            cancel_event=cancel_event,
            session_id=wait_scope_sid,
            chat_type=wait_scope_type,
        )
        out_rcpt = self._compact_send_receipt(receipt) if compact_wait else receipt
        out_shell = {
            "ok": send_error is None,
            "send_receipt": out_rcpt,
            "wait_result": {},
        }
        wait_budget = self._compact_wait_budget_for_envelope(out_shell) if compact_wait else COMPACT_MAX_TEXT_BYTES
        wait_payload, image_contents = await self._render_wait_outcome(
            grant=grant,
            runtime=runtime,
            batch=next_batch,
            known_prompt_version=known_ver,
            compact=compact_wait,
            scope_sid=wait_scope_sid,
            scope_type=wait_scope_type,
            max_wait_bytes=wait_budget,
        )
        out_shell["wait_result"] = wait_payload
        return self._build_content_list(out_shell, image_contents)

    async def _after_chat_send(
        self, grant: McpGrantRecord, runtime: FocusGroupRuntime, batch: FocusBatch, sid: str,
        args: Dict[str, Any], tail_done: Optional[asyncio.Future[bool]],
    ) -> None:
        """Arm only on actual delivery. Never wait for paced tails inside the sending tool."""
        if not batch.bridge_epoch or batch.interrupted or self._focus_manager.resolve_session_domain(sid) != "real_chat":
            return
        private = ":private:" in sid
        wants_more = args.get("continue_chat") is True and batch.continue_depth < MAX_CHAT_CONTINUES and (
            private or self._config_manager.config.reply_timing.group_continue_chat
        )
        value = args.get("interest")
        edit = private and isinstance(value, str)
        if not wants_more and not edit:
            return
        original_epoch = batch.session_clear_epochs[sid]
        gid = grant.grant_id
        item_id = str(args.get("interest_id") or "").strip()
        text = " ".join(value.split()) if isinstance(value, str) else ""

        async def finish() -> None:
            if tail_done is not None and not await tail_done:
                return
            if batch.interrupted or runtime.clear_epoch(sid) != original_epoch:
                return
            if edit and len(text) <= 100 and (text or item_id):
                try:
                    self._enforce_outbound_dlp(text)
                    batch.new_interest = await asyncio.to_thread(
                        change_interest, self._db, gid, sid, text, item_id, now=time.time(), offer=wants_more
                    )
                except SensitiveLeakError:
                    logger.warning("私聊兴趣含敏感凭证，已丢弃")
                except Exception:
                    logger.exception("兴趣保存失败，消息已发出，不重试发送")
            if wants_more and self._focus_manager.resolve_session_domain(sid) == "real_chat":
                runtime.request_chat_continue(gid, sid, batch)

        if tail_done is None:
            await finish()
        else:
            task = asyncio.create_task(finish(), name="protocol.after_chat_send")
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def _offer_interest(
        self, entry: Dict[str, Any], grant_id: str, sid: str, query: str, *, idle: bool = False,
    ) -> None:
        if not (idle or query) or self._focus_manager.resolve_session_domain(sid) != "real_chat":
            return
        try:
            items = await asyncio.to_thread(recall_interest, self._db, grant_id, sid, query, idle=idle)
            if items:
                entry["bot_interests"] = items
        except Exception:
            logger.exception("读取私聊兴趣失败，继续正常聊天")

    async def _handle_execute_reply(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        cancel_event: asyncio.Event,
    ) -> List[types.TextContent | types.ImageContent]:
        exec_start_ts = time.time()
        wait_after_send = bool(args.get("wait_after_send", False))
        wait_timeout = self._clamp_timeout(args.get("wait_timeout_seconds"))
        deadline = time.monotonic() + wait_timeout
        known_ver = str(args.get("known_prompt_version") or "skip").strip()
        wait_scope_sid = str(args.get("wait_session_id") or "").strip()
        wait_scope_type = str(args.get("wait_chat_type") or "").strip().lower()
        compact_wait = bool(args.get("compact_wait_result", False))

        if not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送权限 (allow_send=false)。"})
        if wait_after_send:
            wait_scope_sid, wait_scope_type, scope_err = self._resolve_wait_scope(
                grant, runtime, wait_scope_sid, wait_scope_type
            )
            if scope_err:
                return self._json_result({"ok": False, "error": scope_err})

        batch_id = str(args.get("batch_id") or "").strip()
        if not batch_id:
            return self._json_result({"ok": False, "error": "batch_id 不能为空。"})

        batch = runtime.get_batch(batch_id)
        if batch is None:
            if runtime.is_batch_cleared(batch_id):
                return self._json_result(
                    {
                        "ok": False,
                        "clear_context_triggered": True,
                        "rotate_context": True,
                        "error": "目标会话刚刚执行了 /clear 清理上下文，当前批次已作废。",
                    }
                )
            return self._json_result(
                {"ok": False, "error": "batch_id 无效或已过期，请重新调用 wait_events 获取最新消息。"}
            )

        requested_session_id = str(args.get("session_id") or "").strip()
        if not requested_session_id:
            if len(batch.session_watermarks) == 1:
                target_session_id = next(iter(batch.session_watermarks))
            else:
                return self._json_result(
                    {
                        "ok": False,
                        "error": "当前批次包含多个会话，调用 execute_reply 时必须明确指定 session_id。",
                        "available_sessions": [
                            {"session_id": sid, "display_name": batch.session_names.get(sid, sid)}
                            for sid in batch.session_watermarks
                        ],
                    }
                )
        else:
            target_session_id = requested_session_id
            if target_session_id not in batch.session_watermarks:
                return self._json_result(
                    {"ok": False, "error": f"会话 {target_session_id!r} 不在当前批次 {batch_id!r} 的事件范围内。"}
                )
        if not self._session_allowed_for_grant(grant, runtime, target_session_id):
            return self._json_result({"ok": False, "error": f"会话 {target_session_id!r} 不在当前授权允许范围内。"})
        if batch.session_clear_epochs.get(target_session_id, 0) != runtime.clear_epoch(target_session_id):
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话刚刚执行了 /clear 清理上下文，当前批次已作废。",
                }
            )

        platform, chat_type, target_id = parse_session_id(target_session_id)
        expected_watermark = batch.session_watermarks.get(target_session_id, 0)
        session_events = [
            ev for ev in batch.events if ev.session_id == target_session_id and not ev.is_self and not ev.is_notify
        ]
        session_msg_events = [ev for ev in session_events if ev.event_kind == "message" and ev.platform_msg_id]
        staged_peek = self._staged_batch_notes.get(batch_id) or {}
        target_msg_id = str(args.get("target_msg_id") or staged_peek.get("target_msg_id") or "").strip()
        if not target_msg_id and chat_type == "private" and session_msg_events:
            target_msg_id = session_msg_events[-1].platform_msg_id

        text = str(args.get("text") or "")
        bubbles_arg = args.get("bubbles")
        bubbles: Optional[List[str]] = [str(item) for item in bubbles_arg] if isinstance(bubbles_arg, list) else None
        emoji_query = str(args.get("emoji_query") or "").strip()
        emoji_emotion = str(args.get("emoji_emotion") or emoji_query or "").strip()
        emoji_content = str(args.get("emoji_content") or "").strip()
        emoji_hash_arg = str(args.get("emoji_hash") or "").strip()
        context_emoji_arg = args.get("context_emoji") if isinstance(args.get("context_emoji"), dict) else None
        attach_pics_arg = args.get("attach_pics") if isinstance(args.get("attach_pics"), list) else []
        available = self._plugin_runtime.reply_attachments() if self._plugin_runtime else {}
        attachments: list[PendingAttachment] = []
        for key, (pid, spec) in available.items():
            raw = args.get(key)
            if not isinstance(raw, list):
                continue
            ids = list(dict.fromkeys(str(x or "").strip() for x in raw if str(x or "").strip()))[:3]
            if ids:
                options = {k: args[k] for k in spec.schema if k in args and k != key}
                attachments.append(PendingAttachment(pid, spec, ids, options))
        for key, value in args.items():
            if key.endswith("_ids") and key != "mention_ids" and key not in available and value:
                return [*self._json_result({"ok": False, "error_type": "plugin_unavailable", "error": f"附件不可用: {key}"})]
        emoji_position = str(args.get("emoji_position") or "parallel").strip().lower()
        if emoji_position not in ("parallel", "before", "after"):
            emoji_position = "parallel"
        quote_arg = args.get("quote")
        mention_arg = args.get("mention_user_ids")
        attach_at_arg = args.get("attach_at")
        raw_mention_tokens: List[str] = []
        raw_attach_at_tokens: List[str] = []
        if isinstance(mention_arg, list):
            raw_mention_tokens.extend(str(x).strip() for x in mention_arg if str(x).strip())
        elif isinstance(mention_arg, str) and mention_arg.strip():
            raw_mention_tokens.append(mention_arg.strip())
        if isinstance(attach_at_arg, list):
            raw_attach_at_tokens.extend(str(x).strip() for x in attach_at_arg if str(x).strip())
        elif isinstance(attach_at_arg, str) and attach_at_arg.strip():
            raw_attach_at_tokens.append(attach_at_arg.strip())
        if raw_attach_at_tokens and not self._config_manager.config.reply_timing.enable_reply_at:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "reply_at_disabled",
                    "error": "回复时 @ 用户已关闭，不能使用 attach_at。",
                    "hint": "batch_id 仍有效，请去掉 attach_at 后重试 execute_reply。",
                }
            )
        raw_mention_tokens.extend(raw_attach_at_tokens)
        mention_ids: List[str] = (
            await asyncio.to_thread(
                self._resolve_mention_targets_sync,
                session_id=target_session_id,
                batch_events=batch.events,
                raw_tokens=raw_mention_tokens,
            )
            if raw_mention_tokens
            else []
        )
        _, target_chat_type_pre, _ = parse_session_id(target_session_id)
        if target_chat_type_pre == "group" and self._config_manager.config.reply_timing.enable_reply_at:
            bot_self_qq_pre = (self._onebot.bot_qq or self._config_manager.config.onebot.bot_qq or "").strip()
            for cid in self._extract_schedule_creator_ids(
                batch.events,
                target_session_id,
                bot_self_qq=bot_self_qq_pre,
            ):
                if cid not in mention_ids:
                    mention_ids.append(cid)
        raw_max_stale = args.get("max_consecutive_stale")
        try:
            max_consecutive_stale = max(0, min(int(0 if raw_max_stale is None else raw_max_stale), 5))
        except (TypeError, ValueError):
            max_consecutive_stale = 0

        has_media_request = bool(
            emoji_emotion
            or emoji_content
            or emoji_hash_arg
            or context_emoji_arg is not None
            or attach_pics_arg
            or attachments
        )
        req_hash = _hash_execute_request(
            batch_id=batch_id,
            session_id=target_session_id,
            text=text,
            bubbles=bubbles,
            emoji_query=f"{emoji_emotion}|{emoji_content}|{json.dumps(context_emoji_arg or {}, sort_keys=True)}|{json.dumps(attach_pics_arg, sort_keys=True)}",
            emoji_hash=emoji_hash_arg,
            quote=quote_arg,
            mention_ids=mention_ids,
            attachment_ids={a.spec.argument: a.ids for a in attachments},
        )
        idempotency_key = str(args.get("idempotency_key") or "").strip() or f"idem_exec_{req_hash[:16]}"

        existing_op = await asyncio.to_thread(self._get_operation_sync, grant.grant_id, idempotency_key)
        if existing_op is not None:
            if existing_op.request_hash != req_hash:
                return self._json_result(
                    {
                        "ok": False,
                        "idempotency_conflict": True,
                        "error": f"idempotency_key={idempotency_key!r} 已绑定不同的请求载荷。",
                    }
                )
            if existing_op.status == "EXECUTING":
                return self._json_result(
                    {
                        "ok": False,
                        "in_progress": True,
                        "error": "该 idempotency_key 正在发送执行中，请勿并发重复提交。",
                    }
                )
            cached_receipt = json.loads(existing_op.receipt_json or "{}")
            cached_receipt["replayed"] = True
            cached_receipt["operation_status"] = existing_op.status
            runtime.mark_batch_settled(batch_id)
            out_cached = self._compact_send_receipt(cached_receipt) if compact_wait else cached_receipt
            if not wait_after_send:
                return self._json_result({"ok": existing_op.status == "SUCCEEDED", "send_receipt": out_cached})
            next_batch = await runtime.wait_for_batch(
                grant_id=grant.grant_id,
                deadline_monotonic=deadline,
                cancel_event=cancel_event,
                session_id=wait_scope_sid,
                chat_type=wait_scope_type,
            )
            out_shell = {
                "ok": existing_op.status == "SUCCEEDED",
                "send_receipt": out_cached,
                "wait_result": {},
            }
            wait_budget = self._compact_wait_budget_for_envelope(out_shell) if compact_wait else COMPACT_MAX_TEXT_BYTES
            wait_payload, image_contents = await self._render_wait_outcome(
                grant=grant,
                runtime=runtime,
                batch=next_batch,
                known_prompt_version=known_ver,
                compact=compact_wait,
                scope_sid=wait_scope_sid,
                scope_type=wait_scope_type,
                max_wait_bytes=wait_budget,
            )
            out_shell["wait_result"] = wait_payload
            return self._build_content_list(out_shell, image_contents)

        if runtime.is_batch_settled(batch_id):
            return self._json_result(
                {
                    "ok": False,
                    "already_settled": True,
                    "error": f"batch_id={batch_id!r} 已结算，请勿重复发送。",
                }
            )

        cfg = self._config_manager.config
        staged_meta_peek = self._staged_batch_notes.get(batch_id, {})
        effective_reply_style = str(
            args.get("a_reply_style")
            or args.get("reply_style")
            or staged_meta_peek.get("reply_style")
            or "正常回复"
        ).strip()
        try:
            if bubbles is not None and (bubbles or not has_media_request):
                self._enforce_outbound_dlp(*bubbles)
                segments = process_reply_bubbles(
                    bubbles,
                    cfg.post_process,
                    bot_nickname=cfg.personality.nickname,
                    reply_style=effective_reply_style,
                )
            elif text.strip() or not has_media_request:
                self._enforce_outbound_dlp(text)
                segments = process_reply_text(text, cfg.post_process, bot_nickname=cfg.personality.nickname)
            else:
                segments = []
            self._enforce_outbound_dlp(*(seg.text for seg in segments))
        except SensitiveLeakError as exc:
            logger.warning("execute_reply 触发出站敏感信息硬拦截 (batch_id=%s): %s", batch_id, exc)
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "sensitive_leak",
                    "error": str(exc),
                    "hint": "batch_id 仍有效；严禁在回复中包含密钥、Token 或本机敏感路径，请改用正常对话内容重试。",
                }
            )
        except DraftLeakError as exc:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "draft_leak",
                    "error": str(exc),
                    "hint": "batch_id 仍有效，请去掉思考/草稿残留后重试 execute_reply。",
                }
            )
        except EmptyReplyError as exc:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "empty_reply",
                    "error": str(exc),
                    "hint": "batch_id 仍有效，请提供有效文本或表情包参数后重试 execute_reply。",
                }
            )

        should_abort_stale, stale_count = runtime.check_and_record_stale(
            target_session_id,
            expected_watermark,
            max_consecutive=max_consecutive_stale,
        )
        side_effects = await self._execute_side_effects(grant, runtime, args, batch=batch)
        queued_caps = self._queue_batch_image_captions(
            grant=grant,
            runtime=runtime,
            batch=batch,
            raw_captions=args.get("image_captions"),
            only_session_id=target_session_id,
        )
        if queued_caps > 0:
            side_effects["image_captions_queued"] = queued_caps

        if should_abort_stale:
            runtime.mark_batch_settled(batch_id)
            recovery = runtime.create_recovery_batch_for_session(target_session_id)
            updated_payload, images = await self._render_wait_outcome(
                grant=grant,
                runtime=runtime,
                batch=recovery,
                known_prompt_version=known_ver,
                compact=compact_wait,
                scope_sid=wait_scope_sid or target_session_id,
                scope_type=wait_scope_type or chat_type,
                consume_rotation=False,
            )
            return self._build_content_list(
                {
                    "ok": False,
                    "stale": True,
                    "stale_count": stale_count,
                    "sent_count": 0,
                    "session_id": target_session_id,
                    "side_effects": side_effects,
                    "reason": "发送前目标会话收到新消息，已安全中止本次发送，请基于 updated_chat 重新规划回复。",
                    "updated_chat": updated_payload,
                },
                images,
            )

        has_newer_events = stale_count > 0
        stale_bypassed = stale_count > max_consecutive_stale
        runtime.reset_session_backoff(target_session_id)

        emoji_payload: Optional[Tuple[str, str, bytes]] = None  # (hash_or_id, desc, raw_bytes)
        emoji_from_catalog = False
        emoji_matched = False
        if context_emoji_arg is not None:
            ctx_msg_id = str(context_emoji_arg.get("msg_id") or "").strip()
            ctx_idx = int(context_emoji_arg.get("index", 0) or 0)
            ctx_bytes, ctx_sha, ctx_desc = await self._resolve_context_media_bytes(
                target_session_id,
                ctx_msg_id,
                ctx_idx,
                want_emoji=True,
                batch=batch,
            )
            if ctx_bytes:
                emoji_payload = (ctx_sha or f"ctx:{ctx_msg_id}:{ctx_idx}", ctx_desc or "上下文表情", ctx_bytes)
                emoji_matched = True
        elif (emoji_hash_arg or emoji_emotion or emoji_content) and self._emoji is not None:
            resolved_hash = emoji_hash_arg
            if not resolved_hash and (emoji_emotion or emoji_content):
                matched_emo = await self._emoji.match_emoji(emotion=emoji_emotion, content=emoji_content)
                if matched_emo:
                    resolved_hash = str(matched_emo.get("emoji_hash") or "")
            if resolved_hash:
                loaded_emo = await asyncio.to_thread(
                    self._emoji.load_emoji_bytes_sync,
                    resolved_hash,
                    require_registered=True,
                )
                if loaded_emo is not None:
                    emo_rec, emo_bytes = loaded_emo
                    emoji_payload = (emo_rec.emoji_hash, emo_rec.description, emo_bytes)
                    emoji_from_catalog = True
                    emoji_matched = True

        attached_pic_payloads: List[Tuple[str, bytes]] = []
        for pic_ref in attach_pics_arg[:4]:
            if not isinstance(pic_ref, dict):
                continue
            p_msg_id = str(pic_ref.get("msg_id") or "").strip()
            p_idx = int(pic_ref.get("index", 0) or 0)
            if not p_msg_id:
                continue
            p_bytes, p_sha, _p_desc = await self._resolve_context_media_bytes(
                target_session_id,
                p_msg_id,
                p_idx,
                want_emoji=False,
                batch=batch,
            )
            if p_bytes:
                attached_pic_payloads.append((p_sha or f"{p_msg_id}:{p_idx}", p_bytes))

        display_name = batch.session_names.get(target_session_id, target_session_id)
        attachment_error = await validate_and_authorize_reply_attachments(
            plugin_runtime=self._plugin_runtime,
            target_session_id=target_session_id,
            display_name=display_name,
            grant_allow_send=grant.allow_send,
            attachments=attachments,
        )
        if attachment_error is not None:
            return [*self._json_result(attachment_error)]

        if (
            not segments
            and emoji_payload is None
            and not attached_pic_payloads
            and not attachments
        ):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "emoji_not_found",
                    "error": "未找到匹配的表情包或上下文图片，且未提供可发送文本。",
                }
            )

        quote_guidance = await asyncio.to_thread(
            self._compute_quote_guidance_sync,
            target_session_id,
            chat_type == "group",
            target_msg_id,
        )
        target_found = bool(quote_guidance.get("target_found", False))
        target_distance = int(quote_guidance.get("target_distance", 0) or 0)
        quote_freq = str(quote_guidance.get("frequency") or "")
        dislocated_by_newer = (
            has_newer_events
            and bool(target_msg_id)
            and target_found
            and quote_freq != "never"
            and ((chat_type == "group" and target_distance >= 1) or (chat_type == "private" and target_distance >= 2))
        )
        if not target_msg_id or not target_found:
            should_quote = False
        elif quote_arg is True:
            should_quote = True
        elif dislocated_by_newer or (max_consecutive_stale > 0 and stale_bypassed):
            should_quote = True
        elif quote_arg is False:
            should_quote = False
        else:
            should_quote = bool(quote_guidance.get("recommended", False))
        quote_msg_id = target_msg_id if should_quote else ""
        # Align with MaiBot: recalled target never aborts sending; only omit OneBot reply segment to a deleted msg.
        if quote_msg_id and runtime.is_message_recalled(target_session_id, quote_msg_id):
            quote_msg_id = ""
        # Align with MaiBot (context.py:470-473): explicit @ mentions are preserved even when quoting.
        bot_self_qq = (self._onebot.bot_qq or "").strip()
        dedup_mentions: List[str] = []
        for uid in mention_ids:
            if uid and uid != bot_self_qq and uid not in dedup_mentions:
                dedup_mentions.append(uid)
        effective_mentions = (
            dedup_mentions
            if (dedup_mentions and chat_type == "group" and cfg.reply_timing.enable_reply_at)
            else None
        )

        now = time.time()
        plan_id = f"pln_{uuid4().hex[:12]}"
        staged_meta = self._staged_batch_notes.pop(batch_id, {})
        intent_note = str(args.get("chat_anlyze") or args.get("intent") or staged_meta.get("chat_anlyze") or "")
        style_note = str(
            args.get("a_reply_style")
            or args.get("reply_style")
            or staged_meta.get("reply_style")
            or "正常回复"
        ).strip()
        plan_rec = McpPlanRecord(
            plan_id=plan_id,
            grant_id=grant.grant_id,
            focus_group_id=runtime.group_id,
            batch_id=batch_id,
            action="reply",
            target_session_id=target_session_id,
            target_msg_id=target_msg_id,
            target_watermark=expected_watermark,
            intent=intent_note,
            reply_style=style_note,
            status="READY",
            payload_json=json.dumps(
                {
                    "mode": "execute_reply",
                    "emoji_query": emoji_query,
                    "stale_bypassed": stale_bypassed,
                    "quote_guidance": quote_guidance,
                    "display_name": display_name,
                },
                ensure_ascii=False,
            ),
            created_at=now,
            expires_at=now + cfg.server.plan_ttl_seconds,
        )
        await asyncio.to_thread(self._insert_plan_sync, plan_rec)

        op = McpOperationRecord(
            grant_id=grant.grant_id,
            idempotency_key=idempotency_key,
            plan_id=plan_id,
            operation_type="execute_reply",
            target_session_id=target_session_id,
            request_hash=req_hash,
            status="EXECUTING",
            created_at=now,
            updated_at=now,
        )
        op_id = await asyncio.to_thread(self._start_operation_sync, op, plan_id)
        expected_exec_epoch = batch.session_clear_epochs.get(target_session_id, 0)
        async def _on_catalog_emoji_sent(sent_hash: str) -> None:
            if emoji_from_catalog and self._emoji is not None:
                await asyncio.to_thread(self._emoji.record_emoji_sent_sync, sent_hash)

        tail_done: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        delivery = await deliver_execute_reply(
            tail_done=tail_done,
            interrupted=lambda: batch.control.stop.is_set() or bool(batch.continue_depth and batch.interrupted),
            cfg=cfg,
            onebot=self._onebot,
            focus_manager=self._focus_manager,
            plugin_runtime=self._plugin_runtime,
            runtime=runtime,
            grant_id=grant.grant_id,
            grant_allow_send=grant.allow_send,
            plan_id=plan_id,
            batch_id=batch_id,
            idempotency_key=idempotency_key,
            target_session_id=target_session_id,
            platform=platform,
            chat_type=chat_type,
            target_id=target_id,
            display_name=display_name,
            expected_exec_epoch=expected_exec_epoch,
            expected_watermark=expected_watermark,
            max_consecutive_stale=max_consecutive_stale,
            stale_bypassed=stale_bypassed,
            deadline=deadline,
            cancel_event=cancel_event,
            quote_msg_id=quote_msg_id,
            effective_mentions=effective_mentions,
            segments=segments,
            emoji_payload=emoji_payload,
            emoji_position=emoji_position,
            emoji_requested=bool(emoji_hash_arg or emoji_emotion or emoji_content or context_emoji_arg is not None),
            emoji_matched=emoji_matched,
            on_emoji_sent=_on_catalog_emoji_sent if emoji_from_catalog else None,
            attached_pic_payloads=attached_pic_payloads,
            attachments=tuple(attachments),
            side_effects=side_effects,
            pacer=(
                self._delivery_pacer
                if (not wait_after_send and cfg.post_process.async_bubble_pacer_enabled and cfg.post_process.typing_speed > 0)
                else None
            ),
        )
        receipt = delivery.receipt
        op_status = delivery.op_status
        plan_status = delivery.plan_status
        any_delivered = delivery.any_delivered
        send_error = delivery.send_error
        first_send_at = delivery.first_send_at
        sent_messages = delivery.sent_messages
        sent_pics = delivery.sent_pics
        sent_attachments = delivery.sent_attachments
        emoji_sent = delivery.emoji_sent
        aborted_stale = bool(receipt.get("aborted_stale"))

        await asyncio.to_thread(
            self._finish_operation_sync,
            op_id,
            plan_id,
            op_status,
            plan_status,
            json.dumps(receipt, ensure_ascii=False),
            send_error or "",
        )
        end_ts = first_send_at or time.time()
        delivery_done_at = delivery.delivery_done_at or time.time()
        last_send_at = delivery.last_send_at or first_send_at
        inbound_ts = max(
            (float(ev.received_at or ev.timestamp or 0.0) for ev in session_events),
            default=0.0,
        )
        exec_latency_ms: Optional[int] = (
            int(max(0.0, (end_ts - inbound_ts) * 1000)) if inbound_ts > 0 else None
        )
        batch_anchor = self._batch_timing_anchors.get(batch_id) or {}
        t_wait_rendered = float(batch_anchor.get("t_wait_rendered") or 0.0)
        exec_timings: Dict[str, Any] = {
            "t_received": round(inbound_ts, 3) if inbound_ts > 0 else None,
            "t_wait_rendered": round(t_wait_rendered, 3) if t_wait_rendered > 0 else None,
            "t_exec_start": round(exec_start_ts, 3),
            "t_first_send": round(first_send_at, 3) if first_send_at else None,
            "t_last_send": round(last_send_at, 3) if last_send_at else None,
            "t_delivery_done": round(delivery_done_at, 3),
            "debounce_ms": batch_anchor.get("debounce_ms"),
            "render_ms": batch_anchor.get("render_ms"),
            "think_to_exec_ms": int(max(0.0, (exec_start_ts - t_wait_rendered) * 1000)) if t_wait_rendered > 0 else None,
            "exec_to_first_send_ms": int(max(0.0, (first_send_at - exec_start_ts) * 1000)) if first_send_at else None,
            "delivery_ms": int(max(0.0, (delivery_done_at - exec_start_ts) * 1000)),
            "typing_sleep_ms": delivery.typing_sleep_ms,
            "delivery_mode": delivery.delivery_mode,
            "queued_remaining": delivery.queued_remaining,
            "ttfr_ms": exec_latency_ms,
        }
        parts_preview: List[str] = []
        if sent_messages:
            parts_preview.append(" / ".join(str(m.get("text") or "")[:45] for m in sent_messages[:3]))
        if emoji_sent is not None:
            parts_preview.append(f"[表情包:{str(emoji_sent.get('description') or emoji_sent.get('emoji_hash', '')[:8])}]")
        if sent_pics:
            parts_preview.append(f"[附图x{len(sent_pics)}]")
        for item in attachments:
            if item.sent:
                parts_preview.append(f"[{item.spec.label}x{len(item.sent)}]")
        radar_rec = await self._record_outbound_radar_turn(
            session_id=target_session_id,
            batch_id=batch_id,
            turn_key=plan_id,
            sent_messages=sent_messages,
            submitted_bubbles=len(segments),
            session_events=session_events,
        )
        await self._record_trace(
            session_id=target_session_id,
            display_name=display_name,
            stage="execute_reply",
            action="sent" if any_delivered else ("error" if send_error else "cancelled"),
            summary=(" ".join(parts_preview) if parts_preview else (send_error or "未发送")),
            detail={
                "sent_count": len(sent_messages),
                "total_bubbles": len(segments),
                "bubbles": [m.get("text", "") for m in sent_messages],
                "emoji": emoji_sent,
                "emoji_matched": emoji_matched,
                "attached_pics": sent_pics,
                **sent_attachments,
                "quoted_msg_id": receipt.get("quoted_msg_id", ""),
                "chat_anlyze": str(args.get("chat_anlyze") or staged_peek.get("chat_anlyze") or ""),
                "reply_style": str(args.get("reply_style") or staged_peek.get("reply_style") or ""),
                "stale_bypassed": stale_bypassed,
                "aborted_stale": aborted_stale,
                "anti_slop_radar": radar_rec,
                "side_effects": side_effects,
                "timings": exec_timings,
                "error": send_error or "",
            },
            batch_id=batch_id,
            plan_id=plan_id,
            grant_id=grant.grant_id,
            latency_ms=exec_latency_ms,
        )

        if send_error and not any_delivered:
            runtime.mark_batch_settled(batch_id)
            self._wait_delivery.invalidate_batch(batch_id)
            out_err_receipt = self._compact_send_receipt(receipt) if compact_wait else receipt
            return self._json_result({"ok": False, "send_receipt": out_err_receipt, "error": send_error})

        if any_delivered:
            runtime.record_reply_activity(target_session_id, delivered=True)

            if (
                ":private:" in target_session_id and "conversation_note" in args
                and not send_error and not aborted_stale and not delivery.queued_remaining
                and expected_exec_epoch == runtime.clear_epoch(target_session_id)
            ):
                self._update_conversation_note(grant.grant_id, target_session_id, args["conversation_note"])

        ack_map: Dict[str, int] = {target_session_id: expected_watermark}
        if bool(args.get("ignore_other_sessions", False)):
            for sid, seq in batch.session_watermarks.items():
                sid_str = str(sid)
                if self._session_allowed_for_grant(grant, runtime, sid_str) and not self._is_private_cross_session_blocked(
                    grant, runtime, sid_str, batch_id=batch_id
                ):
                    ack_map[sid_str] = int(seq)
        await runtime.acknowledge_sessions(ack_map)

        if aborted_stale:
            runtime.flush_session(target_session_id)

        runtime.mark_batch_settled(batch_id)
        self._wait_delivery.invalidate_batch(batch_id)

        if (not wait_after_send and any_delivered and not send_error and not aborted_stale
                and not receipt.get("aborted_cancelled") and not receipt.get("partial_sent")):
            await self._after_chat_send(
                grant, runtime, batch, target_session_id, args, tail_done if delivery.queued_remaining else None
            )

        if not wait_after_send:
            raw_wait_next = args.get("wait_next_task_seconds")
            try:
                wait_next_sec = max(0.0, min(float(0.0 if raw_wait_next is None else raw_wait_next), 280.0))
            except (TypeError, ValueError):
                wait_next_sec = 0.0
            out_receipt = self._compact_send_receipt(receipt) if compact_wait else receipt
            if wait_next_sec <= 0.0 or send_error is not None:
                return self._json_result(
                    {
                        "ok": send_error is None,
                        "send_receipt": out_receipt,
                        **({"error": send_error} if send_error else {}),
                    }
                )
            raw_max_streak = args.get("max_warm_streak")
            try:
                max_streak = max(1, min(int(10 if raw_max_streak is None else raw_max_streak), 20))
            except (TypeError, ValueError):
                max_streak = 10
            streak = self._replier_warm_streak.get(target_session_id, 0) + 1
            if streak >= max_streak:
                self._replier_warm_streak[target_session_id] = 0
                return self._json_result(
                    {
                        "ok": True,
                        "send_receipt": receipt,
                        "next_reply_task": None,
                        "streak_rotated": True,
                    }
                )
            self._replier_warm_streak[target_session_id] = streak
            next_task = await self._wait_for_reply_task(target_session_id, wait_next_sec, cancel_event)
            if next_task is not None and next_task.get("_cleared"):
                self._replier_warm_streak[target_session_id] = 0
                return self._json_result(
                    {
                        "ok": True,
                        "send_receipt": receipt,
                        "next_reply_task": None,
                        "rotate_context": True,
                        "clear_context_triggered": True,
                    }
                )
            if next_task is None:
                self._replier_warm_streak[target_session_id] = 0
            return self._json_result(
                {
                    "ok": True,
                    "send_receipt": receipt,
                    "next_reply_task": next_task,
                    "warm_streak": streak if next_task is not None else 0,
                }
            )

        next_batch = await runtime.wait_for_batch(
            grant_id=grant.grant_id,
            deadline_monotonic=deadline,
            cancel_event=cancel_event,
            session_id=wait_scope_sid,
            chat_type=wait_scope_type,
        )
        outbound_receipt = self._compact_send_receipt(receipt) if compact_wait else receipt
        wait_byte_budget = COMPACT_MAX_TEXT_BYTES
        if compact_wait:
            envelope_overhead = measure_mcp_json_bytes(
                {
                    "ok": send_error is None,
                    "send_receipt": outbound_receipt,
                    "wait_result": {},
                }
            )
            wait_byte_budget = max(2048, COMPACT_MAX_TEXT_BYTES - envelope_overhead)
        wait_payload, image_contents = await self._render_wait_outcome(
            grant=grant,
            runtime=runtime,
            batch=next_batch,
            known_prompt_version=known_ver,
            compact=compact_wait,
            scope_sid=wait_scope_sid,
            scope_type=wait_scope_type,
            max_wait_bytes=wait_byte_budget,
        )
        return self._build_content_list(
            {
                "ok": send_error is None,
                "send_receipt": outbound_receipt,
                "wait_result": wait_payload,
            },
            image_contents,
        )

    def _queue_batch_image_captions(
        self,
        *,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        batch: FocusBatch,
        raw_captions: Any,
        only_session_id: str = "",
    ) -> int:
        if not isinstance(raw_captions, dict) or not raw_captions or self._learning is None:
            return 0
        ordered_occurrences: List[Dict[str, str]] = []
        occurrences_by_sha: Dict[str, List[Dict[str, str]]] = {}
        for ev in batch.events:
            if only_session_id and ev.session_id != only_session_id:
                continue
            if not self._session_allowed_for_grant(grant, runtime, ev.session_id):
                continue
            sender_name = ev.sender_card or ev.sender_name or ev.sender_id
            for img in ev.images:
                occ = {
                    "session_id": ev.session_id,
                    "image_sha256": img.sha256 or "",
                    "sender_name": sender_name,
                    "platform_msg_id": ev.platform_msg_id,
                    "external_ref": f"chat:{ev.session_id}:{ev.platform_msg_id}:{img.index}",
                }
                ordered_occurrences.append(occ)
                if img.sha256:
                    occurrences_by_sha.setdefault(img.sha256, []).append(occ)

        resolved_items: List[Dict[str, str]] = []
        seen_refs: set[str] = set()
        for raw_key, raw_desc in raw_captions.items():
            key = str(raw_key or "").strip()
            desc = str(raw_desc or "").strip()
            if not key or not desc:
                continue
            matched_occs: List[Dict[str, str]] = []
            idx_token = key.lstrip("#").replace("图片#", "").replace("image_", "").strip()
            if idx_token.isdigit():
                idx_val = int(idx_token)
                if 0 <= idx_val < len(ordered_occurrences):
                    cand = ordered_occurrences[idx_val]
                    if cand["image_sha256"]:
                        matched_occs = [cand]
            else:
                cand_list = occurrences_by_sha.get(key)
                if cand_list is None and len(key) >= 8:
                    prefix_hits = [sha_c for sha_c in occurrences_by_sha if sha_c.startswith(key)]
                    if len(prefix_hits) == 1:
                        cand_list = occurrences_by_sha[prefix_hits[0]]
                if cand_list:
                    # Only bind bare-hash keys when unambiguous across chats/senders.
                    unique_owners = {(c["session_id"], c["platform_msg_id"], c["sender_name"]) for c in cand_list}
                    if len(unique_owners) == 1:
                        matched_occs = [cand_list[0]]
                    else:
                        logger.warning(
                            "跳过跨消息/跨会话歧义的内联图片描述键 %r（共匹配 %d 处出现，请改用图片序号键）",
                            key,
                            len(cand_list),
                        )
            for occ in matched_occs:
                ref_key = occ["external_ref"]
                if ref_key in seen_refs:
                    continue
                seen_refs.add(ref_key)
                resolved_items.append({**occ, "description": desc})

        if not resolved_items:
            return 0

        def _on_inline_captions_done(done_task: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.warning("前台内联图片描述异步任务异常: %s", exc)

        task = asyncio.create_task(
            self._learning.submit_inline_image_captions(occurrences=resolved_items),
            name="learning.inline_image_captions",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(_on_inline_captions_done)
        return len(resolved_items)

    async def _handle_stage_batch_notes(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送权限 (allow_send=false)。"})
        batch_id = str(args.get("batch_id") or "").strip()
        if not batch_id:
            return self._json_result({"ok": False, "error": "batch_id 不能为空。"})
        batch = runtime.get_batch(batch_id)
        if batch is None:
            return self._json_result({"ok": False, "error": "batch_id 无效或已过期。"})
        requested_sid = str(args.get("session_id") or "").strip()
        if requested_sid:
            if requested_sid not in batch.session_watermarks:
                return self._json_result({"ok": False, "error": f"会话 {requested_sid!r} 不在当前批次 {batch_id!r} 范围内。"})
            if not self._session_allowed_for_grant(grant, runtime, requested_sid):
                return self._json_result({"ok": False, "error": f"会话 {requested_sid!r} 不在当前授权允许范围内。"})
        else:
            for sid in batch.session_watermarks:
                if not self._session_allowed_for_grant(grant, runtime, sid):
                    return self._json_result({"ok": False, "error": f"会话 {sid!r} 不在当前授权允许范围内。"})
        chat_anlyze = str(args.get("chat_anlyze") or "").strip()
        reply_style = str(args.get("reply_style") or "").strip()
        staged_target_msg_id = str(args.get("target_msg_id") or "").strip()
        if chat_anlyze or reply_style or staged_target_msg_id:
            if len(self._staged_batch_notes) >= 128:
                self._staged_batch_notes.pop(next(iter(self._staged_batch_notes)), None)
            existing = self._staged_batch_notes.setdefault(batch_id, {})
            if chat_anlyze:
                existing["chat_anlyze"] = chat_anlyze
            if reply_style:
                existing["reply_style"] = reply_style
            if staged_target_msg_id:
                existing["target_msg_id"] = staged_target_msg_id
        queued = self._queue_batch_image_captions(
            grant=grant,
            runtime=runtime,
            batch=batch,
            raw_captions=args.get("image_captions"),
            only_session_id=requested_sid,
        )
        trace_sid = requested_sid or (
            next(iter(batch.session_watermarks)) if batch.session_watermarks else ""
        )
        if trace_sid:
            await self._record_trace(
                session_id=trace_sid,
                display_name=batch.session_names.get(trace_sid, trace_sid),
                stage="stage_batch_notes",
                action=reply_style or "analyze",
                summary=chat_anlyze[:180] or f"暂存批注 ({reply_style or 'analyze'})",
                detail={
                    "chat_anlyze": chat_anlyze,
                    "reply_style": reply_style,
                    "target_msg_id": staged_target_msg_id,
                    "queued_captions": queued,
                },
                batch_id=batch_id,
                grant_id=grant.grant_id,
            )
        return self._json_result({"ok": True, "queued_captions": queued})

    def _prune_reply_handoff_state(self, channel: str) -> None:
        now_mono = time.monotonic()
        waiters = self._reply_waiters.get(channel)
        if waiters:
            alive = [w for w in waiters if not w.future.done() and w.deadline_mono > now_mono]
            if alive:
                self._reply_waiters[channel] = alive
            else:
                self._reply_waiters.pop(channel, None)
        pending = self._pending_reply_tasks.get(channel)
        if pending:
            fresh = [(exp, item) for exp, item in pending if exp > now_mono]
            if fresh:
                self._pending_reply_tasks[channel] = fresh[-8:]
            else:
                self._pending_reply_tasks.pop(channel, None)

    def has_warm_replier(self, channel: str, *, min_remaining_seconds: float = 35.0) -> bool:
        cleaned = channel.strip()
        if not cleaned:
            return False
        self._prune_reply_handoff_state(cleaned)
        now_mono = time.monotonic()
        for waiter in self._reply_waiters.get(cleaned, ()):
            if not waiter.future.done() and (waiter.deadline_mono - now_mono) >= min_remaining_seconds:
                return True
        return False

    def _deliver_or_enqueue_reply_task(self, channel: str, task_payload: Dict[str, Any]) -> bool:
        cleaned = channel.strip()
        self._prune_reply_handoff_state(cleaned)
        waiters = self._reply_waiters.get(cleaned) or []
        while waiters:
            waiter = waiters.pop(0)
            if not waiter.future.done():
                waiter.future.set_result(task_payload)
                if not waiters:
                    self._reply_waiters.pop(cleaned, None)
                return True
        self._reply_waiters.pop(cleaned, None)
        queue = self._pending_reply_tasks.setdefault(cleaned, [])
        queue.append((time.monotonic() + 180.0, task_payload))
        if len(queue) > 8:
            del queue[:-8]
        return False

    async def _wait_for_reply_task(
        self,
        channel: str,
        timeout_seconds: float,
        cancel_event: asyncio.Event,
    ) -> Optional[Dict[str, Any]]:
        cleaned = channel.strip()
        self._prune_reply_handoff_state(cleaned)
        pending = self._pending_reply_tasks.get(cleaned)
        if pending:
            _exp, task_payload = pending.pop(0)
            if not pending:
                self._pending_reply_tasks.pop(cleaned, None)
            return task_payload
        bounded = max(0.1, min(float(timeout_seconds), 280.0))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        waiter = _WarmReplierWaiter(channel=cleaned, deadline_mono=time.monotonic() + bounded, future=fut)
        self._reply_waiters.setdefault(cleaned, []).append(waiter)
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                [fut, cancel_task],
                timeout=bounded,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if fut in done and not fut.cancelled():
                return fut.result()
            return None
        finally:
            if not fut.done():
                fut.cancel()
            if not cancel_task.done():
                cancel_task.cancel()
                await asyncio.gather(cancel_task, return_exceptions=True)
            self._prune_reply_handoff_state(cleaned)

    async def _handle_dispatch_reply_task(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送权限 (allow_send=false)。"})
        batch_id = str(args.get("batch_id") or "").strip()
        if not batch_id:
            return self._json_result({"ok": False, "error": "batch_id 不能为空。"})
        batch = runtime.get_batch(batch_id)
        if batch is None:
            return self._json_result({"ok": False, "error": "batch_id 无效或已过期，请重新 wait_events。"})

        requested_sid = str(args.get("session_id") or "").strip()
        if not requested_sid:
            if len(batch.session_watermarks) == 1:
                target_sid = next(iter(batch.session_watermarks))
            else:
                return self._json_result({"ok": False, "error": "多会话批次必须指定 session_id。"})
        else:
            target_sid = requested_sid
            if target_sid not in batch.session_watermarks:
                return self._json_result(
                    {"ok": False, "error": f"会话 {target_sid!r} 不在当前批次 {batch_id!r} 的事件范围内。"}
                )
        if not self._session_allowed_for_grant(grant, runtime, target_sid):
            return self._json_result({"ok": False, "error": f"会话 {target_sid!r} 不在当前授权允许范围内。"})
        if batch.session_clear_epochs.get(target_sid, 0) != runtime.clear_epoch(target_sid):
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话刚刚执行了 /clear 清理上下文，当前批次已作废。",
                }
            )

        side_effects = await self._execute_side_effects(grant, runtime, args, batch=batch)
        queued_caps = self._queue_batch_image_captions(
            grant=grant,
            runtime=runtime,
            batch=batch,
            raw_captions=args.get("image_captions"),
            only_session_id=target_sid,
        )
        if queued_caps > 0:
            side_effects["image_captions_queued"] = queued_caps

        _, chat_type, _ = parse_session_id(target_sid)
        session_events = [
            ev for ev in batch.events if ev.session_id == target_sid and not ev.is_self and not ev.is_notify
        ]
        session_msg_events = [ev for ev in session_events if ev.event_kind == "message" and ev.platform_msg_id]
        target_msg_id = str(args.get("target_msg_id") or "").strip()
        if not target_msg_id and chat_type == "private" and session_msg_events:
            target_msg_id = session_msg_events[-1].platform_msg_id
        reply_style = str(args.get("reply_style") or "正常回复").strip() or "正常回复"
        chat_anlyze = str(args.get("chat_anlyze") or "").strip()

        if len(self._staged_batch_notes) >= 128:
            self._staged_batch_notes.pop(next(iter(self._staged_batch_notes)), None)
        staged = self._staged_batch_notes.setdefault(batch_id, {})
        if chat_anlyze:
            staged["chat_anlyze"] = chat_anlyze
        if reply_style:
            staged["reply_style"] = reply_style
        if target_msg_id:
            staged["target_msg_id"] = target_msg_id

        last_msg_id = next(
            (
                ev.platform_msg_id
                for ev in reversed(batch.events)
                if ev.session_id == target_sid and ev.event_kind == "message" and not ev.is_notify and ev.platform_msg_id
            ),
            "",
        )
        batch_msg_ids = {
            ev.platform_msg_id
            for ev in batch.events
            if ev.session_id == target_sid and ev.event_kind == "message" and ev.platform_msg_id
        }
        recent_lines = await asyncio.to_thread(
            self._fetch_recent_dialogue_lines_sync,
            target_sid,
            last_msg_id,
            batch_msg_ids,
            8,
        )
        raw_qg = await asyncio.to_thread(
            self._compute_quote_guidance_sync,
            target_sid,
            chat_type == "group",
            target_msg_id,
        )
        cfg = self._config_manager.config
        compact_events: List[str] = []
        for ev in batch.events:
            if ev.session_id != target_sid:
                continue
            sender = ev.sender_card or ev.sender_name or ev.sender_id
            prefix = f"[msg_id={ev.platform_msg_id}] " if (not ev.is_notify and ev.platform_msg_id) else ""
            at_tag = "[@你] " if ev.is_at_bot else ""
            ev_txt = (ev.plain_text or "").strip().replace("\n", " ")
            if len(ev_txt) > 220:
                ev_txt = ev_txt[:217] + "..."
            compact_events.append(f"{prefix}{at_tag}{sender}: {ev_txt}")

        expr_list: List[str] = []
        if not self._is_lightweight_private_chat(cfg, target_sid):
            ctx_text = " ".join((ev.pure_text or ev.plain_text).strip() for ev in session_events[-5:] if (ev.pure_text or ev.plain_text).strip())
            raw_exprs = await self._select_expressions_for_reply(target_sid, ctx_text, cfg.learning.expression_plan_limit)
            expr_list = [
                f"{item['situation']} -> {item['style']}"
                for item in raw_exprs
                if item.get("situation") and item.get("style")
            ]

        batch_clear_epoch = batch.session_clear_epochs.get(target_sid, 0)
        if batch_clear_epoch != runtime.clear_epoch(target_sid):
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话已执行 /clear 清理上下文，当前批次已作废。",
                }
            )

        task_payload: Dict[str, Any] = {
            "batch_id": batch_id,
            "session_id": target_sid,
            "display_name": batch.session_names.get(target_sid, target_sid),
            "chat_type": chat_type,
            "target_msg_id": target_msg_id,
            "reply_style": reply_style,
            "chat_anlyze": chat_anlyze,
            "recent_dialogue": recent_lines,
            "new_events": compact_events,
            "quote_recommended": bool(raw_qg.get("recommended", False)),
            "clear_epoch": batch_clear_epoch,
        }
        if expr_list:
            task_payload["expression_candidates"] = expr_list
        for opt_key in ("emoji_emotion", "emoji_content", "context_emoji", "attach_pics", "mention_user_ids"):
            val = args.get(opt_key)
            if val:
                task_payload[opt_key] = val

        delivered_warm = self._deliver_or_enqueue_reply_task(target_sid, task_payload)
        expect_warm = bool(args.get("expect_warm", False))
        if expect_warm and not delivered_warm:
            if len(self._cold_wake_notices) >= 64:
                self._cold_wake_notices.pop(next(iter(self._cold_wake_notices)), None)
            self._cold_wake_notices[(grant.grant_id, batch_id)] = {
                "status": "replier_cold_wake_needed",
                "batch_id": batch_id,
                "session_id": target_sid,
                "hint": "Replier 热挂起刚刚到期休眠，任务已入队；请发送简短 send_message 唤醒 Replier 调用 wait_reply_task，随后继续调用 wait_events(after_batch_id=...)。",
            }
            runtime.mark_batch_settled(batch_id)

        await self._record_trace(
            session_id=target_sid,
            display_name=task_payload["display_name"],
            stage="dispatch_reply_task",
            action="warm_push" if delivered_warm else "queued_cold",
            summary=f"派发回复 ({reply_style}, {'热直达' if delivered_warm else '冷入队'}): {chat_anlyze[:140] or '常规对话'}",
            detail={
                "reply_style": reply_style,
                "target_msg_id": target_msg_id,
                "delivered_to_warm_replier": delivered_warm,
                "side_effects": side_effects,
            },
            batch_id=batch_id,
            grant_id=grant.grant_id,
        )
        if batch_clear_epoch != runtime.clear_epoch(target_sid):
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话已执行 /clear 清理上下文，当前批次已作废。",
                }
            )
        return self._json_result(
            {
                "ok": True,
                "batch_id": batch_id,
                "session_id": target_sid,
                "delivered_to_warm_replier": delivered_warm,
                "side_effects": side_effects,
            }
        )

    async def _handle_wait_reply_task(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        cancel_event: asyncio.Event,
    ) -> List[types.TextContent | types.ImageContent]:
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return self._json_result({"ok": False, "error": "session_id 不能为空。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 组允许范围内。"})
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=str(args.get("batch_id") or "")):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：混合授权拉取私聊回复任务必须持有私聊专属 Grant 或传入包含该私聊的有效 batch_id。",
                }
            )
        raw_timeout = args.get("timeout_seconds")
        try:
            timeout = max(1.0, min(float(240.0 if raw_timeout is None else raw_timeout), 280.0))
        except (TypeError, ValueError):
            timeout = 240.0
        task_payload = await self._wait_for_reply_task(session_id, timeout, cancel_event)
        if task_payload is not None and (
            task_payload.get("_cleared")
            or int(task_payload.get("clear_epoch", runtime.clear_epoch(session_id))) != runtime.clear_epoch(session_id)
        ):
            self._replier_warm_streak[session_id] = 0
            return self._json_result(
                {
                    "ok": True,
                    "status": "idle",
                    "session_id": session_id,
                    "reply_task": None,
                    "rotate_context": True,
                    "clear_context_triggered": True,
                }
            )
        if task_payload is None:
            self._replier_warm_streak[session_id] = 0
            return self._json_result({"ok": True, "status": "idle", "session_id": session_id, "reply_task": None})
        return self._json_result({"ok": True, "status": "task", "session_id": session_id, "reply_task": task_payload})

    def _is_private_cross_session_blocked(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        session_id: str,
        *,
        batch_id: str = "",
    ) -> bool:
        try:
            _, chat_type, _ = parse_session_id(session_id)
        except ValueError:
            return True
        if chat_type != "private":
            return False
        allowed_sids = parse_grant_allowed_sids(grant)
        if allowed_sids == frozenset({session_id}):
            return False
        if (grant.allowed_chat_type or "").strip().lower() == "private" and len(allowed_sids) == 0:
            # Private-only grant cannot be held by a group channel agent; if only 1 private target or dedicated private channel
            has_group_rule = any(r.chat_type in ("group", "*") for r in runtime.config.targets)
            if not has_group_rule:
                return False
        allowed = runtime.allowed_private_context_session_ids(batch_id=batch_id)
        return session_id not in allowed

    async def _handle_get_recent_messages(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return self._json_result({"ok": False, "error": "session_id 不能为空。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
        try:
            _, chat_type, _ = parse_session_id(session_id)
        except ValueError:
            chat_type = "group"
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：访问私聊历史消息必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。",
                }
            )
        timing = self._config_manager.config.reply_timing
        default_limit = timing.max_private_context_size if chat_type == "private" else timing.max_context_size
        limit = max(1, min(int(args.get("limit") or default_limit), 200))
        before_msg_id = str(args.get("before_msg_id") or "").strip()
        keyword = str(args.get("keyword") or "").strip()
        raw_since = args.get("since_hours")
        since_hours: Optional[float] = None
        if raw_since is not None and str(raw_since).strip() != "":
            try:
                since_hours = max(0.1, min(float(raw_since), 720.0))
            except (TypeError, ValueError):
                since_hours = None
        data = await asyncio.to_thread(
            self._query_recent_messages_sync,
            session_id,
            limit,
            before_msg_id,
            keyword=keyword,
            since_hours=since_hours,
        )
        return self._json_result(data)

    def _forward_belongs_to_session_sync(self, session_id: str, forward_id: str) -> bool:
        with self._db.session(auto_commit=False) as session:
            clear_id = self._latest_clear_marker_id_sync(session, session_id)
            stmt = select(MessageRecord).where(
                MessageRecord.session_id == session_id,
                MessageRecord.recalled == False,  # noqa: E712
                MessageRecord.is_command == False,  # noqa: E712
            )
            if clear_id is not None:
                stmt = stmt.where(MessageRecord.id > clear_id)  # type: ignore[operator]
            stmt = stmt.order_by(MessageRecord.id.desc()).limit(2000)  # type: ignore[union-attr]
            for rec in session.exec(stmt).all():
                raw_segs = rec.segments_json or "[]"
                try:
                    segs = json.loads(raw_segs)
                except ValueError:
                    segs = []
                if not isinstance(segs, list):
                    segs = []
                has_forward_seg = any(
                    isinstance(seg, dict) and seg.get("type") in ("forward", "node") for seg in segs
                )
                if rec.platform_msg_id == forward_id and has_forward_seg:
                    return True
                for seg in segs:
                    if not isinstance(seg, dict) or seg.get("type") not in ("forward", "node"):
                        continue
                    data = seg.get("data") or {}
                    if isinstance(data, dict) and str(data.get("id") or "").strip() == forward_id:
                        return True
        return False

    async def _handle_read_forward(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        session_id = str(args.get("session_id") or "").strip()
        forward_id = str(args.get("forward_id") or "").strip()
        if not session_id or not forward_id:
            return self._json_result({"ok": False, "error": "session_id 与 forward_id 均为必填项。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：展开私聊合并转发必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。",
                }
            )
        cur_epoch = runtime.clear_epoch(session_id)
        belongs = self._verified_nested_forwards.get((session_id, forward_id)) == cur_epoch
        if not belongs:
            belongs = await asyncio.to_thread(self._forward_belongs_to_session_sync, session_id, forward_id)
        if not belongs:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "forward_not_in_session",
                    "error": f"未在会话 {session_id!r} 当前可见历史中找到转发消息 {forward_id!r}，禁止跨会话或伪造 ID 展开。",
                }
            )
        limit = max(1, min(int(args.get("limit") or 50), 80))
        try:
            result = await self._onebot.get_forward_messages(forward_id, max_nodes=limit, max_chars=12000)
        except OneBotError as exc:
            return self._json_result({"ok": False, "error": str(exc)})
        if cur_epoch != runtime.clear_epoch(session_id):
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "当前会话已执行 /clear 清理上下文，已丢弃清理前展开的合并转发内容。",
                }
            )
        result_out = dict(result)
        nested_ids = result_out.pop("nested_forward_ids", None) or []
        for child_fid in nested_ids:
            cleaned_fid = str(child_fid or "").strip()
            if not cleaned_fid:
                continue
            if len(self._verified_nested_forwards) >= 512:
                self._verified_nested_forwards.pop(next(iter(self._verified_nested_forwards)), None)
            self._verified_nested_forwards[(session_id, cleaned_fid)] = cur_epoch
        return self._json_result({"ok": True, "session_id": session_id, **result_out})

    async def _handle_search_memory(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._memory is None:
            return self._json_result({"ok": False, "error": "长期记忆服务未挂载。"})
        mem_cfg = self._config_manager.config.memory
        if not mem_cfg.enable_memory_query_tool:
            return self._json_result({"ok": False, "error": "已在设置中关闭记忆检索工具 (enable_memory_query_tool=false)。"})
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return self._json_result({"ok": False, "error": "安全策略：调用 search_memory 必须显式传入当前会话 session_id，禁止全库裸搜。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：检索私聊专属记忆必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。",
                }
            )
        req_limit = args.get("limit")
        res = await self._memory.search_memory(
            str(args.get("query") or ""),
            session_id=session_id,
            mode=str(args.get("mode") or "search"),
            limit=int(req_limit) if req_limit is not None else mem_cfg.memory_query_default_limit,
            person_id=str(args.get("person_id") or ""),
            time_start=str(args.get("time_start") or ""),
            time_end=str(args.get("time_end") or ""),
        )
        if isinstance(res, dict) and isinstance(res.get("hits"), list):
            slim_hits: List[Dict[str, Any]] = []
            for h in res["hits"]:
                if not isinstance(h, dict):
                    continue
                item: Dict[str, Any] = {"text": h.get("text", "")}
                if h.get("score") is not None:
                    item["score"] = round(float(h["score"]), 4)
                if h.get("session_id"):
                    item["session_id"] = h["session_id"]
                if h.get("timestamp") is not None:
                    item["timestamp"] = h["timestamp"]
                slim_hits.append(item)
            res = {**res, "hits": slim_hits}
        return self._json_result(res)

    async def _handle_search_person_profile(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._memory is None:
            return self._json_result({"ok": False, "error": "长期记忆服务未挂载。"})
        mem_cfg = self._config_manager.config.memory
        if not (mem_cfg.person_profile_enabled and mem_cfg.enable_person_profile_query_tool):
            return self._json_result({"ok": False, "error": "已在设置中关闭人物画像查询。"})
        session_id = str(args.get("session_id") or "").strip()
        if session_id and not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
        res = await self._memory.get_person_profile(
            str(args.get("person_query") or ""),
            session_id=session_id,
        )
        return self._json_result(res)

    async def _handle_search_image_memory(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._memory is None:
            return self._json_result({"ok": False, "error": "长期记忆服务未挂载。"})
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return self._json_result({"ok": False, "error": "安全策略：调用 search_image_memory 必须显式传入当前会话 session_id。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：检索私聊图片记忆必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。",
                }
            )
        res = await self._memory.search_image_memory(
            query=str(args.get("query") or ""),
            session_id=session_id,
            image_sha256=str(args.get("image_sha256") or ""),
            limit=int(args.get("limit") or 5),
        )
        return self._json_result(res)

    async def _handle_save_memory(
        self,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        _ = runtime, args
        return self._json_result(
            {
                "ok": False,
                "error_type": "permission_denied",
                "error": "安全策略：前台聊天工具已下线直接写入长期记忆或人物事实 (save_memory)，仅允许后台学习流水线提取入库。",
            }
        )

    async def _handle_search_emoji(self, args: Dict[str, Any]) -> List[types.TextContent | types.ImageContent]:
        if self._emoji is None:
            return self._json_result({"ok": False, "error": "表情包模块未挂载。"})
        res = await self._emoji.search_emoji(
            str(args.get("query") or ""),
            emotion=str(args.get("emotion") or ""),
            content=str(args.get("content") or ""),
            limit=int(args.get("limit") or 5),
        )
        return self._json_result(res)

    async def _handle_send_emoji(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._emoji is None:
            return self._json_result({"ok": False, "error": "表情包模块未挂载。"})
        if not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送权限 (allow_send=false)。"})
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return self._json_result({"ok": False, "error": "session_id 为必填项。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：向私聊发送表情必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。",
                }
            )

        emoji_hash = str(args.get("emoji_hash") or "").strip()
        emotion = str(args.get("emotion") or "").strip()
        content = str(args.get("content") or "").strip()
        ctx_emoji = args.get("context_emoji") if isinstance(args.get("context_emoji"), dict) else None

        raw_bytes: Optional[bytes] = None
        desc = ""
        if ctx_emoji is not None:
            ctx_msg_id = str(ctx_emoji.get("msg_id") or "").strip()
            ctx_idx = int(ctx_emoji.get("index", 0) or 0)
            raw_bytes, ctx_sha, desc = await self._resolve_context_media_bytes(
                session_id,
                ctx_msg_id,
                ctx_idx,
                want_emoji=True,
                batch=None,
            )
            emoji_hash = ctx_sha or f"ctx:{ctx_msg_id}:{ctx_idx}"
            if not raw_bytes:
                return self._json_result({"ok": False, "error": f"上下文消息 {ctx_msg_id!r} 中找不到第 {ctx_idx} 张表情包。"})
        else:
            if not emoji_hash and (emotion or content):
                matched = await self._emoji.match_emoji(emotion=emotion, content=content)
                if matched:
                    emoji_hash = str(matched.get("emoji_hash") or "")
                else:
                    return self._json_result(
                        {
                            "ok": False,
                            "matched": False,
                            "error": "表情包库中暂无与该情绪/画面匹配度足够的已注册表情包，已跳过发送。",
                        }
                    )
            if not emoji_hash:
                return self._json_result({"ok": False, "error": "请提供 emoji_hash、emotion/content 或 context_emoji 之一。"})
            loaded = await asyncio.to_thread(
                self._emoji.load_emoji_bytes_sync,
                emoji_hash,
                require_registered=True,
            )
            if loaded is None:
                return self._json_result({"ok": False, "error": f"表情包 {emoji_hash!r} 不存在、未启用或文件丢失。"})
            rec, raw_bytes = loaded
            desc = rec.description

        platform, chat_type, target_id = parse_session_id(session_id)
        try:
            res = await self._onebot.send_message(
                chat_type=chat_type,
                target_id=target_id,
                image_bytes=raw_bytes,
                is_emoji=True,
            )
        except OneBotError as exc:
            return self._json_result({"ok": False, "error": str(exc)})
        if ctx_emoji is None:
            await asyncio.to_thread(self._emoji.record_emoji_sent_sync, emoji_hash)
        msg_id = str(res.get("message_id") or "")
        await self._focus_manager.record_self_message(
            session_id=session_id,
            platform=platform,
            chat_type=chat_type,
            target_id=target_id,
            display_name=session_id,
            account_id=self._onebot.bot_qq,
            platform_msg_id=msg_id,
            text=f"[表情包: {desc or emoji_hash[:8]}]",
            segments=res.get("segments", []),
        )
        return self._json_result(
            {
                "ok": True,
                "session_id": session_id,
                "emoji_hash": emoji_hash,
                "message_id": msg_id,
                "description": desc,
            }
        )

    def _resolve_session_display_name_sync(self, session_id: str) -> str:
        with self._db.session() as session:
            chat_rec = session.get(ChatSessionRecord, session_id)
            if chat_rec is not None and chat_rec.display_name.strip():
                return chat_rec.display_name.strip()
        return session_id

    async def _handle_send_voice(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        *,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> List[types.TextContent | types.ImageContent]:
        if cancel_event is not None and cancel_event.is_set():
            return self._json_result({"ok": False, "cancelled": True, "error": "请求已取消。"})
        if self._voice_tts is None:
            return self._json_result({"ok": False, "error": "语音合成模块未挂载。"})
        if not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送权限 (allow_send=false)。"})
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return self._json_result({"ok": False, "error": "session_id 为必填项。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        raw_settle = args.get("settle_batch", True)
        if isinstance(raw_settle, bool):
            settle_batch = raw_settle
        elif isinstance(raw_settle, str):
            settle_batch = raw_settle.strip().lower() not in ("false", "0", "no", "off", "")
        else:
            settle_batch = bool(raw_settle)
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：向私聊发送语音必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。",
                }
            )

        raw_text = str(args.get("text") or "").strip()
        raw_tone = str(args.get("tone") or "").strip()
        raw_intensity = str(args.get("intensity") or "normal").strip()
        raw_scene = str(args.get("scene") or "").strip()
        raw_heat = str(args.get("heat") or "").strip()
        req_lang = str(args.get("lang") or "").strip().lower()
        raw_subtitle = str(args.get("subtitle_text") or "").strip()
        req_voice = str(args.get("voice") or "").strip()
        req_model = str(args.get("model") or "").strip()
        tts_cfg = self._config_manager.config.voice.tts
        if (req_voice or req_model) and not tts_cfg.allow_agent_voice_switch:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "permission_denied",
                    "error": "当前未允许主脑临时切换音色 (allow_agent_voice_switch=false)，由 WebUI 统一控制默认音色。",
                }
            )
        if req_voice:
            try:
                req_voice = validate_voice_id(req_voice)
            except VoiceTtsError as exc:
                return self._json_result({"ok": False, "error_type": exc.error_type, "error": str(exc)})
        if req_model and req_model not in GPT_SOVITS_MODEL_IDS:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "invalid_model",
                    "error": f"不支持的本地推理档位 {req_model!r}，可选：{', '.join(GPT_SOVITS_MODEL_IDS)}。",
                }
            )
        if req_lang and req_lang not in TTS_TEXT_LANGS:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "invalid_lang",
                    "error": f"不支持的语音语种 {req_lang!r}，可选：{', '.join(TTS_TEXT_LANGS)}。",
                }
            )
        if not raw_text and not args.get("clips"):
            return self._json_result({"ok": False, "error_type": "empty_text", "error": "语音台词 text 或 clips 不能为空。"})

        raw_clips_arg = args.get("clips")
        validated_clips: List[VoiceClipSpec] = []
        if raw_clips_arg is not None:
            if not isinstance(raw_clips_arg, list) or not raw_clips_arg or len(raw_clips_arg) > 6:
                return self._json_result(
                    {"ok": False, "error_type": "invalid_clips", "error": "clips 必须为包含 1~6 条语音对象的数组。"}
                )
            pp_cfg = self._config_manager.config.post_process
            for c_idx, c_item in enumerate(raw_clips_arg):
                if not isinstance(c_item, dict):
                    return self._json_result(
                        {"ok": False, "error_type": "invalid_clips", "error": f"clips[{c_idx}] 必须是对象。"}
                    )
                c_text = str(c_item.get("text") or "").strip()
                c_tone = str(c_item.get("tone") or raw_tone).strip()
                c_intensity = str(c_item.get("intensity") or raw_intensity or "normal").strip()
                c_scene = str(c_item.get("scene") or raw_scene).strip()
                c_heat = str(c_item.get("heat") or raw_heat).strip()
                c_lang = str(c_item.get("lang") or req_lang).strip().lower()
                c_sub = str(c_item.get("subtitle_text") or "").strip()
                if not c_text:
                    return self._json_result(
                        {"ok": False, "error_type": "empty_text", "error": f"clips[{c_idx}].text 不能为空。"}
                    )
                if not c_tone:
                    return self._json_result(
                        {
                            "ok": False,
                            "error_type": "invalid_tone",
                            "error": f"clips[{c_idx}] 缺少必填参数 tone，可选：{', '.join(TTS_TONES)}。",
                        }
                    )
                if c_lang and c_lang not in TTS_TEXT_LANGS:
                    return self._json_result(
                        {
                            "ok": False,
                            "error_type": "invalid_lang",
                            "error": f"clips[{c_idx}] 不支持的语音语种 {c_lang!r}，可选：{', '.join(TTS_TEXT_LANGS)}。",
                        }
                    )
                try:
                    self._enforce_outbound_dlp(c_text, c_sub, c_tone, c_scene, req_model)
                except SensitiveLeakError as exc:
                    return self._json_result({"ok": False, "error_type": "sensitive_leak", "error": str(exc)})
                try:
                    c_cleaned = guard_reply_text(
                        c_text,
                        enable_gemini_guard=pp_cfg.enable_gemini_guard,
                        enable_draft_guard=pp_cfg.enable_draft_guard,
                    ).strip()
                    c_cleaned_sub = (
                        guard_reply_text(
                            c_sub,
                            enable_gemini_guard=pp_cfg.enable_gemini_guard,
                            enable_draft_guard=pp_cfg.enable_draft_guard,
                        ).strip()
                        if c_sub
                        else ""
                    )
                except DraftLeakError as exc:
                    return self._json_result({"ok": False, "error_type": "draft_leak", "error": str(exc)})
                if not c_cleaned:
                    return self._json_result(
                        {"ok": False, "error_type": "empty_text", "error": f"clips[{c_idx}] 清理后台词为空。"}
                    )
                if c_cleaned_sub and len(c_cleaned_sub) > 500:
                    return self._json_result(
                        {
                            "ok": False,
                            "error_type": "subtitle_too_long",
                            "error": f"clips[{c_idx}] 配套中文字幕长度 ({len(c_cleaned_sub)} 字) 超出上限 500 字。",
                        }
                    )
                try:
                    self._enforce_outbound_dlp(c_cleaned, c_cleaned_sub)
                except SensitiveLeakError as exc:
                    return self._json_result({"ok": False, "error_type": "sensitive_leak", "error": str(exc)})
                validated_clips.append(
                    VoiceClipSpec(
                        text=c_cleaned,
                        tone=c_tone,
                        intensity=c_intensity,
                        scene=c_scene,
                        heat=c_heat,
                        lang=c_lang,
                        subtitle_text=c_cleaned_sub,
                        voice=req_voice,
                        model=req_model,
                    )
                )
            first_clip = validated_clips[0]
            raw_text = first_clip.text
            raw_tone = first_clip.tone
            raw_intensity = first_clip.intensity
            raw_scene = first_clip.scene
            raw_heat = first_clip.heat
            req_lang = first_clip.lang
            raw_subtitle = first_clip.subtitle_text
        if not raw_text:
            return self._json_result({"ok": False, "error_type": "empty_text", "error": "语音台词 text 不能为空。"})
        if not raw_tone:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "invalid_tone",
                    "error": f"缺少必填参数 tone，请按本句说话动作选择：{', '.join(TTS_TONES)}。",
                }
            )

        try:
            self._enforce_outbound_dlp(raw_text, raw_subtitle, raw_tone, raw_scene, req_model)
        except SensitiveLeakError as exc:
            return self._json_result({"ok": False, "error_type": "sensitive_leak", "error": str(exc)})

        pp = self._config_manager.config.post_process
        try:
            cleaned_text = guard_reply_text(
                raw_text,
                enable_gemini_guard=pp.enable_gemini_guard,
                enable_draft_guard=pp.enable_draft_guard,
            ).strip()
            cleaned_subtitle = (
                guard_reply_text(
                    raw_subtitle,
                    enable_gemini_guard=pp.enable_gemini_guard,
                    enable_draft_guard=pp.enable_draft_guard,
                ).strip()
                if raw_subtitle
                else ""
            )
        except DraftLeakError as exc:
            return self._json_result({"ok": False, "error_type": "draft_leak", "error": str(exc)})
        if not cleaned_text:
            return self._json_result({"ok": False, "error_type": "empty_text", "error": "清理后的语音台词为空。"})
        if cleaned_subtitle and len(cleaned_subtitle) > 500:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "subtitle_too_long",
                    "error": f"配套中文字幕长度 ({len(cleaned_subtitle)} 字) 超出上限 500 字，请精简。",
                }
            )
        try:
            self._enforce_outbound_dlp(cleaned_text, cleaned_subtitle)
        except SensitiveLeakError as exc:
            return self._json_result({"ok": False, "error_type": "sensitive_leak", "error": str(exc)})

        try:
            platform, chat_type, target_id = parse_session_id(session_id)
        except ValueError as exc:
            return self._json_result({"ok": False, "error": str(exc)})

        pre_epoch = runtime.clear_epoch(session_id)
        b_obj = runtime.get_batch(batch_id_hint) if batch_id_hint else None
        if batch_id_hint and b_obj is None and runtime.is_batch_cleared(batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话刚刚执行了 /clear 清理上下文，已取消语音发送。",
                }
            )
        if batch_id_hint and runtime.is_batch_settled(batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "already_settled": True,
                    "batch_settled": True,
                    "error": f"批次 {batch_id_hint} 已结算，已拦截重复语音外发。",
                }
            )
        display_name = b_obj.session_names.get(session_id, "") if b_obj is not None else ""
        if b_obj is not None and b_obj.session_clear_epochs.get(session_id, pre_epoch) != pre_epoch:
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "目标会话刚刚执行了 /clear 清理上下文，已取消语音发送。",
                }
            )
        if not display_name or display_name == session_id:
            display_name = await asyncio.to_thread(self._resolve_session_display_name_sync, session_id)

        batch_settled = False
        audio_path = ""
        route_plan = None
        async with self._voice_tts.session_lock(session_id):
            if batch_id_hint and runtime.is_batch_settled(batch_id_hint):
                return self._json_result(
                    {
                        "ok": False,
                        "already_settled": True,
                        "batch_settled": True,
                        "error": f"批次 {batch_id_hint} 已结算，已拦截重复语音外发。",
                    }
                )
            eff_voice_for_cat = req_voice or tts_cfg.voice.strip()
            if self._voice_tts.router.get_catalog(eff_voice_for_cat) is None and tts_cfg.base_url.strip():
                await self._voice_tts.fetch_server_health()
            try:
                route_plan = self._voice_tts.plan_route(
                    session_id=session_id,
                    text=cleaned_text,
                    tone=raw_tone,
                    intensity=raw_intensity,
                    scene=raw_scene,
                    heat=raw_heat,
                    voice=req_voice,
                )
            except TtsRoutingError as exc:
                return self._json_result({"ok": False, "error_type": exc.error_type, "error": str(exc)})

            allowed, deny_reason, deny_meta = self._voice_tts.reserve_send_slot(session_id)
            if not allowed:
                return self._json_result(
                    {
                        "ok": False,
                        "fallback_to_text": True,
                        "error": deny_reason,
                        **deny_meta,
                    }
                )
            slot_committed = False
            route_summary = f"{route_plan.effective_scene}:{route_plan.raw_tone}->{route_plan.bucket}"
            try:
                try:
                    synth_res = await self._voice_tts.synthesize(
                        cleaned_text,
                        style=route_summary,
                        voice=req_voice,
                        model=req_model,
                        ref_id=route_plan.ref_id,
                        max_breath_level=route_plan.breath_level,
                        infer_overrides=route_plan.infer_overrides,
                        allow_same_bucket_fallback=route_plan.allow_same_bucket_fallback,
                        enforce_length=True,
                        text_lang=req_lang,
                    )
                except VoiceTtsError as exc:
                    await self._record_trace(
                        session_id=session_id,
                        display_name=display_name,
                        stage="voice",
                        action="error",
                        summary=f"TTS 合成失败: {exc}",
                        detail={
                            "error_type": exc.error_type,
                            "text": cleaned_text[:120],
                            "tone": route_plan.raw_tone,
                            "scene": route_plan.effective_scene,
                            "bucket": route_plan.bucket,
                            "ref_id": route_plan.ref_id,
                        },
                        batch_id=batch_id_hint,
                        grant_id=grant.grant_id,
                    )
                    return self._json_result(
                        {
                            "ok": False,
                            "error_type": exc.error_type,
                            "fallback_to_text": True,
                            "error": str(exc),
                        }
                    )

                if cancel_event is not None and cancel_event.is_set():
                    return self._json_result({"ok": False, "cancelled": True, "error": "语音合成期间请求已取消，未外发。"})
                if runtime.clear_epoch(session_id) != pre_epoch:
                    return self._json_result(
                        {
                            "ok": False,
                            "clear_context_triggered": True,
                            "rotate_context": True,
                            "error": "语音合成期间目标会话触发了 /clear，已拦截发送。",
                        }
                    )
                if batch_id_hint and runtime.is_batch_settled(batch_id_hint):
                    return self._json_result(
                        {
                            "ok": False,
                            "already_settled": True,
                            "batch_settled": True,
                            "error": f"语音合成期间批次 {batch_id_hint} 已被其他回复结算，已拦截重复语音外发。",
                        }
                    )

                try:
                    send_res = await self._onebot.send_voice(
                        chat_type=chat_type,
                        target_id=target_id,
                        audio_bytes=synth_res.audio_bytes,
                        transcript=cleaned_text,
                    )
                except OneBotError as exc:
                    return self._json_result({"ok": False, "error_type": "transport_error", "error": str(exc)})

                msg_id = str(send_res.get("message_id") or "")
                try:
                    audio_path = await self._voice_tts.cache_audio(
                        synth_res.audio_bytes,
                        synth_res.mime_type,
                        session_id=session_id,
                    )
                except Exception as exc:
                    logger.warning("缓存出站语音失败 (session=%s): %s", session_id, exc)
                    audio_path = ""

                # Commit routing sticky state, heat progression & anti-repetition ONLY after delivery succeeds
                self._voice_tts.router.commit_decision(
                    route_plan,
                    display_name=display_name,
                    actual_ref_id=synth_res.ref_id,
                )

                try:
                    await self._voice_tts.record_sent(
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
                    logger.warning("记录语音账本失败 (session=%s): %s", session_id, exc)

                subtitle_msg_id = ""
                subtitle_error = ""
                try:
                    await self._focus_manager.record_self_message(
                        session_id=session_id,
                        platform=platform,
                        chat_type=chat_type,
                        target_id=target_id,
                        display_name=display_name,
                        account_id=self._onebot.bot_qq,
                        platform_msg_id=msg_id,
                        text=str(send_res.get("display_text") or f"[语音消息: {cleaned_text}]"),
                        segments=send_res.get("segments", []),
                    )
                    runtime.record_reply_activity(session_id, delivered=True)
                except Exception as exc:
                    logger.warning("记录自发语音消息失败 (session=%s): %s", session_id, exc)

                subtitle_sent = False
                if cleaned_subtitle and not (cancel_event and cancel_event.is_set()):
                    sub_res: Optional[Dict[str, Any]] = None
                    try:
                        sub_res = await self._onebot.send_message(
                            chat_type=chat_type,
                            target_id=target_id,
                            text=cleaned_subtitle,
                        )
                        subtitle_msg_id = str(sub_res.get("message_id") or "")
                        subtitle_sent = True
                    except Exception as exc:
                        subtitle_error = str(exc)
                        logger.warning("语音配套中文字幕发送失败 (session=%s): %s", session_id, exc)
                    if subtitle_sent and sub_res is not None:
                        try:
                            await self._focus_manager.record_self_message(
                                session_id=session_id,
                                platform=platform,
                                chat_type=chat_type,
                                target_id=target_id,
                                display_name=display_name,
                                account_id=self._onebot.bot_qq,
                                platform_msg_id=subtitle_msg_id,
                                text=str(sub_res.get("display_text") or cleaned_subtitle),
                                segments=sub_res.get("segments", []),
                            )
                        except Exception as exc:
                            logger.warning("记录语音配套中文字幕失败 (session=%s): %s", session_id, exc)

                if (
                    batch_id_hint
                    and settle_batch
                    and not subtitle_error
                    and b_obj is not None
                    and session_id in b_obj.session_watermarks
                ):
                    await runtime.acknowledge_sessions({session_id: int(b_obj.session_watermarks[session_id])})
                    runtime.mark_batch_settled(batch_id_hint)
                    self._wait_delivery.invalidate_batch(batch_id_hint)
                    batch_settled = True
            finally:
                if not slot_committed:
                    self._voice_tts.release_send_slot(session_id)

        voice_done: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        queued_voice_clips = 0
        if (len(validated_clips) > 1 and not subtitle_error and not (cancel_event and cancel_event.is_set())
                and not (b_obj and b_obj.continue_depth and b_obj.interrupted)):
            queued_voice_clips = self._delivery_pacer.enqueue_voice_tail(
                tail_done=voice_done,
                voice_tts=self._voice_tts,
                onebot=self._onebot,
                focus_manager=self._focus_manager,
                runtime=runtime,
                session_id=session_id,
                platform=platform,
                chat_type=chat_type,
                target_id=target_id,
                display_name=display_name,
                batch_id=batch_id_hint,
                expected_exec_epoch=pre_epoch,
                first_clip_duration_s=float(synth_res.duration_seconds or 1.5),
                already_delivered_texts=[cleaned_text],
                remaining_clips=validated_clips[1:],
            )

        if batch_settled and b_obj is not None and (len(validated_clips) <= 1 or queued_voice_clips):
            await self._after_chat_send(grant, runtime, b_obj, session_id, args, voice_done if queued_voice_clips else None)

        try:
            await self._record_trace(
                session_id=session_id,
                display_name=display_name,
                stage="voice",
                action="send_voice",
                summary=f"语音发送 ({synth_res.voice}, {route_plan.bucket}, {synth_res.duration_seconds:.1f}s): {cleaned_text[:80]}",
                detail={
                    "model": synth_res.model,
                    "voice": synth_res.voice,
                    "lang": req_lang or "auto",
                    "subtitle_text": cleaned_subtitle,
                    "subtitle_message_id": subtitle_msg_id,
                    "subtitle_error": subtitle_error,
                    "ref_id": synth_res.ref_id,
                    "requested_ref_id": synth_res.requested_ref_id or route_plan.ref_id,
                    "actual_refs": synth_res.actual_refs or synth_res.ref_id,
                    "bucket": route_plan.bucket,
                    "tone": route_plan.raw_tone,
                    "intensity": route_plan.raw_intensity,
                    "scene": route_plan.effective_scene,
                    "scene_source": route_plan.scene_source,
                    "heat_eff": INT_TO_HEAT.get(route_plan.heat_eff, "L0"),
                    "clamp_reason": route_plan.clamp_reason,
                    "rule_note": route_plan.rule_note,
                    "duration_seconds": synth_res.duration_seconds,
                    "sample_rate": synth_res.sample_rate,
                    "chunks": synth_res.chunks,
                    "split_reason": synth_res.split_reason,
                    "retried": synth_res.retried,
                    "message_id": msg_id,
                    "batch_settled": batch_settled,
                },
                batch_id=batch_id_hint,
                grant_id=grant.grant_id,
                latency_ms=synth_res.latency_ms,
            )
        except Exception as exc:
            logger.warning("记录语音追踪失败 (session=%s): %s", session_id, exc)

        # Intentionally return active scene (for continuity) without echoing tone/bucket/ref_id to reduce LLM self-copying.
        resp_payload: Dict[str, Any] = {
            "ok": True,
            "session_id": session_id,
            "message_id": msg_id,
            "text": cleaned_text,
            "scene": route_plan.effective_scene,
            "voice": synth_res.voice,
            "model": synth_res.model,
            "duration_seconds": synth_res.duration_seconds,
            "sample_rate": synth_res.sample_rate,
            "latency_ms": synth_res.latency_ms,
            "audio_path": audio_path,
            "batch_settled": batch_settled,
            **(
                {"queued_clips": queued_voice_clips, "total_clips": len(validated_clips)}
                if len(validated_clips) > 1
                else {}
            ),
        }
        if req_lang:
            resp_payload["lang"] = req_lang
        if cleaned_subtitle:
            resp_payload["subtitle_text"] = cleaned_subtitle
            resp_payload["subtitle_sent"] = subtitle_sent
            resp_payload["subtitle_message_id"] = subtitle_msg_id
            if subtitle_error:
                resp_payload["subtitle_error"] = subtitle_error
                resp_payload["subtitle_retry_hint"] = (
                    "语音已成功发出，仅配套中文字幕发送失败；本批次尚未结算，"
                    "请勿重调 send_voice，直接用 execute_reply(bubbles=[subtitle_text]) 补发纯中文台词并结算。"
                )
        return self._json_result(resp_payload)

    async def _resolve_context_media_bytes(
        self,
        session_id: str,
        msg_id: str,
        index: int,
        *,
        want_emoji: bool,
        batch: Optional[FocusBatch],
    ) -> Tuple[Optional[bytes], str, str]:
        """Resolve an image or emoji from batch or DB message history (1:1 MaiBot attach_pic / context_emoji)."""
        if not msg_id or index < 0:
            return None, "", ""

        candidate_img: Optional[InboundImage] = None
        if batch is not None:
            for ev in batch.events:
                if ev.session_id == session_id and ev.platform_msg_id == msg_id:
                    exact = next(
                        (img for img in ev.images if img.index == index and bool(img.is_emoji) == want_emoji),
                        None,
                    )
                    if exact is not None:
                        candidate_img = exact
                    else:
                        filtered = [img for img in ev.images if bool(img.is_emoji) == want_emoji]
                        if index < len(filtered):
                            candidate_img = filtered[index]
                    break

        if candidate_img is None:
            def _load_media_sync() -> Optional[Dict[str, Any]]:
                with self._db.session(auto_commit=False) as session:
                    stmt = select(MessageRecord).where(
                        MessageRecord.session_id == session_id,
                        MessageRecord.platform_msg_id == msg_id,
                    )
                    rec = session.exec(stmt).first()
                    if rec is None:
                        return None
                    media_items = json.loads(rec.media_json or "[]")
                    filtered_items = [
                        item for item in media_items if isinstance(item, dict) and bool(item.get("is_emoji")) == want_emoji
                    ]
                    exact_item = next(
                        (item for item in filtered_items if int(item.get("index", -1)) == index),
                        None,
                    )
                    if exact_item is not None:
                        return exact_item
                    if index < len(filtered_items):
                        return filtered_items[index]
                    return None

            media_dict = await asyncio.to_thread(_load_media_sync)
            if media_dict is not None:
                candidate_img = InboundImage(
                    index=index,
                    url=str(media_dict.get("url") or ""),
                    file_id=str(media_dict.get("file_id") or ""),
                    summary=str(media_dict.get("summary") or ""),
                    is_emoji=want_emoji,
                    local_path=str(media_dict.get("local_path") or ""),
                    sha256=str(media_dict.get("sha256") or ""),
                    mime_type=str(media_dict.get("mime_type") or ""),
                )

        if candidate_img is None:
            return None, "", ""

        if candidate_img.sha256 and want_emoji and self._emoji is not None:
            path = await asyncio.to_thread(self._emoji.get_emoji_file_path_sync, candidate_img.sha256)
            if path is not None:
                raw = await asyncio.to_thread(path.read_bytes)
                desc_map = await asyncio.to_thread(
                    self._emoji.get_known_descriptions_by_hashes_sync,
                    [candidate_img.sha256],
                )
                return raw, candidate_img.sha256, desc_map.get(candidate_img.sha256, candidate_img.summary)

        if candidate_img.local_path and Path(candidate_img.local_path).is_file():
            raw = await asyncio.to_thread(Path(candidate_img.local_path).read_bytes)
            digest = candidate_img.sha256 or sha256(raw).hexdigest()
            return raw, digest, candidate_img.summary

        if candidate_img.url:
            if want_emoji and self._emoji is not None:
                raw = await self._emoji._download_bytes(candidate_img)
            else:
                raw = await self._image_pipeline._download_bytes(candidate_img.url)
            if raw:
                digest = candidate_img.sha256 or sha256(raw).hexdigest()
                return raw, digest, candidate_img.summary

        return None, "", ""

    @staticmethod
    def _extract_schedule_creator_ids(
        events: List[InboundEvent],
        session_id: str,
        *,
        bot_self_qq: str = "",
    ) -> List[str]:
        """Extract distinct numeric creator user_ids from due schedule wakeup events for `session_id`."""
        out: List[str] = []
        for ev in events:
            if ev.session_id != session_id or ev.event_kind != "schedule":
                continue
            seg_data = (
                ev.segments[0].get("data", {})
                if ev.segments and isinstance(ev.segments[0], dict) and isinstance(ev.segments[0].get("data"), dict)
                else {}
            )
            raw_uid = str(seg_data.get("creator_user_id") or "").strip()
            if ":" in raw_uid:
                rhs = raw_uid.rsplit(":", 1)[1].strip()
                if rhs.isdigit():
                    raw_uid = rhs
            if raw_uid and raw_uid.isdigit() and raw_uid != bot_self_qq and raw_uid not in out:
                out.append(raw_uid)
        return out

    def _resolve_schedule_creator_sync(
        self,
        *,
        session_id: str,
        batch: Optional[FocusBatch],
        requester_msg_id: str,
        creator_user_id: str,
        creator_name: str,
    ) -> Tuple[str, str]:
        """Resolve (creator_user_id, creator_name) for a new schedule without ever picking the bot itself."""
        bot_qq = (self._onebot.bot_qq or self._config_manager.config.onebot.bot_qq or "").strip()

        def _clean_uid(raw: str) -> str:
            tok = str(raw or "").strip()
            if ":" in tok:
                rhs = tok.rsplit(":", 1)[1].strip()
                if rhs:
                    tok = rhs
            if not tok or tok in ("schedule", "proactive", "system") or (bot_qq and tok == bot_qq):
                return ""
            return tok

        req_mid = requester_msg_id.strip()
        if req_mid:
            if batch is not None:
                for ev in reversed(batch.events):
                    if ev.session_id == session_id and ev.platform_msg_id == req_mid and not ev.is_self:
                        uid = _clean_uid(ev.sender_id)
                        if uid:
                            return uid, (ev.sender_card or ev.sender_name or "").strip()
            with self._db.session(auto_commit=False) as session:
                rec = session.exec(
                    select(MessageRecord)
                    .where(
                        MessageRecord.session_id == session_id,
                        MessageRecord.platform_msg_id == req_mid,
                        MessageRecord.is_self == False,  # noqa: E712
                    )
                    .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
                ).first()
                if rec is not None:
                    uid = _clean_uid(rec.sender_id)
                    if uid:
                        return uid, (rec.sender_card or rec.sender_name or "").strip()

        explicit_uid = _clean_uid(creator_user_id)
        explicit_name = creator_name.strip()
        if explicit_uid:
            if explicit_name:
                return explicit_uid, explicit_name
            if batch is not None:
                for ev in reversed(batch.events):
                    if ev.session_id == session_id and _clean_uid(ev.sender_id) == explicit_uid:
                        name = (ev.sender_card or ev.sender_name or "").strip()
                        if name:
                            return explicit_uid, name
            with self._db.session(auto_commit=False) as session:
                rec = session.exec(
                    select(MessageRecord)
                    .where(
                        MessageRecord.session_id == session_id,
                        MessageRecord.sender_id == explicit_uid,
                        MessageRecord.is_self == False,  # noqa: E712
                    )
                    .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
                ).first()
                if rec is not None and (rec.sender_card or rec.sender_name):
                    return explicit_uid, (rec.sender_card or rec.sender_name).strip()
            return explicit_uid, ""

        if batch is not None:
            for ev in reversed(batch.events):
                if (
                    ev.session_id == session_id
                    and not ev.is_self
                    and not ev.is_notify
                    and not ev.is_command
                    and ev.event_kind == "message"
                ):
                    uid = _clean_uid(ev.sender_id)
                    if uid:
                        return uid, (ev.sender_card or ev.sender_name or "").strip()

        _, chat_type, target_id = parse_session_id(session_id)
        if chat_type == "private":
            uid = _clean_uid(target_id)
            if uid:
                with self._db.session(auto_commit=False) as session:
                    chat_rec = session.get(ChatSessionRecord, session_id)
                    dn = (chat_rec.display_name or "").strip() if chat_rec is not None else ""
                return uid, dn

        recent_cutoff = time.time() - 600.0
        with self._db.session(auto_commit=False) as session:
            rec = session.exec(
                select(MessageRecord)
                .where(
                    MessageRecord.session_id == session_id,
                    MessageRecord.is_self == False,  # noqa: E712
                    MessageRecord.is_notify == False,  # noqa: E712
                    MessageRecord.is_command == False,  # noqa: E712
                    MessageRecord.event_kind == "message",
                    MessageRecord.timestamp >= recent_cutoff,
                )
                .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
            ).first()
            if rec is not None:
                uid = _clean_uid(rec.sender_id)
                if uid:
                    return uid, (rec.sender_card or rec.sender_name or "").strip()
        return "", ""

    async def _handle_schedule(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._schedule is None or not self._config_manager.config.modules.schedule_enabled:
            return self._json_result({"ok": False, "error": "定时日程功能未启用。"})
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return self._json_result({"ok": False, "error": "session_id 不能为空。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：查看或操作私聊日程必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。",
                }
            )
        action = str(args.get("action") or "").strip()
        if action in ("add", "create", "update") and args.get("text") is not None:
            try:
                self._enforce_outbound_dlp(str(args["text"]))
            except SensitiveLeakError as exc:
                return self._json_result({"ok": False, "error_type": "sensitive_leak", "error": str(exc)})
        resolved_creator_uid = ""
        resolved_creator_name = ""
        if action == "add":
            active_batch = runtime.get_batch(batch_id_hint) if batch_id_hint else None
            resolved_creator_uid, resolved_creator_name = await asyncio.to_thread(
                self._resolve_schedule_creator_sync,
                session_id=session_id,
                batch=active_batch,
                requester_msg_id=str(args.get("requester_msg_id") or ""),
                creator_user_id=str(args.get("creator_user_id") or ""),
                creator_name=str(args.get("creator_name") or ""),
            )
        try:
            result = await self._schedule.execute_command(
                action=action,
                session_id=session_id,
                text=str(args["text"]) if "text" in args and args["text"] is not None else None,
                delay_seconds=float(args["delay_seconds"]) if "delay_seconds" in args and args["delay_seconds"] is not None else None,
                due_at=str(args["due_at"]) if "due_at" in args and args["due_at"] is not None else None,
                todo_id=str(args["todo_id"]) if "todo_id" in args and args["todo_id"] is not None else None,
                include_completed=bool(args.get("include_completed", False)),
                creator_user_id=resolved_creator_uid,
                creator_name=resolved_creator_name,
            )
            if action in ("add", "create", "update", "cancel", "delete", "clear"):
                await self._record_trace(
                    session_id=session_id,
                    display_name=session_id,
                    stage="schedule",
                    action=action,
                    summary=str(result.get("content") or f"日程操作 {action}")[:160],
                    detail={
                        "action": action,
                        "text": args.get("text"),
                        "todo_id": args.get("todo_id"),
                        "creator_user_id": resolved_creator_uid,
                        "creator_name": resolved_creator_name,
                    },
                )
            return self._json_result({"ok": True, **result})
        except (ValueError, RuntimeError, OSError) as exc:
            return self._json_result({"ok": False, "error": str(exc)})

    async def _handle_recall_message(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        cfg = self._config_manager.config
        if not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送权限 (allow_send=false)。"})
        if not cfg.modules.recall_message_enabled:
            return self._json_result({"ok": False, "error": "撤回消息工具已在配置中停用。"})
        msg_id = str(args.get("msg_id") or "").strip()
        session_id = str(args.get("session_id") or "").strip()
        if not msg_id:
            return self._json_result({"ok": False, "error": "msg_id 不能为空。"})

        allowed_groups = [g.strip() for g in cfg.modules.recall_allowed_groups if g.strip()]
        if session_id:
            if not self._session_allowed_for_grant(grant, runtime, session_id):
                return self._json_result({"ok": False, "error": f"会话 {session_id!r} 不在当前授权或 Focus 会话组允许范围内。"})
            _, pre_chat_type, pre_target_id = parse_session_id(session_id)
            if pre_chat_type == "group" and allowed_groups and pre_target_id not in allowed_groups:
                return self._json_result({"ok": False, "error": f"群 {pre_target_id} 不在撤回白名单内。"})

        def _find_msg_sync() -> Optional[MessageRecord]:
            with self._db.session(auto_commit=False) as session:
                stmt = select(MessageRecord).where(MessageRecord.platform_msg_id == msg_id)
                if session_id:
                    stmt = stmt.where(MessageRecord.session_id == session_id)
                return session.exec(stmt.order_by(MessageRecord.id.desc())).first()  # type: ignore[union-attr]

        rec = await asyncio.to_thread(_find_msg_sync)
        if rec is None or not rec.is_self:
            return self._json_result({"ok": False, "error": "仅允许撤回已记录的机器人自身发送消息。"})
        resolved_sid = rec.session_id
        if not self._session_allowed_for_grant(grant, runtime, resolved_sid):
            return self._json_result({"ok": False, "error": f"会话 {resolved_sid!r} 不在当前授权或 Focus 会话组允许范围内。"})
        if self._is_private_cross_session_blocked(grant, runtime, resolved_sid, batch_id=str(args.get("batch_id") or "")):
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：混合授权撤回私聊消息必须传入包含该私聊会话的有效 batch_id。",
                }
            )
        _, chat_type, target_id = parse_session_id(resolved_sid)
        if chat_type == "group" and allowed_groups and target_id not in allowed_groups:
            return self._json_result({"ok": False, "error": f"群 {target_id} 不在撤回白名单内。"})

        try:
            await self._onebot.delete_msg(msg_id)
        except OneBotError as exc:
            return self._json_result({"ok": False, "error": str(exc)})

        def _mark_recalled_sync() -> None:
            with self._db.session() as session:
                stmt = select(MessageRecord).where(
                    MessageRecord.platform_msg_id == msg_id,
                    MessageRecord.session_id == resolved_sid,
                )
                for row in session.exec(stmt).all():
                    row.recalled = True
                    session.add(row)

        await asyncio.to_thread(_mark_recalled_sync)
        await self._record_trace(
            session_id=resolved_sid,
            display_name=resolved_sid,
            stage="recall_message",
            action="recall",
            summary=f"撤回消息 {msg_id}",
            detail={"msg_id": msg_id},
            grant_id=grant.grant_id,
        )
        return self._json_result({"ok": True, "msg_id": msg_id, "session_id": resolved_sid, "content": f"已撤回消息 {msg_id}。"})

    async def _handle_clear_context(
        self,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        _ = runtime, args
        return self._json_result(
            {
                "ok": False,
                "error_type": "permission_denied",
                "error": "安全策略：/clear 仅允许已授权管理员通过聊天指令直接触发，禁止模型通过 MCP 工具代执行。",
            }
        )

    def _build_worker_session_filter(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
    ) -> Optional[Callable[[str], bool]]:
        has_wildcard_group = any(
            r.platform in ("*", "qq") and r.chat_type in ("*", "group") and r.item_id == "*"
            for r in runtime.config.targets
        )
        has_wildcard_private = any(
            r.platform in ("*", "qq") and r.chat_type in ("*", "private") and r.item_id == "*"
            for r in runtime.config.targets
        )
        has_scope_restriction = bool(
            (grant.allowed_chat_type or "").strip()
            or parse_grant_allowed_sids(grant)
            or not (has_wildcard_group and has_wildcard_private)
        )
        if not has_scope_restriction:
            return None

        def _filter_sid(sid: str) -> bool:
            return bool(sid) and not sid.startswith("global:") and self._session_allowed_for_grant(grant, runtime, sid)

        return _filter_sid

    async def _handle_claim_background_tasks(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if not grant.allow_background_tasks:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "permission_denied",
                    "error": "安全策略：当前聊天授权未开启后台学习任务领取权限 (allow_background_tasks=false)。",
                }
            )
        if self._learning is None:
            return self._json_result({"ok": False, "error": "后台学习队列未挂载。"})
        raw_types = args.get("task_types")
        task_types = [str(t) for t in raw_types] if isinstance(raw_types, list) else None
        session_filter = self._build_worker_session_filter(grant, runtime)
        payload, images = await self._learning.claim_tasks(
            grant_id=grant.grant_id,
            limit=int(args.get("limit") or 5),
            task_types=task_types,
            session_filter=session_filter,
            continue_task_id=str(args.get("continue_task_id") or "").strip(),
            continue_lease_token=str(args.get("continue_lease_token") or "").strip(),
            continue_offset=int(args.get("continue_offset") or 0),
        )
        return self._build_content_list(payload, images)

    async def _handle_submit_background_results(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if not grant.allow_background_tasks:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "permission_denied",
                    "error": "安全策略：当前聊天授权未开启后台学习结果提交权限 (allow_background_tasks=false)。",
                }
            )
        if self._learning is None:
            return self._json_result({"ok": False, "error": "后台学习队列未挂载。"})
        results = args.get("results")
        if not isinstance(results, list) or not results:
            return self._json_result({"ok": False, "error": "results 必须是非空数组。"})
        session_filter = self._build_worker_session_filter(grant, runtime)
        res = await self._learning.submit_results(
            grant_id=grant.grant_id,
            results=results,
            session_filter=session_filter,
        )
        return self._json_result(res)

    async def _handle_list_chat_files(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._chat_files is None or not self._config_manager.config.files.enabled:
            return self._json_result({"ok": False, "error": "聊天文件功能未启用。"})
        if not grant.allow_files:
            return self._json_result({"ok": False, "error": "当前授权未开启文件权限 (allow_files=false)。"})
        session_id = str(args.get("session_id") or "").strip()
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if session_id and not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": "目标会话不在当前授权或 Focus 组允许范围内。"})
        if session_id and self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result({"ok": False, "error_type": "cross_session_denied", "error": "安全隔离：列出私聊附件必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。"})
        limit = max(1, min(int(args.get("limit", 20) or 20), 100))
        files = await asyncio.to_thread(self._chat_files.list_files_sync, session_id=session_id, limit=limit)
        if not session_id:
            files = [
                f
                for f in files
                if self._session_allowed_for_grant(grant, runtime, str(f.get("session_id") or ""))
                and not self._is_private_cross_session_blocked(
                    grant,
                    runtime,
                    str(f.get("session_id") or ""),
                    batch_id=batch_id_hint,
                )
            ]
        return self._json_result({"ok": True, "files": files, "count": len(files)})

    async def _handle_read_chat_file(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._chat_files is None or not self._config_manager.config.files.enabled:
            return self._json_result({"ok": False, "error": "聊天文件功能未启用。"})
        if not grant.allow_files:
            return self._json_result({"ok": False, "error": "当前授权未开启文件权限 (allow_files=false)。"})
        file_id = str(args.get("file_id") or "").strip()
        if not file_id:
            return self._json_result({"ok": False, "error": "file_id 不能为空。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        try:
            meta = await asyncio.to_thread(self._chat_files.get_file_meta_sync, file_id)
        except LookupError as exc:
            return self._json_result({"ok": False, "error": str(exc)})
        sid = str(meta.get("session_id") or "")
        req_sid = str(args.get("session_id") or "").strip()
        if req_sid and req_sid != sid:
            return self._json_result({"ok": False, "error": "传入的 session_id 与该附件实际所属会话不一致。"})
        if not sid or not self._session_allowed_for_grant(grant, runtime, sid):
            return self._json_result({"ok": False, "error": "该附件所属会话不在当前授权或 Focus 组允许范围内。"})
        if self._is_private_cross_session_blocked(grant, runtime, sid, batch_id=batch_id_hint):
            return self._json_result({"ok": False, "error_type": "cross_session_denied", "error": "安全隔离：读取私聊附件必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。"})
        raw_offset = args.get("offset")
        raw_max_chars = args.get("max_chars")
        if raw_offset is None:
            offset = 0
        elif isinstance(raw_offset, bool):
            return self._json_result({"ok": False, "error": "offset 必须为非负整数。"})
        else:
            try:
                offset = max(0, int(raw_offset))
            except (TypeError, ValueError):
                return self._json_result({"ok": False, "error": f"非法 offset 参数: {raw_offset!r}"})
        if raw_max_chars is None:
            max_chars = 2600
        elif isinstance(raw_max_chars, bool):
            return self._json_result({"ok": False, "error": "max_chars 必须为整数。"})
        else:
            try:
                max_chars = max(500, min(int(raw_max_chars), 12000))
            except (TypeError, ValueError):
                return self._json_result({"ok": False, "error": f"非法 max_chars 参数: {raw_max_chars!r}"})
        try:
            res = await asyncio.to_thread(
                self._chat_files.read_file_text_sync,
                file_id,
                offset=offset,
                max_chars=max_chars,
                max_json_bytes=8600,
            )
        except LookupError as exc:
            return self._json_result({"ok": False, "error": str(exc)})
        return self._json_result(res)

    async def _handle_send_chat_file(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._chat_files is None or not self._config_manager.config.files.enabled:
            return self._json_result({"ok": False, "error": "聊天文件功能未启用。"})
        if not self._config_manager.config.files.allow_outbound_send:
            return self._json_result({"ok": False, "error": "已在安全设置中关闭文件外发通道 (files.allow_outbound_send=false)。"})
        if not grant.allow_files or not grant.allow_send:
            return self._json_result({"ok": False, "error": "当前授权未开启发送文件权限。"})
        session_id = str(args.get("session_id") or "").strip()
        file_name = str(args.get("file_name") or "").strip()
        if not session_id or not file_name:
            return self._json_result({"ok": False, "error": "session_id 与 file_name 均为必填项。"})
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            return self._json_result({"ok": False, "error": "目标会话不在当前授权或 Focus 组允许范围内。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            return self._json_result({"ok": False, "error_type": "cross_session_denied", "error": "安全隔离：向私聊发送文件必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。"})
        data_b64 = str(args.get("data_base64") or "").strip()
        text_content = str(args.get("text_content") or "")
        if data_b64:
            try:
                raw_bytes = base64.b64decode(data_b64, validate=True)
            except Exception as exc:
                return self._json_result({"ok": False, "error": f"Base64 解码失败: {exc}"})
        else:
            raw_bytes = text_content.encode("utf-8")
        try:
            self._enforce_outbound_dlp(file_name, text_content, raw_bytes.decode("utf-8", errors="ignore"))
        except SensitiveLeakError as exc:
            logger.warning("send_chat_file 触发出站敏感信息硬拦截 (session_id=%s, file=%s): %s", session_id, file_name, exc)
            return self._json_result({"ok": False, "error_type": "sensitive_leak", "error": str(exc)})
        try:
            item = await self._chat_files.send_file(
                session_id=session_id,
                file_name=file_name,
                raw_bytes=raw_bytes,
            )
            return self._json_result({"ok": True, "file": item})
        except Exception as exc:
            return self._json_result({"ok": False, "error": str(exc)})

    def _grant_can_use_local_dirs(self, grant: McpGrantRecord) -> bool:
        if self._local_dirs is None or not grant.allow_files or not self._local_dirs.has_any_active_access():
            return False
        grant_ct = (grant.allowed_chat_type or "").strip().lower()
        if grant_ct == "group":
            return False
        allowed_sids = parse_grant_allowed_sids(grant)
        if allowed_sids and not any(self._local_dirs.is_session_allowed(sid) for sid in allowed_sids):
            return False
        runtime = self._focus_manager.get_runtime(grant.focus_group_id)
        if runtime is not None:
            if not any(
                self._session_allowed_for_grant(grant, runtime, sid)
                for sid in self._local_dirs.cfg.allow_sessions
            ):
                return False
        return True

    async def _authorize_local_dir_call(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        *,
        action: str,
    ) -> Tuple[Optional[str], Optional[List[types.TextContent | types.ImageContent]]]:
        if self._local_dirs is None or not self._local_dirs.cfg.enabled:
            return None, self._json_result({"ok": False, "error": "本机目录白名单功能未启用。"})
        if not grant.allow_files:
            return None, self._json_result({"ok": False, "error": "当前授权未开启文件权限 (allow_files=false)。"})
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return None, self._json_result({"ok": False, "error": "session_id 为必填项。"})
        batch_id_hint = str(args.get("batch_id") or "").strip()
        if not self._session_allowed_for_grant(grant, runtime, session_id):
            await self._record_trace(
                session_id=session_id,
                display_name=session_id,
                stage="local_files",
                action=f"{action}:denied",
                summary="目标会话不在当前授权或 Focus 组允许范围内",
                batch_id=batch_id_hint,
                grant_id=grant.grant_id,
            )
            return None, self._json_result({"ok": False, "error": "目标会话不在当前授权或 Focus 组允许范围内。"})
        if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
            await self._record_trace(
                session_id=session_id,
                display_name=session_id,
                stage="local_files",
                action=f"{action}:cross_session_denied",
                summary="跨会话私聊隔离拒绝",
                batch_id=batch_id_hint,
                grant_id=grant.grant_id,
            )
            return None, self._json_result(
                {
                    "ok": False,
                    "error_type": "cross_session_denied",
                    "error": "安全隔离：访问本机白名单目录必须持有该私聊专属 Grant，或传入包含该私聊会话的有效 batch_id。",
                }
            )
        if not self._local_dirs.is_session_allowed(session_id):
            await self._record_trace(
                session_id=session_id,
                display_name=session_id,
                stage="local_files",
                action=f"{action}:unauthorized_session",
                summary="会话未在本机目录白名单授权列表中",
                batch_id=batch_id_hint,
                grant_id=grant.grant_id,
            )
            return None, self._json_result(
                {
                    "ok": False,
                    "error_type": "local_dir_unauthorized",
                    "error": "当前会话未被授权访问本机白名单目录（仅限白名单配置的指定私聊会话）。",
                }
            )
        return session_id, None

    async def _handle_list_local_files(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        session_id, err = await self._authorize_local_dir_call(grant, runtime, args, action="list")
        if err is not None or session_id is None:
            return err or self._json_result({"ok": False, "error": "未授权"})
        assert self._local_dirs is not None
        root_id = str(args.get("root_id") or "").strip()
        rel_path = str(args.get("rel_path") or "").strip()
        raw_limit = args.get("limit")
        if raw_limit is None:
            limit: Optional[int] = None
        elif isinstance(raw_limit, bool):
            return self._json_result({"ok": False, "error": "limit 必须为整数。"})
        else:
            try:
                limit = max(1, min(int(raw_limit), 500))
            except (TypeError, ValueError):
                return self._json_result({"ok": False, "error": f"非法 limit 参数: {raw_limit!r}"})
        try:
            res = await asyncio.to_thread(
                self._local_dirs.list_dir_sync,
                session_id,
                root_id=root_id,
                rel_path=rel_path,
                limit=limit,
            )
        except (LookupError, FileNotFoundError, NotADirectoryError, PermissionError, ValueError) as exc:
            return self._json_result({"ok": False, "error": str(exc)})
        return self._json_result(res)

    async def _handle_search_local_files(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        session_id, err = await self._authorize_local_dir_call(grant, runtime, args, action="search")
        if err is not None or session_id is None:
            return err or self._json_result({"ok": False, "error": "未授权"})
        assert self._local_dirs is not None
        query = str(args.get("query") or "").strip()
        if not query:
            return self._json_result({"ok": False, "error": "query 不能为空。"})
        root_id = str(args.get("root_id") or "").strip()
        rel_path = str(args.get("rel_path") or "").strip()
        raw_max = args.get("max_results")
        if raw_max is None:
            max_results: Optional[int] = None
        elif isinstance(raw_max, bool):
            return self._json_result({"ok": False, "error": "max_results 必须为整数。"})
        else:
            try:
                max_results = max(1, min(int(raw_max), 200))
            except (TypeError, ValueError):
                return self._json_result({"ok": False, "error": f"非法 max_results 参数: {raw_max!r}"})
        try:
            res = await asyncio.to_thread(
                self._local_dirs.search_files_sync,
                session_id,
                query=query,
                root_id=root_id,
                rel_path=rel_path,
                max_results=max_results,
            )
        except (LookupError, FileNotFoundError, NotADirectoryError, PermissionError, ValueError) as exc:
            return self._json_result({"ok": False, "error": str(exc)})
        return self._json_result(res)

    async def _handle_read_local_file(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        session_id, err = await self._authorize_local_dir_call(grant, runtime, args, action="read")
        if err is not None or session_id is None:
            return err or self._json_result({"ok": False, "error": "未授权"})
        assert self._local_dirs is not None
        path = str(args.get("path") or "").strip()
        if not path:
            return self._json_result({"ok": False, "error": "path 不能为空。"})
        root_id = str(args.get("root_id") or "").strip()
        raw_offset = args.get("offset")
        raw_max_chars = args.get("max_chars")
        if raw_offset is None:
            offset = 0
        elif isinstance(raw_offset, bool):
            return self._json_result({"ok": False, "error": "offset 必须为非负整数。"})
        else:
            try:
                offset = max(0, int(raw_offset))
            except (TypeError, ValueError):
                return self._json_result({"ok": False, "error": f"非法 offset 参数: {raw_offset!r}"})
        if raw_max_chars is None:
            max_chars = 2600
        elif isinstance(raw_max_chars, bool):
            return self._json_result({"ok": False, "error": "max_chars 必须为整数。"})
        else:
            try:
                max_chars = max(200, min(int(raw_max_chars), 12000))
            except (TypeError, ValueError):
                return self._json_result({"ok": False, "error": f"非法 max_chars 参数: {raw_max_chars!r}"})
        dlp_secrets = self._all_dlp_secrets()
        try:
            res = await asyncio.to_thread(
                self._local_dirs.read_file_sync,
                session_id,
                path=path,
                root_id=root_id,
                offset=offset,
                max_chars=max_chars,
                max_json_bytes=8600,
                dlp_secrets=dlp_secrets,
            )
        except (LookupError, FileNotFoundError, IsADirectoryError, NotADirectoryError, PermissionError, ValueError) as exc:
            return self._json_result({"ok": False, "error": str(exc)})
        return self._json_result(res)

    async def _handle_write_local_file(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        session_id, err = await self._authorize_local_dir_call(grant, runtime, args, action="write")
        if err is not None or session_id is None:
            return err or self._json_result({"ok": False, "error": "未授权"})
        assert self._local_dirs is not None
        path = str(args.get("path") or "").strip()
        if not path:
            return self._json_result({"ok": False, "error": "path 不能为空。"})
        raw_content = args.get("content")
        if not isinstance(raw_content, str):
            return self._json_result({"ok": False, "error": "content 必须为字符串。"})
        root_id = str(args.get("root_id") or "").strip()
        mode = str(args.get("mode") or "overwrite").strip().lower()
        create_dirs = bool(args.get("create_dirs", False))
        batch_id_hint = str(args.get("batch_id") or "").strip()
        try:
            res = await asyncio.to_thread(
                self._local_dirs.write_file_sync,
                session_id,
                path=path,
                content=raw_content,
                root_id=root_id,
                mode=mode,
                create_dirs=create_dirs,
            )
        except (
            LookupError,
            FileNotFoundError,
            FileExistsError,
            IsADirectoryError,
            NotADirectoryError,
            PermissionError,
            ValueError,
        ) as exc:
            await self._record_trace(
                session_id=session_id,
                display_name=session_id,
                stage="local_files",
                action="write:failed",
                summary=str(exc),
                detail={"root_id": root_id, "path": path, "mode": mode},
                batch_id=batch_id_hint,
                grant_id=grant.grant_id,
            )
            return self._json_result({"ok": False, "error": str(exc)})
        await self._record_trace(
            session_id=session_id,
            display_name=session_id,
            stage="local_files",
            action="write:ok",
            summary=f"写入 {res.get('root_name')}/{res.get('rel_path')} ({res.get('written_bytes')} bytes, mode={mode})",
            detail={
                "root_id": res.get("root_id"),
                "root_name": res.get("root_name"),
                "rel_path": res.get("rel_path"),
                "mode": mode,
                "written_bytes": res.get("written_bytes"),
            },
            batch_id=batch_id_hint,
            grant_id=grant.grant_id,
        )
        return self._json_result(res)


    async def _handle_describe_plugin_tool(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> List[types.TextContent | types.ImageContent]:
        if self._plugin_runtime is None:
            return self._json_result({"ok": False, "error": "插件运行时未启用。"})
        tool_id = str(args.get("tool_id") or "").strip()
        session_id = str(args.get("session_id") or "").strip()
        batch_id_hint = str(args.get("batch_id") or "").strip()
        chat_type = ""
        target_id = ""
        if session_id:
            if not self._session_allowed_for_grant(grant, runtime, session_id):
                return self._json_result({"ok": False, "error": "目标会话不在当前授权或 Focus 组允许范围内。"})
            if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
                return self._json_result(
                    {"ok": False, "error_type": "cross_session_denied", "error": "安全隔离：禁止跨会话查询私聊插件工具。"}
                )
            try:
                _, chat_type, target_id = parse_session_id(session_id)
            except ValueError as exc:
                return self._json_result({"ok": False, "error": str(exc)})

        if not tool_id:
            items = self._plugin_runtime.list_tools(
                session_id=session_id,
                chat_type=chat_type,
                target_id=target_id,
                allow_send=grant.allow_send,
            )
            return self._json_result(
                {
                    "ok": True,
                    "catalog_version": self._plugin_runtime.catalog_version,
                    "tools": items,
                }
            )

        info = self._plugin_runtime.describe_tool(
            tool_id,
            session_id=session_id,
            chat_type=chat_type,
            target_id=target_id,
            allow_send=grant.allow_send,
        )
        if info is None:
            return self._json_result({"ok": False, "error": f"未找到可用插件工具或无权限访问: {tool_id}"})
        return self._json_result({"ok": True, "tool": info})

    async def _handle_call_plugin_tool(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        *,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> List[types.TextContent | types.ImageContent]:
        if cancel_event is not None and cancel_event.is_set():
            return self._json_result({"ok": False, "cancelled": True, "error": "请求已取消。"})
        if self._plugin_runtime is None:
            return self._json_result({"ok": False, "error": "插件运行时未启用。"})

        tool_id = str(args.get("tool_id") or "").strip()
        if not tool_id:
            return self._json_result({"ok": False, "error_type": "invalid_arguments", "error": "tool_id 不能为空。"})
        raw_args = args.get("arguments")
        tool_args = raw_args if isinstance(raw_args, dict) else ({} if raw_args is None else None)
        if tool_args is None:
            return self._json_result({"ok": False, "error_type": "invalid_arguments", "error": "arguments 必须为对象。"})
        schema_ver = str(args.get("schema_version") or "").strip()
        if schema_ver and schema_ver != self._plugin_runtime.catalog_version:
            return self._json_result(
                {
                    "ok": False,
                    "error_type": "stale_schema_version",
                    "catalog_version": self._plugin_runtime.catalog_version,
                    "error": f"插件目录版本已变更为 {self._plugin_runtime.catalog_version}，请重新调用 describe_plugin_tool 确认参数。",
                }
            )

        session_id = str(args.get("session_id") or "").strip()
        batch_id_hint = str(args.get("batch_id") or "").strip()
        display_name = session_id
        pre_epoch = 0
        if session_id:
            if not self._session_allowed_for_grant(grant, runtime, session_id):
                return self._json_result({"ok": False, "error": "目标会话不在当前授权或 Focus 组允许范围内。"})
            if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
                return self._json_result(
                    {"ok": False, "error_type": "cross_session_denied", "error": "安全隔离：禁止跨会话在私聊执行插件工具。"}
                )
            pre_epoch = runtime.clear_epoch(session_id)
            if batch_id_hint:
                b_obj = runtime.get_batch(batch_id_hint)
                if b_obj is not None:
                    display_name = b_obj.session_names.get(session_id, session_id)
                    if b_obj.session_clear_epochs.get(session_id, pre_epoch) != pre_epoch:
                        return self._json_result(
                            {
                                "ok": False,
                                "clear_context_triggered": True,
                                "rotate_context": True,
                                "error": "目标会话刚刚执行了 /clear 清理上下文，已取消插件工具调用。",
                            }
                        )

        def _is_still_allowed() -> bool:
            if cancel_event is not None and cancel_event.is_set():
                return False
            if session_id and runtime.clear_epoch(session_id) != pre_epoch:
                return False
            return True

        res = await self._plugin_runtime.call_tool(
            tool_id=tool_id,
            arguments=tool_args,
            grant_id=grant.grant_id,
            session_id=session_id,
            display_name=display_name,
            allow_send=grant.allow_send,
            batch_id=batch_id_hint,
            is_still_allowed=_is_still_allowed,
        )
        if session_id and runtime.clear_epoch(session_id) != pre_epoch:
            return self._json_result(
                {
                    "ok": False,
                    "clear_context_triggered": True,
                    "rotate_context": True,
                    "error": "执行期间目标会话触发了 /clear，已丢弃返回结果。",
                }
            )

        out_payload: Dict[str, Any] = {
            "ok": res.ok,
            "tool_id": tool_id,
            "sent_any": res.sent_any,
        }
        if res.text:
            out_payload["text"] = res.text
        if res.data:
            out_payload["data"] = res.data
        if res.error:
            out_payload["error"] = res.error

        checked_payload, dlp_blocked = self._apply_envelope_dlp(out_payload)
        if dlp_blocked:
            return self._json_result(checked_payload)

        safe_previews = self._validate_safe_preview_paths(res.preview_paths)
        if safe_previews:
            checked_payload = dict(checked_payload)
            checked_payload["read_file_path"] = safe_previews[0]
            if len(safe_previews) > 1:
                checked_payload["preview_paths"] = safe_previews

        images = [
            types.ImageContent(
                type="image",
                data=base64.b64encode(img_bytes).decode("ascii"),
                mimeType=mime,
            )
            for img_bytes, mime in res.images[:4]
        ]
        return self._build_content_list(checked_payload, images)

    def _build_batch_context_view(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        *,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> BatchContextView:
        def _batch_session_ids(bid: str) -> List[str]:
            b_obj = runtime.get_batch(bid)
            if b_obj is None:
                return []
            return [s for s in b_obj.session_watermarks if self._session_allowed_for_grant(grant, runtime, s)]

        def _batch_has_session(bid: str, sid: str) -> bool:
            b_obj = runtime.get_batch(bid)
            return b_obj is not None and sid in b_obj.session_watermarks

        def _batch_clear_epoch(bid: str, sid: str) -> Optional[int]:
            b_obj = runtime.get_batch(bid)
            if b_obj is None:
                return None
            return b_obj.session_clear_epochs.get(sid, 0)

        def _find_batch_user_message(bid: str, sid: str, msg_id: str) -> Optional[BatchUserMessageView]:
            b_obj = runtime.get_batch(bid)
            if b_obj is None:
                return None
            matched_ev = next(
                (
                    ev
                    for ev in b_obj.events
                    if ev.session_id == sid
                    and ev.event_kind == "message"
                    and not ev.is_self
                    and not ev.is_notify
                    and ev.platform_msg_id == msg_id
                ),
                None,
            )
            if matched_ev is None:
                return None
            return BatchUserMessageView(
                platform=matched_ev.platform,
                sender_id=matched_ev.sender_id,
                text=matched_ev.pure_text or matched_ev.plain_text,
            )

        return BatchContextView(
            grant_id=grant.grant_id,
            allow_send=grant.allow_send,
            is_session_allowed=lambda sid: self._session_allowed_for_grant(grant, runtime, sid),
            is_private_cross_session_blocked=lambda sid, bid="": self._is_private_cross_session_blocked(
                grant, runtime, sid, batch_id=bid
            ),
            clear_epoch=runtime.clear_epoch,
            is_batch_valid_and_unsettled=lambda bid: (
                runtime.get_batch(bid) is not None and not runtime.is_batch_settled(bid)
            ),
            batch_session_ids=_batch_session_ids,
            batch_has_session=_batch_has_session,
            batch_clear_epoch=_batch_clear_epoch,
            is_message_recalled=runtime.is_message_recalled,
            find_batch_user_message=_find_batch_user_message,
            matches_admin_principal=self._focus_manager._matches_qq_admin_principal,
            dlp_secrets=self._all_dlp_secrets,
            cancel_event=cancel_event,
        )

    @staticmethod
    def _iter_payload_strings(obj: Any):
        """Yield all unescaped leaf strings (and dict keys) inside a JSON-like payload for pre-escape DLP checking."""
        if isinstance(obj, str):
            if obj:
                yield obj
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(k, str) and k:
                    yield k
                yield from McpProtocolService._iter_payload_strings(v)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                yield from McpProtocolService._iter_payload_strings(item)

    def _apply_envelope_dlp(self, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        """Run outbound DLP on both raw unescaped leaf strings AND the full serialized MCP response envelope."""
        all_dlp_secrets = self._all_dlp_secrets()
        try:
            for raw_str in self._iter_payload_strings(payload):
                check_outbound_dlp(raw_str, extra_secrets=all_dlp_secrets)
            check_outbound_dlp(json.dumps(payload, ensure_ascii=False), extra_secrets=all_dlp_secrets)
            return payload, False
        except SensitiveLeakError as exc:
            return {"ok": False, "error_type": "sensitive_leak", "error": str(exc)}, True

    _SAFE_PREVIEW_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})

    def _validate_safe_preview_paths(self, raw_paths: List[str]) -> List[str]:
        """Validate plugin preview image paths against whitelisted local preview directories before returning to MCP."""
        if not raw_paths:
            return []
        data_root = self._config_manager.data_dir.resolve()
        allowed_roots = [
            *((data_root / path).resolve() for f in agent_features() for path in f.preview_dirs),
            (data_root / "plugins").resolve(),
        ]
        if self._plugin_runtime is not None:
            plugins_root = self._plugin_runtime.plugins_root.resolve()
            if plugins_root not in allowed_roots:
                allowed_roots.append(plugins_root)
        valid: List[str] = []
        seen: set[str] = set()
        for item in raw_paths[:4]:
            raw_str = str(item or "").strip()
            if not raw_str:
                continue
            try:
                raw_p = Path(raw_str)
                if raw_p.is_symlink():
                    continue
                resolved = raw_p.resolve(strict=True)
                if not resolved.is_file():
                    continue
                if resolved.suffix.lower() not in self._SAFE_PREVIEW_IMAGE_EXTS:
                    continue
                if not any(resolved.is_relative_to(root) for root in allowed_roots):
                    continue
                posix_str = resolved.as_posix()
                if posix_str not in seen:
                    seen.add(posix_str)
                    valid.append(posix_str)
            except OSError:
                continue
        return valid

    def _format_top_level_plugin_result(
        self,
        tool_name: str,
        res: PluginToolResult,
    ) -> List[types.TextContent | types.ImageContent]:
        if not res.ok:
            err_payload: Dict[str, Any] = (
                dict(res.data) if res.data else {"ok": False, "error": res.error or f"调用 {tool_name} 失败。"}
            )
            checked_err, _ = self._apply_envelope_dlp(err_payload)
            return self._json_result(checked_err)

        payload: Dict[str, Any] = dict(res.data) if res.data else {"ok": True, "text": res.text}
        checked_payload, dlp_blocked = self._apply_envelope_dlp(payload)
        if dlp_blocked:
            return self._json_result(checked_payload)

        safe_previews = self._validate_safe_preview_paths(res.preview_paths)
        if safe_previews:
            checked_payload = dict(checked_payload)
            checked_payload["read_file_path"] = safe_previews[0]
            if len(safe_previews) > 1:
                checked_payload["preview_paths"] = safe_previews

        images = [
            types.ImageContent(
                type="image",
                data=base64.b64encode(img_bytes).decode("ascii"),
                mimeType=mime,
            )
            for img_bytes, mime in res.images[:4]
        ]
        return self._build_content_list(checked_payload, images)

    def _resolve_top_level_session_binding(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
    ) -> Tuple[str, str, str]:
        """Resolve concrete (session_id, display_name, batch_id) for a top-level plugin tool call."""
        batch_id_hint = str(args.get("batch_id") or "").strip() if isinstance(args.get("batch_id"), str) else ""
        session_id = str(args.get("session_id") or "").strip() if isinstance(args.get("session_id"), str) else ""
        b_obj = runtime.get_batch(batch_id_hint) if batch_id_hint else None
        if not session_id and b_obj is not None:
            allowed_sids = [
                sid for sid in b_obj.session_watermarks if self._session_allowed_for_grant(grant, runtime, sid)
            ]
            if len(allowed_sids) == 1:
                session_id = allowed_sids[0]
        if not session_id:
            grant_sids = parse_grant_allowed_sids(grant)
            if len(grant_sids) == 1:
                session_id = next(iter(grant_sids))
        display_name = session_id
        if session_id and b_obj is not None:
            display_name = b_obj.session_names.get(session_id, session_id)
        return session_id, display_name, batch_id_hint

    async def _handle_top_level_plugin_tool(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        tool_name: str,
        args: Dict[str, Any],
        *,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> List[types.TextContent | types.ImageContent]:
        if cancel_event is not None and cancel_event.is_set():
            return self._json_result({"ok": False, "cancelled": True, "error": "请求已取消。"})
        if self._plugin_runtime is None:
            return self._json_result({"ok": False, "error": "插件运行时未启用。"})

        session_id, display_name, batch_id_hint = self._resolve_top_level_session_binding(grant, runtime, args)
        pre_epoch = 0
        if session_id:
            if not self._session_allowed_for_grant(grant, runtime, session_id):
                return self._json_result({"ok": False, "error": "目标会话不在当前授权或 Focus 组允许范围内。"})
            if self._is_private_cross_session_blocked(grant, runtime, session_id, batch_id=batch_id_hint):
                return self._json_result(
                    {
                        "ok": False,
                        "error_type": "cross_session_denied",
                        "error": "安全隔离：禁止跨会话操作私聊会话。",
                    }
                )
            pre_epoch = runtime.clear_epoch(session_id)
            if batch_id_hint:
                b_obj = runtime.get_batch(batch_id_hint)
                if b_obj is not None and b_obj.session_clear_epochs.get(session_id, pre_epoch) != pre_epoch:
                    return self._json_result(
                        {
                            "ok": False,
                            "clear_context_triggered": True,
                            "rotate_context": True,
                            "error": "目标会话刚刚执行了 /clear 清理上下文，已取消插件工具调用。",
                        }
                    )

        def _is_still_allowed() -> bool:
            if cancel_event is not None and cancel_event.is_set():
                return False
            if session_id and runtime.clear_epoch(session_id) != pre_epoch:
                return False
            return True

        view = self._build_batch_context_view(grant, runtime, cancel_event=cancel_event)
        res = await self._plugin_runtime.call_top_level_tool(
            tool_name=tool_name,
            arguments=args,
            grant_id=grant.grant_id,
            session_id=session_id,
            display_name=display_name,
            allow_send=grant.allow_send,
            batch_id=batch_id_hint,
            is_still_allowed=_is_still_allowed,
            batch_view=view,
        )
        if (
            res.ok
            and isinstance(res.data, dict)
            and res.data.pop("_settle_batch", False)
            and batch_id_hint
            and session_id
            and runtime.clear_epoch(session_id) == pre_epoch
        ):
            b_obj = runtime.get_batch(batch_id_hint)
            if b_obj is not None and session_id in b_obj.session_watermarks and not runtime.is_batch_settled(batch_id_hint):
                await runtime.acknowledge_sessions({session_id: int(b_obj.session_watermarks[session_id])})
                runtime.mark_batch_settled(batch_id_hint)
                self._wait_delivery.invalidate_batch(batch_id_hint)
                res.data["batch_settled"] = True
        return self._format_top_level_plugin_result(tool_name, res)

    def _find_message_session_sync(self, msg_id: str) -> Optional[str]:
        with self._db.session(auto_commit=False) as session:
            rec = session.exec(
                select(MessageRecord)
                .where(MessageRecord.platform_msg_id == msg_id)
                .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
            ).first()
            return rec.session_id if rec is not None else None

    def _sender_in_group_session_sync(self, session_id: str, user_id: str) -> bool:
        with self._db.session(auto_commit=False) as session:
            rec = session.exec(
                select(MessageRecord.id).where(
                    MessageRecord.session_id == session_id,
                    MessageRecord.sender_id == user_id,
                )
            ).first()
            return rec is not None

    async def _execute_side_effects(
        self,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        args: Dict[str, Any],
        *,
        batch: Optional[FocusBatch] = None,
    ) -> Dict[str, Any]:
        cfg = self._config_manager.config
        receipts: Dict[str, Any] = {"reactions": [], "poke": None}
        batch_id_val = batch.batch_id if batch is not None else str(args.get("batch_id") or "")

        reactions = args.get("reactions")
        if isinstance(reactions, list) and reactions:
            batch_msg_sid = {
                ev.platform_msg_id: ev.session_id
                for ev in (batch.events if batch is not None else ())
                if ev.platform_msg_id
            }
            for item in reactions[:5]:
                if not isinstance(item, dict):
                    continue
                msg_id = str(item.get("message_id") or "").strip()
                emoji_id = str(item.get("emoji_id") or "").strip()
                set_like = bool(item.get("set", True))
                if not msg_id or not emoji_id:
                    continue
                if not (grant.allow_reactions and cfg.modules.reactions_enabled):
                    receipts["reactions"].append({"message_id": msg_id, "emoji_id": emoji_id, "ok": False, "error": "贴表情未启用"})
                    continue
                msg_sid = batch_msg_sid.get(msg_id)
                if msg_sid is None:
                    msg_sid = await asyncio.to_thread(self._find_message_session_sync, msg_id)
                if (
                    not msg_sid
                    or (batch is not None and msg_sid not in batch.session_watermarks)
                    or not self._session_allowed_for_grant(grant, runtime, msg_sid)
                    or self._is_private_cross_session_blocked(grant, runtime, msg_sid, batch_id=batch_id_val)
                ):
                    receipts["reactions"].append(
                        {"message_id": msg_id, "emoji_id": emoji_id, "ok": False, "error": "消息不属于当前授权批次允许的会话范围"}
                    )
                    continue
                try:
                    await self._onebot.set_msg_emoji_like(msg_id, emoji_id, set_like=set_like)
                    receipts["reactions"].append({"message_id": msg_id, "emoji_id": emoji_id, "set": set_like, "ok": True})
                except OneBotError as exc:
                    receipts["reactions"].append({"message_id": msg_id, "emoji_id": emoji_id, "ok": False, "error": str(exc)})

        poke = args.get("poke")
        if isinstance(poke, dict):
            psid = str(poke.get("session_id") or "").strip()
            puid = str(poke.get("user_id") or "").strip()
            if psid:
                if not (grant.allow_poke and cfg.modules.poke_enabled):
                    receipts["poke"] = {"ok": False, "error": "戳一戳未启用"}
                elif batch is not None and psid not in batch.session_watermarks:
                    receipts["poke"] = {"ok": False, "error": "戳一戳目标会话不在当前批次范围内"}
                elif not self._session_allowed_for_grant(grant, runtime, psid):
                    receipts["poke"] = {"ok": False, "error": "目标会话不在当前授权或 Focus 组允许范围内"}
                elif self._is_private_cross_session_blocked(grant, runtime, psid, batch_id=batch_id_val):
                    receipts["poke"] = {"ok": False, "error": "安全隔离：当前批次不允许跨会话戳私聊用户"}
                else:
                    try:
                        _, chat_type, target_id = parse_session_id(psid)
                    except ValueError:
                        receipts["poke"] = {"ok": False, "error": f"无效的会话 ID: {psid!r}"}
                    else:
                        if chat_type == "private":
                            if puid and puid != target_id:
                                receipts["poke"] = {"ok": False, "error": "私聊戳一戳 user_id 与目标私聊会话不一致"}
                            else:
                                try:
                                    await self._onebot.send_poke(user_id=target_id, group_id="")
                                    receipts["poke"] = {"ok": True, "session_id": psid, "user_id": target_id}
                                except OneBotError as exc:
                                    receipts["poke"] = {"ok": False, "error": str(exc)}
                        elif not puid:
                            receipts["poke"] = {"ok": False, "error": "群聊戳一戳必须指定 user_id"}
                        elif target_id in cfg.modules.poke_blacklist_groups:
                            receipts["poke"] = {"ok": False, "error": "该群在戳一戳黑名单内"}
                        else:
                            in_batch = any(
                                ev.session_id == psid and ev.sender_id == puid
                                for ev in (batch.events if batch is not None else ())
                            )
                            in_group = in_batch or await asyncio.to_thread(
                                self._sender_in_group_session_sync, psid, puid
                            )
                            if not in_group:
                                receipts["poke"] = {"ok": False, "error": "目标用户不在当前群会话已知发言成员内"}
                            else:
                                try:
                                    await self._onebot.send_poke(user_id=puid, group_id=target_id)
                                    receipts["poke"] = {"ok": True, "session_id": psid, "user_id": puid}
                                except OneBotError as exc:
                                    receipts["poke"] = {"ok": False, "error": str(exc)}

        return receipts

    @staticmethod
    def _compact_wait_budget_for_envelope(envelope_shell: Dict[str, Any]) -> int:
        overhead = measure_mcp_json_bytes(envelope_shell)
        return max(2048, COMPACT_MAX_TEXT_BYTES - overhead)

    def _record_delivered_session_prompts(
        self,
        scope_key: Tuple[str, str],
        chat_prompt: Any,
    ) -> None:
        if not isinstance(chat_prompt, dict):
            return
        cp_map = chat_prompt.get("chat_prompts")
        if not isinstance(cp_map, dict) or not cp_map:
            return
        if scope_key not in self._delivered_session_prompts and len(self._delivered_session_prompts) >= 256:
            self._delivered_session_prompts.pop(next(iter(self._delivered_session_prompts)), None)
        bucket = self._delivered_session_prompts.setdefault(scope_key, {})
        for sid, prompt_val in cp_map.items():
            sid_s = str(sid or "").strip()
            txt = str(prompt_val or "").strip()
            if sid_s and txt:
                bucket[sid_s] = sha256(txt.encode("utf-8")).hexdigest()[:16]

    def _update_conversation_note(self, grant_id: str, sid: str, value: Any) -> None:
        # This is untrusted background from a delivered turn, never an instruction or a task.
        key = (grant_id, sid)
        if not isinstance(value, dict) or set(value) - {"topic", "agreed", "pending"}:
            return
        if any(not isinstance(v, str) or len(v) > 80 for v in value.values()):
            return
        note = {k: " ".join(v.split()) for k, v in value.items() if v.strip()}
        if not note:
            self._conversation_notes.pop(key, None)
            return
        try:
            self._enforce_outbound_dlp(*note.values())
        except SensitiveLeakError:
            return
        now = time.monotonic()
        for old in [k for k, (expires, _) in self._conversation_notes.items() if expires <= now]:
            self._conversation_notes.pop(old, None)
        self._conversation_notes[key] = (now + 6 * 3600, note)

    def _reset_channel_handoff_state(self, scope_key: Tuple[str, str]) -> None:
        """Reset per-channel private handoff and delivered profile tracking on new window / rotate / clear."""
        self._handed_off_sids.pop(scope_key, None)
        gid, scope_str = scope_key
        for key in [k for k in self._delivered_profiles if k[0] == gid and k[1] == scope_str]:
            self._delivered_profiles.pop(key, None)
        for key in [k for k in self._pending_continuation_commits if k[0] == gid and self._pending_continuation_commits[k].get("scope_key") == scope_key]:
            self._pending_continuation_commits.pop(key, None)
        for key in [k for k in self._private_event_seqs if k[0] == gid and k[1] == scope_str]:
            self._private_event_seqs.pop(key, None)

    @staticmethod
    def _is_dedicated_private_channel(
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        sid: str,
        scope_sid: str,
        scope_type: str,
    ) -> bool:
        if scope_sid == sid or scope_type == "private":
            return True
        if grant.allowed_chat_type.strip().lower() == "private":
            return True
        allowed_sids = parse_grant_allowed_sids(grant)
        if allowed_sids == {sid}:
            return True
        return infer_focus_group_chat_type(runtime) == "private"

    def _filter_channel_profiles(
        self,
        pre_injections: Dict[str, Any],
        *,
        grant_id: str,
        scope_key: Tuple[str, str],
        handoff_sids: set[str],
        private_seqs: Dict[str, int],
    ) -> List[Tuple[str, str, str, int]]:
        """Apply per-channel profile dedup and periodic private refresh without prematurely recording delivery."""
        raw_profiles = pre_injections.get("person_profiles")
        if not isinstance(raw_profiles, list) or not raw_profiles:
            return []
        scope_str = scope_key[1]
        kept: List[Dict[str, Any]] = []
        pending: List[Tuple[str, str, str, int]] = []
        for item in raw_profiles:
            if not isinstance(item, dict):
                continue
            p_sid = str(item.get("session_id") or "").strip()
            pid = str(item.get("person_id") or "").strip()
            wire_item = {k: v for k, v in item.items() if k != "session_id"}
            if not pid:
                kept.append(wire_item)
                continue
            prof_sig = sha256(
                json.dumps(wire_item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:16]
            is_priv = p_sid in private_seqs
            cur_seq = private_seqs.get(p_sid, 0)
            cache_key = (grant_id, scope_str, p_sid, pid)
            prev = self._delivered_profiles.get(cache_key)
            force_emit = p_sid in handoff_sids
            periodic_refresh = (
                is_priv and prev is not None and (cur_seq - prev[1]) >= _PRIVATE_PROFILE_REFRESH_BATCHES
            )
            if force_emit or prev is None or prev[0] != prof_sig or periodic_refresh:
                kept.append(wire_item)
                pending.append((p_sid, pid, prof_sig, cur_seq))
        if kept:
            pre_injections["person_profiles"] = kept
        else:
            pre_injections.pop("person_profiles", None)
        return pending

    def _commit_delivered_profiles_and_handoffs(
        self,
        payload: Dict[str, Any],
        *,
        grant_id: str,
        scope_key: Tuple[str, str],
        pending_profiles: List[Tuple[str, str, str, int]],
        handoff_sids: set[str],
        batch_id: str = "",
    ) -> Tuple[List[Tuple[str, str, str, int]], set[str]]:
        """Record delivered profiles and completed private handoffs on page 1 and continuation pages."""
        scope_str = scope_key[1]
        remaining_profiles: List[Tuple[str, str, str, int]] = []
        if pending_profiles:
            page_pre = payload.get("pre_injections")
            page_profs = page_pre.get("person_profiles") if isinstance(page_pre, dict) else None
            delivered_pids = {
                str(p.get("person_id") or "").strip()
                for p in (page_profs if isinstance(page_profs, list) else [])
                if isinstance(p, dict)
            }
            for item in pending_profiles:
                p_sid, pid, prof_sig, cur_seq = item
                if pid in delivered_pids:
                    cache_key = (grant_id, scope_str, p_sid, pid)
                    if cache_key not in self._delivered_profiles and len(self._delivered_profiles) >= 512:
                        self._delivered_profiles.pop(next(iter(self._delivered_profiles)), None)
                    self._delivered_profiles[cache_key] = (prof_sig, cur_seq)
                else:
                    remaining_profiles.append(item)
        remaining_handoffs: set[str] = set(handoff_sids)
        if handoff_sids:
            page_sessions = payload.get("sessions")
            delivered_sids = {
                str(s.get("session_id") or "").strip()
                for s in (page_sessions if isinstance(page_sessions, list) else [])
                if isinstance(s, dict) and ("recent_dialogue" in s or "recent_timeline" in s)
            }
            confirmed = handoff_sids & delivered_sids
            if confirmed:
                if scope_key not in self._handed_off_sids and len(self._handed_off_sids) >= 256:
                    self._handed_off_sids.pop(next(iter(self._handed_off_sids)), None)
                self._handed_off_sids.setdefault(scope_key, set()).update(confirmed)
                remaining_handoffs -= confirmed
        if (
            batch_id
            and (remaining_profiles or remaining_handoffs)
            and isinstance(payload.get("continuation"), dict)
            and payload["continuation"].get("has_more") is True
        ):
            cont_key = (grant_id, batch_id)
            if cont_key not in self._pending_continuation_commits and len(self._pending_continuation_commits) >= 256:
                self._pending_continuation_commits.pop(next(iter(self._pending_continuation_commits)), None)
            self._pending_continuation_commits[cont_key] = {
                "scope_key": scope_key,
                "pending_profiles": remaining_profiles,
                "handoff_sids": remaining_handoffs,
            }
        return remaining_profiles, remaining_handoffs

    async def _render_wait_outcome(
        self,
        *,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        batch: Optional[FocusBatch],
        known_prompt_version: str,
        compact: bool = False,
        scope_sid: str = "",
        scope_type: str = "",
        consume_rotation: bool = True,
        max_wait_bytes: int = COMPACT_MAX_TEXT_BYTES,
        session_epoch: int = 0,
    ) -> Tuple[Dict[str, Any], List[types.ImageContent]]:
        cfg = self._config_manager.config
        current_ver = cfg.prompt_version()
        include_prompt = known_prompt_version not in (current_ver, "skip")
        scope_key = (grant.grant_id, scope_sid or scope_type or "all")

        def _clear_scope_expr_state() -> None:
            if scope_sid:
                self._channel_delivered_expr_ids.pop((grant.grant_id, scope_sid), None)
                self._delivered_expr_state.pop((grant.grant_id, scope_sid), None)
            else:
                type_marker = f":{scope_type}:" if scope_type in ("group", "private") else ""
                for k in [
                    k
                    for k in self._channel_delivered_expr_ids
                    if k[0] == grant.grant_id and (not type_marker or type_marker in k[1])
                ]:
                    self._channel_delivered_expr_ids.pop(k, None)
                for k in [
                    k
                    for k in self._delivered_expr_state
                    if k[0] == grant.grant_id and (not type_marker or type_marker in k[1])
                ]:
                    self._delivered_expr_state.pop(k, None)

        def _clear_scope_delta_state() -> None:
            for k in [k for k in self._delivered_dialogue_db_ids if k[0] == grant.grant_id and k[1] == scope_key[1]]:
                self._delivered_dialogue_db_ids.pop(k, None)
            for k in [k for k in self._delivered_pre_inj_hashes if k[0] == grant.grant_id and k[1] == scope_key[1]]:
                self._delivered_pre_inj_hashes.pop(k, None)

        epoch_changed = session_epoch > 0 and self._scope_session_epochs.get(scope_key) != session_epoch
        if session_epoch > 0:
            self._scope_session_epochs[scope_key] = session_epoch
        was_prompt_deferred = scope_key in self._prompt_deferred_scopes
        if (known_prompt_version == "" and not was_prompt_deferred) or epoch_changed:
            self._delivered_plugin_catalog_ver.pop(scope_key, None)
            self._delivered_session_prompts.pop(scope_key, None)
            self._reset_channel_handoff_state(scope_key)
            _clear_scope_expr_state()
            _clear_scope_delta_state()
        elif was_prompt_deferred:
            self._prompt_deferred_scopes.discard(scope_key)
        clear_rotated = (
            runtime.consume_context_rotation(scope_sid=scope_sid, scope_type=scope_type)
            if consume_rotation
            else False
        )
        now_mono = time.monotonic()
        if clear_rotated:
            self._prompt_deferred_scopes.discard(scope_key)
            self._delivered_plugin_catalog_ver.pop(scope_key, None)
            self._delivered_session_prompts.pop(scope_key, None)
            self._reset_channel_handoff_state(scope_key)
            _clear_scope_expr_state()
            _clear_scope_delta_state()
            # Drop pre-clear events if /clear arrived between wait_for_batch and rendering
            if batch is not None:
                kept_sids = {
                    sid
                    for sid in batch.session_watermarks
                    if batch.session_clear_epochs.get(sid, 0) == runtime.clear_epoch(sid)
                }
                if not kept_sids:
                    batch = None

        def _is_sid_allowed(sid: str) -> bool:
            return self._session_allowed_for_grant(grant, runtime, sid)

        focus_ct = infer_focus_group_chat_type(runtime)
        eff_scope_ct = (
            grant.allowed_chat_type.strip().lower()
            if grant.allowed_chat_type.strip().lower() in ("group", "private")
            else (scope_type if scope_type in ("group", "private") else (focus_ct or "all"))
        )
        if eff_scope_ct == "all" and scope_sid:
            try:
                _p, parsed_ct, _t = parse_session_id(scope_sid)
                if parsed_ct in ("group", "private"):
                    eff_scope_ct = parsed_ct
            except ValueError:
                pass

        if batch is None:
            if compact:
                idle_payload: Dict[str, Any] = {"status": "idle"}
                if runtime.paused:
                    idle_payload["paused"] = True
                if clear_rotated:
                    idle_payload["rotate_context"] = True
                    idle_payload["clear_context_triggered"] = True
                if include_prompt:
                    idle_payload["prompt_version"] = current_ver
                    idle_payload["chat_prompt"] = self._wait_delivery.resolve_chat_prompt(
                        cfg,
                        current_ver=current_ver,
                        known_ver=known_prompt_version,
                        grant_chat_type=grant.allowed_chat_type,
                        focus_chat_type=focus_ct,
                        scope_sid=scope_sid,
                        scope_type=scope_type,
                        is_session_allowed=_is_sid_allowed,
                        compact=True,
                    )
                is_private_scope = (scope_type == "private") or (":private:" in scope_sid)
                if (
                    not idle_payload.get("rotate_context")
                    and not is_private_scope
                    and self._learning is not None
                    and cfg.learning.llm_executor in ("agent", "hybrid")
                    and (self._last_bg_hint_at is None or now_mono - self._last_bg_hint_at >= _BG_HINT_COOLDOWN_SECONDS)
                ):
                    bg_count = await self._learning.count_available_tasks()
                    if bg_count > 0:
                        self._last_bg_hint_at = now_mono
                        idle_payload["bg_backlog_count"] = bg_count
                idle_chat_prompt = idle_payload.get("chat_prompt")
                idle_payload = self._wait_delivery.fit_compact_wait_payload(
                    idle_payload,
                    grant_id=grant.grant_id,
                    bound_sids=([scope_sid] if scope_sid else ()),
                    bound_scope_type=eff_scope_ct,
                    max_bytes=max_wait_bytes,
                )
                if idle_payload.get("prompt_deferred"):
                    self._prompt_deferred_scopes.add(scope_key)
                elif not idle_payload.get("rotate_context"):
                    self._record_delivered_session_prompts(scope_key, idle_chat_prompt)
                return idle_payload, []
            payload: Dict[str, Any] = {
                "status": "idle",
                "group_id": runtime.group_id,
                "group_name": runtime.config.name,
                "paused": runtime.paused,
                "prompt_version": current_ver,
                "next_call": "当前无新消息，请继续调用 wait_events 等待新事件。",
            }
            if clear_rotated:
                payload["rotate_context"] = True
                payload["clear_context_triggered"] = True
            if include_prompt:
                payload["chat_prompt"] = self._wait_delivery.resolve_chat_prompt(
                    cfg,
                    current_ver=current_ver,
                    known_ver=known_prompt_version,
                    grant_chat_type=grant.allowed_chat_type,
                    focus_chat_type=focus_ct,
                    scope_sid=scope_sid,
                    scope_type=scope_type,
                    is_session_allowed=_is_sid_allowed,
                    compact=False,
                )
            return payload, []

        allowed_events = [ev for ev in batch.events if self._session_allowed_for_grant(grant, runtime, ev.session_id)]
        if not allowed_events:
            return {"status": "idle"}, []
        if len(allowed_events) != len(batch.events):
            batch = FocusBatch(
                batch_id=batch.batch_id,
                group_id=batch.group_id,
                created_at=batch.created_at,
                expires_at=batch.expires_at,
                events=allowed_events,
                session_watermarks={
                    sid: wm for sid, wm in batch.session_watermarks.items() if self._session_allowed_for_grant(grant, runtime, sid)
                },
                session_names={
                    sid: nm for sid, nm in batch.session_names.items() if self._session_allowed_for_grant(grant, runtime, sid)
                },
                session_clear_epochs={
                    sid: ep
                    for sid, ep in batch.session_clear_epochs.items()
                    if self._session_allowed_for_grant(grant, runtime, sid)
                },
            )

        t_render_start = time.monotonic()
        t_render_wall = time.time()
        all_images: List[Tuple[InboundEvent, InboundImage]] = []
        for ev in batch.events:
            for img in ev.images:
                all_images.append((ev, img))

        known_emoji_descs: Dict[str, str] = {}
        if self._emoji is not None and cfg.visual.inline_known_emoji_description and all_images:
            pre_emoji_hashes = [img.sha256 for _, img in all_images if img.is_emoji and img.sha256]
            if pre_emoji_hashes:
                known_emoji_descs.update(
                    await asyncio.to_thread(self._emoji.get_known_descriptions_by_hashes_sync, pre_emoji_hashes)
                )

        image_contents: List[types.ImageContent] = []
        image_index_by_obj: Dict[int, int] = {}
        if grant.allow_images and cfg.visual.pass_images_to_mcp and all_images:
            to_prepare = [
                img
                for _, img in all_images
                if not (cfg.visual.inline_known_emoji_description and img.is_emoji and img.sha256 in known_emoji_descs)
            ]
            prepared = await self._image_pipeline.prepare_for_mcp(to_prepare, respect_visual_style=True)
            if self._emoji is not None and cfg.visual.inline_known_emoji_description and prepared:
                post_emoji_hashes = [
                    img.sha256
                    for img, _ in prepared
                    if img.is_emoji and img.sha256 and img.sha256 not in known_emoji_descs
                ]
                if post_emoji_hashes:
                    known_emoji_descs.update(
                        await asyncio.to_thread(self._emoji.get_known_descriptions_by_hashes_sync, post_emoji_hashes)
                    )
            for img, asset in prepared:
                if cfg.visual.inline_known_emoji_description and img.is_emoji and img.sha256 in known_emoji_descs:
                    continue
                idx = len(image_contents)
                image_index_by_obj[id(img)] = idx
                image_contents.append(
                    types.ImageContent(type="image", data=asset.base64_data, mimeType=asset.mime_type)
                )

        captions_by_ev_img: Dict[Tuple[str, str], str] = {}
        if self._memory is not None and all_images:
            has_local_vlm = (
                cfg.memory.llm_executor in ("api", "hybrid")
                and self._llm is not None
                and self._llm.is_task_configured("vlm")
            )
            wait_budget = float(cfg.visual.wait_image_recognize_max_time) if has_local_vlm else 0.0
            deadline_cap = time.monotonic() + wait_budget if wait_budget > 0 else 0.0
            for img_ev, img in all_images:
                if img.is_emoji or not img.sha256:
                    continue
                if img_ev.event_kind == "proactive" and self._plugin_runtime is not None and any(
                    m.captioned_sender and m.captioned_sender == img_ev.sender_id
                    for m in self._plugin_runtime.session_modes
                ):
                    continue
                cap_key = (img_ev.session_id, img.sha256)
                cached = self._memory.get_cached_image_caption(img.sha256, session_id=img_ev.session_id)
                if cached:
                    captions_by_ev_img[cap_key] = cached
                elif wait_budget > 0:
                    rem = deadline_cap - time.monotonic()
                    if rem > 0.05:
                        got = await self._memory.wait_for_image_caption(img.sha256, rem, session_id=img_ev.session_id)
                        if got:
                            captions_by_ev_img[cap_key] = got

        grouped: Dict[str, Dict[str, Any]] = {}
        for ev in batch.events:
            entry = grouped.get(ev.session_id)
            if entry is None:
                eff_talk, talk_source = resolve_effective_talk_value(cfg.reply_timing, ev.session_id)
                if compact:
                    entry = {
                        "session_id": ev.session_id,
                        "display_name": batch.session_names.get(ev.session_id, ev.display_name or ev.session_id),
                        "chat_type": ev.chat_type,
                        "talk_value": round(eff_talk, 2),
                        "events": [],
                    }
                else:
                    entry = {
                        "session_id": ev.session_id,
                        "display_name": batch.session_names.get(ev.session_id, ev.display_name or ev.session_id),
                        "chat_type": ev.chat_type,
                        "watermark": batch.session_watermarks.get(ev.session_id, ev.focus_seq),
                        "talk_guidance": {
                            "effective_talk_value": round(eff_talk, 3),
                            "source": talk_source,
                            "mentioned_bot_reply": cfg.reply_timing.mentioned_bot_reply,
                            "inevitable_at_reply": cfg.reply_timing.inevitable_at_reply,
                        },
                        "events": [],
                    }
                grouped[ev.session_id] = entry
            ev_text = ev.plain_text
            image_refs = []
            for img in ev.images:
                ref: Dict[str, Any] = {
                    "index": img.index,
                    "is_emoji": img.is_emoji,
                    "sha256": (img.sha256[:16] if compact else img.sha256),
                }
                if not compact or not (img.sha256 in known_emoji_descs or (ev.session_id, img.sha256) in captions_by_ev_img):
                    if img.summary:
                        ref["summary"] = img.summary
                if img.is_emoji and img.sha256 and img.sha256 in known_emoji_descs:
                    desc = known_emoji_descs[img.sha256]
                    ref["known_description"] = desc
                    updated_text = re.sub(
                        rf"\[表情包#{img.index}(?:\s+[^\]]*)?\]",
                        lambda _m, d=desc: f"[表情包: {d}]",
                        ev_text,
                    )
                    if updated_text == ev_text and img.summary and f"[表情:{img.summary}]" in ev_text:
                        updated_text = ev_text.replace(f"[表情:{img.summary}]", f"[表情包: {desc}]", 1)
                    ev_text = updated_text
                if img.sha256 and (ev.session_id, img.sha256) in captions_by_ev_img:
                    ref["caption"] = captions_by_ev_img[(ev.session_id, img.sha256)]
                if id(img) in image_index_by_obj:
                    ref["image_index"] = image_index_by_obj[id(img)]
                image_refs.append(ref)
            ev_payload: Dict[str, Any] = {
                "sender_id": ev.sender_id,
                "sender_name": ev.sender_card or ev.sender_name or ev.sender_id,
                "text": ev_text,
                "timestamp": ev.timestamp,
            }
            if not compact:
                ev_payload["seq"] = ev.focus_seq
                ev_payload["event_kind"] = ev.event_kind
            elif ev.event_kind != "message":
                ev_payload["event_kind"] = ev.event_kind
            if not ev.is_notify and ev.event_kind == "message" and ev.platform_msg_id:
                ev_payload["msg_id"] = ev.platform_msg_id
            if ev.is_notify:
                ev_payload["is_notify"] = True
            if ev.event_kind == "schedule":
                ev_payload["schedule_event"] = True
                sched_data = (
                    ev.segments[0].get("data", {})
                    if ev.segments and isinstance(ev.segments[0], dict) and isinstance(ev.segments[0].get("data"), dict)
                    else {}
                )
                creator_uid = str(sched_data.get("creator_user_id") or "").strip()
                creator_name = str(sched_data.get("creator_name") or "").strip()
                if creator_uid:
                    ev_payload["schedule_creator_user_id"] = creator_uid
                if creator_name:
                    ev_payload["schedule_creator_name"] = creator_name
                if entry["chat_type"] == "group" and creator_uid and cfg.reply_timing.enable_reply_at:
                    ev_payload["auto_at_creator"] = True
            if ev.event_kind == "proactive":
                ev_payload["proactive_event"] = True
            if ev.is_at_bot:
                ev_payload["is_at_bot"] = True
            if ev.reply_to_msg_id:
                ev_payload["reply_to_msg_id"] = ev.reply_to_msg_id
            if image_refs:
                ev_payload["image_refs"] = image_refs
            if ev.forward_ids:
                ev_payload["forward_ids"] = ev.forward_ids
            if ev.files:
                ev_payload["file_refs"] = [
                    {
                        "file_id": f.record_id or f.file_id,
                        "platform_file_id": f.file_id,
                        "file_name": f.file_name,
                        "byte_size": f.byte_size,
                        "has_local_file": bool(f.local_path),
                    }
                    for f in ev.files
                ]
            if ev.audios:
                audio_refs = [
                    {
                        "index": a.index,
                        "audio_path": a.local_path,
                        "transcript": a.transcript,
                    }
                    for a in ev.audios
                    if a.local_path
                ]
                if audio_refs:
                    ev_payload["audio_refs"] = audio_refs
            entry["events"].append(ev_payload)

        alt_styles = [s.strip() for s in cfg.personality.multiple_reply_style if s.strip()]
        anti_cfg = cfg.post_process.anti_slop
        batch_gate_meta: Dict[str, Tuple[GateClass, str]] = {}
        session_dialogue_ctx: Dict[str, Tuple[str, set[str], bool, bool]] = {}
        handoff_sids: set[str] = set()
        private_seqs: Dict[str, int] = {}
        handed_set = self._handed_off_sids.get(scope_key, set())
        for sid, entry in grouped.items():
            session_non_self = [
                ev
                for ev in batch.events
                if ev.session_id == sid and not ev.is_self and not ev.is_notify and ev.event_kind == "message"
            ]
            is_group_chat = entry["chat_type"] == "group"
            if batch.bridge_epoch and sid == scope_sid:
                if is_group_chat and cfg.reply_timing.group_continue_chat:
                    entry["group_continue_chat"] = True
                elif not is_group_chat:
                    idle = any(
                        ev.event_kind == "proactive" and (
                            ev.sender_id == "proactive"
                            or (self._plugin_runtime is not None and self._plugin_runtime.is_idle_sender(ev.sender_id))
                        )
                        for ev in batch.events
                    )
                    await self._offer_interest(
                        entry, grant.grant_id, sid, " ".join(ev.pure_text or ev.plain_text for ev in session_non_self), idle=idle
                    )
            is_lightweight = self._is_lightweight_private_chat(cfg, sid)
            if is_lightweight:
                entry["lightweight_mode"] = True
            delivery_notices = self._delivery_pacer.pop_notices(sid)
            if delivery_notices:
                entry["delivery_notices"] = delivery_notices
            if not is_group_chat:
                pseq_key = (grant.grant_id, scope_key[1], sid)
                if pseq_key not in self._private_event_seqs and len(self._private_event_seqs) >= 256:
                    self._private_event_seqs.pop(next(iter(self._private_event_seqs)), None)
                next_seq = self._private_event_seqs.get(pseq_key, 0) + 1
                self._private_event_seqs[pseq_key] = next_seq
                private_seqs[sid] = next_seq
                if not is_lightweight and sid not in handed_set:
                    handoff_sids.add(sid)
            if anti_cfg.enabled and anti_cfg.radar_enabled and not self._anti_slop_radar.is_warmed_up(sid):
                hist_turns = await asyncio.to_thread(self._load_radar_warmup_sync, sid, anti_cfg.window_turns)
                self._anti_slop_radar.warmup_from_history(sid, hist_turns)
            gate_cls, gate_reason = classify_batch_gate(session_non_self, is_group=is_group_chat)
            batch_gate_meta[sid] = (gate_cls, gate_reason)
            self._anti_slop_radar.remember_batch_gate(sid, batch.batch_id, gate_cls)
            turn_posture = (
                self._anti_slop_radar.maybe_issue_turn_posture(
                    session_id=sid,
                    batch_id=batch.batch_id,
                    is_group=is_group_chat,
                    gate_class=gate_cls,
                    cfg=anti_cfg,
                )
                if anti_cfg.enabled
                else None
            )
            if turn_posture is not None:
                entry["turn_posture"] = turn_posture
            target_msg_id = (
                session_non_self[-1].platform_msg_id
                if (not is_group_chat and session_non_self)
                else ""
            )
            last_msg_id = next(
                (
                    ev.platform_msg_id
                    for ev in reversed(batch.events)
                    if ev.session_id == sid and ev.event_kind == "message" and not ev.is_notify and ev.platform_msg_id
                ),
                "",
            )
            batch_msg_ids = {
                ev.platform_msg_id
                for ev in batch.events
                if ev.session_id == sid and ev.event_kind == "message" and ev.platform_msg_id
            }
            if target_msg_id:
                entry["target_msg_id"] = target_msg_id
            if not compact:
                entry["replier_warm_waiting"] = self.has_warm_replier(sid)
            session_dialogue_ctx[sid] = (last_msg_id, batch_msg_ids, is_group_chat, is_lightweight)
            raw_qg = await asyncio.to_thread(
                self._compute_quote_guidance_sync,
                sid,
                is_group_chat,
                target_msg_id,
            )
            entry["quote_guidance"] = {
                "target_distance": raw_qg.get("target_distance", 0),
                "recommended": raw_qg.get("recommended", False),
            }
            if cfg.post_process.keyword_reaction.enabled and cfg.post_process.keyword_reaction.rules:
                kw_text = "\n".join(
                    (ev.pure_text or ev.plain_text).strip()
                    for ev in session_non_self
                    if (ev.pure_text or ev.plain_text).strip()
                )
                kw_prompt = build_keyword_reaction_prompt(kw_text, cfg.post_process.keyword_reaction.rules)
                if kw_prompt:
                    entry["keyword_reaction"] = kw_prompt
            if not is_lightweight:
                suppress_expr = anti_cfg.enabled and (
                    gate_cls == "PROTECTED" or (turn_posture is not None and anti_cfg.suppress_expr_on_posture)
                )
                if suppress_expr:
                    if anti_cfg.expr_exposure_decay_enabled:
                        self._expr_exposure.record_turn(sid, (), turn_key=batch.batch_id)
                else:
                    context_text = " ".join(
                        (ev.pure_text or ev.plain_text).strip()
                        for ev in session_non_self[-5:]
                        if (ev.pure_text or ev.plain_text).strip()
                    )
                    has_text_segment = any(
                        (
                            any(
                                seg.get("type") == "text" and str(seg.get("data", {}).get("text") or "").strip()
                                for seg in ev.segments
                            )
                            if ev.segments
                            else bool((ev.pure_text or ev.plain_text).strip())
                        )
                        for ev in session_non_self[-5:]
                    )
                    expr_limit = (
                        min(cfg.learning.expression_plan_limit, 2)
                        if anti_cfg.enabled
                        else cfg.learning.expression_plan_limit
                    )
                    expr_key = (grant.grant_id, sid)
                    chan_seen_map = (
                        self._channel_delivered_expr_ids.get(expr_key) if (compact and anti_cfg.enabled) else None
                    )
                    chan_seen = set(chan_seen_map.keys()) if chan_seen_map else None
                    raw_exprs = (
                        []
                        if (compact and anti_cfg.enabled and not has_text_segment)
                        else await self._select_expressions_for_reply(
                            sid,
                            context_text,
                            expr_limit,
                            apply_anti_slop=anti_cfg.enabled,
                            extra_skip_ids=chan_seen,
                        )
                    )
                    compact_exprs = [
                        f"{item['situation']} -> {item['style']}"
                        for item in raw_exprs
                        if item.get("situation") and item.get("style")
                    ]
                    expr_sig = sha256("|".join(compact_exprs).encode("utf-8")).hexdigest()[:16] if compact_exprs else ""
                    prev_expr = self._delivered_expr_state.get(expr_key)
                    delivered_ids: List[int] = []
                    if compact_exprs and prev_expr is not None and prev_expr[0] == expr_sig and prev_expr[1] < 6:
                        self._delivered_expr_state[expr_key] = (expr_sig, prev_expr[1] + 1)
                    elif compact_exprs:
                        if expr_key not in self._delivered_expr_state and len(self._delivered_expr_state) >= 256:
                            self._delivered_expr_state.pop(next(iter(self._delivered_expr_state)), None)
                        self._delivered_expr_state[expr_key] = (expr_sig, 0)
                        entry["expression_candidates"] = compact_exprs
                        delivered_ids = [int(item["id"]) for item in raw_exprs if item.get("id") is not None]
                        if compact and anti_cfg.enabled and delivered_ids:
                            if len(self._channel_delivered_expr_ids) >= 256 and expr_key not in self._channel_delivered_expr_ids:
                                self._channel_delivered_expr_ids.pop(next(iter(self._channel_delivered_expr_ids)), None)
                            seen_bucket = self._channel_delivered_expr_ids.setdefault(expr_key, {})
                            for did in delivered_ids:
                                seen_bucket.pop(did, None)
                                seen_bucket[did] = None
                            while len(seen_bucket) > 24:
                                seen_bucket.pop(next(iter(seen_bucket)), None)
                    if anti_cfg.enabled and anti_cfg.expr_exposure_decay_enabled:
                        self._expr_exposure.record_turn(sid, delivered_ids, turn_key=batch.batch_id)
            drift_cfg = (
                cfg.reply_timing.group_attention_drift
                if entry["chat_type"] == "group"
                else cfg.reply_timing.private_attention_drift
            )
            if drift_cfg.enabled:
                entry["attention_drift"] = self._format_attention_drift(drift_cfg)
            if alt_styles and cfg.personality.multiple_probability > 0 and random.random() < cfg.personality.multiple_probability:
                entry["alternate_reply_style"] = random.choice(alt_styles)

        pre_injections: Dict[str, Any] = {}
        t_hooks_start = time.monotonic()
        hook_timings_ms: Dict[str, int] = {}
        hooks_snapshot = list(self._pre_injection_hooks)

        async def _run_pre_hook(hook: PreInjectionHook) -> Tuple[str, Any]:
            hook_name = getattr(hook, "__qualname__", getattr(hook, "__name__", type(hook).__name__))
            ht0 = time.monotonic()
            try:
                res = await hook(batch)
                hook_timings_ms[hook_name] = int(round((time.monotonic() - ht0) * 1000))
                return hook_name, res
            except Exception as exc:
                hook_timings_ms[hook_name] = int(round((time.monotonic() - ht0) * 1000))
                logger.warning("预注入钩子失败 (%s): %s", hook_name, exc)
                return hook_name, None

        if hooks_snapshot:
            hook_results = await asyncio.gather(*(_run_pre_hook(h) for h in hooks_snapshot))
            for _hname, hook_data in hook_results:
                if isinstance(hook_data, dict):
                    pre_injections.update(hook_data)
        hooks_ms = int(round((time.monotonic() - t_hooks_start) * 1000))

        pending_profiles = self._filter_channel_profiles(
            pre_injections,
            grant_id=grant.grant_id,
            scope_key=scope_key,
            handoff_sids=handoff_sids,
            private_seqs=private_seqs,
        )
        modes = self._plugin_runtime.session_modes if self._plugin_runtime is not None else []
        state_keys = ("jargons", *self._state_injections, *(m.state_key for m in modes))
        if session_epoch > 0 and not epoch_changed and pre_injections:
            for state_key in state_keys:
                if state_key not in pre_injections or not pre_injections[state_key]:
                    continue
                sig = sha256(
                    json.dumps(pre_injections[state_key], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()[:16]
                hkey = (grant.grant_id, scope_key[1], state_key)
                if self._delivered_pre_inj_hashes.get(hkey) == sig:
                    pre_injections.pop(state_key, None)
                else:
                    if len(self._delivered_pre_inj_hashes) >= 512 and hkey not in self._delivered_pre_inj_hashes:
                        self._delivered_pre_inj_hashes.pop(next(iter(self._delivered_pre_inj_hashes)), None)
                    self._delivered_pre_inj_hashes[hkey] = sig
        elif session_epoch > 0 and pre_injections:
            for state_key in state_keys:
                if state_key in pre_injections and pre_injections[state_key]:
                    sig = sha256(
                        json.dumps(pre_injections[state_key], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    ).hexdigest()[:16]
                    self._delivered_pre_inj_hashes[(grant.grant_id, scope_key[1], state_key)] = sig

        warm_delta_epoch = session_epoch > 0 and not epoch_changed and not clear_rotated

        async def _populate_session_dialogues(base_payload: Dict[str, Any], *, is_compact_mode: bool) -> None:
            probe_payload = base_payload
            if is_compact_mode and "chat_prompt" in base_payload:
                if measure_mcp_json_bytes({"chat_prompt": base_payload["chat_prompt"]}) > max_wait_bytes - 2400:
                    probe_payload = {k: v for k, v in base_payload.items() if k != "chat_prompt"}
            base_bytes = measure_mcp_json_bytes(probe_payload)
            page_room = max(0, max_wait_bytes - base_bytes - 240)
            n_handoffs = max(1, len(handoff_sids))
            n_priv_hot = max(
                1,
                sum(
                    1
                    for s_id, (_, _, is_grp, is_lw) in session_dialogue_ctx.items()
                    if not is_grp and not is_lw and s_id not in handoff_sids
                ),
            )
            for s_id, s_entry in grouped.items():
                l_mid, b_mids, is_grp, is_lw = session_dialogue_ctx[s_id]
                dlg_key = (grant.grant_id, scope_key[1], s_id)
                prev_db_id = self._delivered_dialogue_db_ids.get(dlg_key, 0) if warm_delta_epoch else 0
                batch_max_db_id = max(
                    (int(ev.db_id or 0) for ev in batch.events if ev.session_id == s_id),
                    default=0,
                )
                if is_grp or is_lw:
                    lines = await asyncio.to_thread(
                        self._fetch_recent_dialogue_lines_sync,
                        s_id,
                        l_mid,
                        b_mids,
                        10,
                        min_db_id=prev_db_id,
                        exclude_self=(prev_db_id > 0),
                    )
                    if lines or prev_db_id <= 0:
                        s_entry["recent_dialogue"] = lines
                    if session_epoch > 0 and batch_max_db_id > 0:
                        self._delivered_dialogue_db_ids[dlg_key] = max(prev_db_id, batch_max_db_id)
                    continue
                if s_id in handoff_sids:
                    dedicated = self._is_dedicated_private_channel(grant, runtime, s_id, scope_sid, scope_type)
                    if not dedicated:
                        s_entry["context_scope"] = "private_only"
                    sess_room = page_room // n_handoffs
                    target_dialogue_cap = (
                        _PRIVATE_HANDOFF_DEDICATED_BYTES if dedicated else _PRIVATE_HANDOFF_SHARED_BYTES
                    )
                    target_timeline_chars = (
                        _PRIVATE_HANDOFF_TIMELINE_DEDICATED_CHARS
                        if dedicated
                        else _PRIVATE_HANDOFF_TIMELINE_SHARED_CHARS
                    )
                    # Reserve UTF-8 room (~2.6 bytes/char for Chinese timeline JSON) when space permits.
                    timeline_chars = (
                        target_timeline_chars
                        if sess_room >= int(target_timeline_chars * 2.6) + 1200
                        else (max(240, (sess_room - 1000) // 3) if sess_room >= 1600 else 0)
                    )
                    timeline_bytes_est = int(timeline_chars * 2.7) if timeline_chars > 0 else 0
                    dialogue_budget = min(target_dialogue_cap, max(800, sess_room - timeline_bytes_est))
                    dialogue_lines, clear_ts = await asyncio.to_thread(
                        self._fetch_compact_private_dialogue_sync,
                        s_id,
                        l_mid,
                        b_mids,
                        max_msgs=_PRIVATE_HANDOFF_MAX_MSGS,
                        max_bytes=dialogue_budget,
                        sanitize_older_bot_beyond=_PRIVATE_HANDOFF_RAW_RECENT_MSGS,
                    )
                    timeline_lines: List[str] = []
                    if self._memory is not None and timeline_chars >= 120:
                        timeline_lines = await asyncio.to_thread(
                            self._memory.get_recent_session_summaries_sync,
                            s_id,
                            days=5,
                            recent_count=3,
                            max_chars=timeline_chars,
                            min_timestamp=clear_ts,
                        )
                    if timeline_lines:
                        s_entry["recent_timeline"] = timeline_lines
                    episode_lines: List[str] = []
                    if self._memory is not None and sess_room >= 1600:
                        episode_lines = await asyncio.to_thread(
                            self._memory.get_recent_session_episodes_sync,
                            s_id,
                            limit=3,
                            max_chars=min(420, max(160, timeline_chars)),
                            min_timestamp=clear_ts,
                        )
                    cur_domain = self._focus_manager.resolve_session_domain(s_id)
                    active_modes = [key for key in self._state_injections if pre_injections.get(key)]
                    for mode in modes:
                        states = pre_injections.get(mode.state_key)
                        if isinstance(states, dict) and s_id in states:
                            active_modes.append(mode.mode_label or mode.state_key)
                    handoff_packet: Dict[str, Any] = {
                        "epoch": session_epoch,
                        "domain": cur_domain,
                    }
                    if active_modes:
                        handoff_packet["active_modes"] = active_modes
                    if episode_lines:
                        handoff_packet["recent_episodes"] = episode_lines
                    note_key = (grant.grant_id, s_id)
                    saved = self._conversation_notes.get(note_key)
                    if saved and saved[0] > time.monotonic():
                        handoff_packet["conversation_note"] = dict(saved[1])
                    elif saved:
                        self._conversation_notes.pop(note_key, None)
                    s_entry["rotation_handoff"] = handoff_packet
                    s_entry["recent_dialogue"] = dialogue_lines
                    # Enforce exact page-1 byte ceiling for handoffs even when compact=False.
                    while len(s_entry["recent_dialogue"]) > 6 and measure_mcp_json_bytes(probe_payload) > max_wait_bytes:
                        s_entry["recent_dialogue"].pop(0)
                    while s_entry["recent_dialogue"] and s_entry["recent_dialogue"][0].startswith("--- ["):
                        s_entry["recent_dialogue"].pop(0)
                else:
                    hot_budget = min(_PRIVATE_HOT_DIALOGUE_MAX_BYTES, max(500, page_room // n_priv_hot))
                    dialogue_lines, _ = await asyncio.to_thread(
                        self._fetch_compact_private_dialogue_sync,
                        s_id,
                        l_mid,
                        b_mids,
                        max_msgs=_PRIVATE_HOT_DIALOGUE_MAX_MSGS,
                        max_bytes=hot_budget,
                        sanitize_older_bot_beyond=0,
                        min_db_id=prev_db_id,
                        exclude_self=(prev_db_id > 0),
                    )
                    if dialogue_lines or prev_db_id <= 0:
                        s_entry["recent_dialogue"] = dialogue_lines
                if session_epoch > 0 and batch_max_db_id > 0:
                    self._delivered_dialogue_db_ids[dlg_key] = max(prev_db_id, batch_max_db_id)

        budget_stats: Optional[Dict[str, Any]] = None
        if compact:
            compact_pre = {k: v for k, v in pre_injections.items() if v}
            payload = {
                "status": "events",
                "batch_id": batch.batch_id,
            }
            if image_contents:
                payload["attached_image_count"] = len(image_contents)
            if compact_pre:
                payload["pre_injections"] = compact_pre
            payload["sessions"] = list(grouped.values())
            if self._plugin_runtime is not None:
                p_ct = ""
                p_tid = ""
                ref_sid = scope_sid or (next(iter(grouped.keys())) if len(grouped) == 1 else "")
                if ref_sid:
                    try:
                        _, p_ct, p_tid = parse_session_id(ref_sid)
                    except ValueError:
                        p_ct, p_tid = "", ""
                elif scope_type in ("group", "private"):
                    p_ct = scope_type
                p_tools = self._plugin_runtime.list_tools(
                    session_id=ref_sid,
                    chat_type=p_ct,
                    target_id=p_tid,
                    allow_send=grant.allow_send,
                )
                p_sig = (
                    sha256(
                        json.dumps(p_tools, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    ).hexdigest()[:12]
                    if p_tools
                    else "empty"
                )
                prev_p_sig = self._delivered_plugin_catalog_ver.get(scope_key)
                if p_sig != prev_p_sig and (p_tools or prev_p_sig is not None):
                    if len(self._delivered_plugin_catalog_ver) >= 256 and scope_key not in self._delivered_plugin_catalog_ver:
                        self._delivered_plugin_catalog_ver.pop(next(iter(self._delivered_plugin_catalog_ver)), None)
                    self._delivered_plugin_catalog_ver[scope_key] = p_sig
                    payload["plugin_tools_version"] = self._plugin_runtime.catalog_version
                    payload["plugin_tools"] = [
                        f"{t['tool_id']}({','.join(t['arg_keys'])}): {t['description']}" for t in p_tools
                    ]
            missing_session_prompts: Dict[str, str] = {}
            if not include_prompt and known_prompt_version != "skip":
                delivered_map = self._delivered_session_prompts.get(scope_key, {})
                for g_sid in grouped:
                    if not _is_sid_allowed(g_sid):
                        continue
                    cp_txt = str(cfg.personality.chat_prompts.get(g_sid) or "").strip()
                    if not cp_txt:
                        continue
                    cp_sig = sha256(cp_txt.encode("utf-8")).hexdigest()[:16]
                    if delivered_map.get(g_sid) != cp_sig:
                        missing_session_prompts[g_sid] = cp_txt

            prompt_for_tracking: Any = None
            if include_prompt:
                cand_prompt = self._wait_delivery.resolve_chat_prompt(
                    cfg,
                    current_ver=current_ver,
                    known_ver=known_prompt_version,
                    grant_chat_type=grant.allowed_chat_type,
                    focus_chat_type=focus_ct,
                    scope_sid=scope_sid,
                    scope_type=scope_type,
                    session_ids=list(grouped.keys()),
                    is_session_allowed=_is_sid_allowed,
                    compact=True,
                )
                payload["prompt_version"] = current_ver
                payload["chat_prompt"] = cand_prompt
                prompt_for_tracking = cand_prompt
            elif missing_session_prompts:
                delta_cp: Dict[str, Any] = {
                    "updated_fields_only": True,
                    "chat_prompts": missing_session_prompts,
                }
                payload["prompt_version"] = current_ver
                payload["chat_prompt"] = delta_cp
                prompt_for_tracking = delta_cp
            if clear_rotated:
                payload["rotate_context"] = True
                payload["clear_context_triggered"] = True
            t_dlg_start = time.monotonic()
            await _populate_session_dialogues(payload, is_compact_mode=True)
            dialogue_ms = int(round((time.monotonic() - t_dlg_start) * 1000))
            payload, budget_stats = apply_context_budget(payload, max_total_chars=DEFAULT_CONTEXT_BUDGET_CHARS)
            payload = self._wait_delivery.fit_compact_wait_payload(
                payload,
                grant_id=grant.grant_id,
                clear_epochs=batch.session_clear_epochs,
                bound_scope_type=eff_scope_ct,
                max_bytes=max_wait_bytes,
            )
            if payload.get("prompt_deferred"):
                self._prompt_deferred_scopes.add(scope_key)
            elif prompt_for_tracking is not None:
                self._record_delivered_session_prompts(scope_key, prompt_for_tracking)
            self._commit_delivered_profiles_and_handoffs(
                payload,
                grant_id=grant.grant_id,
                scope_key=scope_key,
                pending_profiles=pending_profiles,
                handoff_sids=handoff_sids,
                batch_id=batch.batch_id,
            )
        else:
            payload = {
                "status": "events",
                "batch_id": batch.batch_id,
                "group_id": runtime.group_id,
                "group_name": runtime.config.name,
                "prompt_version": current_ver,
                "attached_image_count": len(image_contents),
                "pre_injections": pre_injections,
                "sessions": list(grouped.values()),
            }
            if include_prompt:
                payload["next_call"] = "请调用 plan_reply 或 execute_reply 处理当前批次。"
                full_cp = self._wait_delivery.resolve_chat_prompt(
                    cfg,
                    current_ver=current_ver,
                    known_ver=known_prompt_version,
                    grant_chat_type=grant.allowed_chat_type,
                    focus_chat_type=focus_ct,
                    scope_sid=scope_sid,
                    scope_type=scope_type,
                    session_ids=list(grouped.keys()),
                    is_session_allowed=_is_sid_allowed,
                    compact=False,
                )
                payload["chat_prompt"] = full_cp
                self._record_delivered_session_prompts(scope_key, full_cp)
            elif known_prompt_version != "skip":
                delivered_map = self._delivered_session_prompts.get(scope_key, {})
                missing_full_cp: Dict[str, str] = {}
                for g_sid in grouped:
                    if not _is_sid_allowed(g_sid):
                        continue
                    cp_txt = str(cfg.personality.chat_prompts.get(g_sid) or "").strip()
                    if not cp_txt:
                        continue
                    cp_sig = sha256(cp_txt.encode("utf-8")).hexdigest()[:16]
                    if delivered_map.get(g_sid) != cp_sig:
                        missing_full_cp[g_sid] = cp_txt
                if missing_full_cp:
                    delta_full: Dict[str, Any] = {
                        "updated_fields_only": True,
                        "chat_prompts": missing_full_cp,
                    }
                    payload["chat_prompt"] = delta_full
                    self._record_delivered_session_prompts(scope_key, delta_full)
            if clear_rotated:
                payload["rotate_context"] = True
                payload["clear_context_triggered"] = True
            t_dlg_start = time.monotonic()
            await _populate_session_dialogues(payload, is_compact_mode=False)
            dialogue_ms = int(round((time.monotonic() - t_dlg_start) * 1000))
            self._commit_delivered_profiles_and_handoffs(
                payload,
                grant_id=grant.grant_id,
                scope_key=scope_key,
                pending_profiles=pending_profiles,
                handoff_sids=handoff_sids,
                batch_id=batch.batch_id,
            )
        t_wait_rendered_wall = time.time()
        render_ms = int(round((time.monotonic() - t_render_start) * 1000))
        latest_inbound_ts = max(
            (float(ev.received_at or ev.timestamp or 0.0) for ev in batch.events if not ev.is_self),
            default=0.0,
        )
        debounce_ms: Optional[int] = (
            int(max(0.0, (t_render_wall - latest_inbound_ts) * 1000)) if latest_inbound_ts > 0 else None
        )
        if len(self._batch_timing_anchors) >= 256:
            self._batch_timing_anchors.pop(next(iter(self._batch_timing_anchors)), None)
        self._batch_timing_anchors[batch.batch_id] = {
            "t_received": latest_inbound_ts,
            "t_render_start": t_render_wall,
            "t_wait_rendered": t_wait_rendered_wall,
            "debounce_ms": debounce_ms,
            "render_ms": render_ms,
            "hooks_ms": hooks_ms,
            "dialogue_ms": dialogue_ms,
        }
        for sid, entry in grouped.items():
            ev_list = entry["events"]
            preview_lines = [f"{e['sender_name']}: {str(e['text'])[:50]}" for e in ev_list[-3:]]
            g_cls, g_reason = batch_gate_meta.get(sid, ("UNKNOWN", ""))
            tp_obj = entry.get("turn_posture")
            await self._record_trace(
                session_id=sid,
                display_name=str(entry.get("display_name") or sid),
                stage="wait_events",
                action="dispatch",
                summary=f"推入 {len(ev_list)} 条事件（附图 {len(image_contents)}）: {' | '.join(preview_lines)}"[:240],
                detail={
                    "event_count": len(ev_list),
                    "attached_image_count": len(image_contents),
                    "lightweight_mode": bool(entry.get("lightweight_mode")),
                    "gate_class": g_cls,
                    "gate_reason": g_reason,
                    "turn_posture": tp_obj if isinstance(tp_obj, dict) else None,
                    "has_keyword_reaction": bool(entry.get("keyword_reaction")),
                    "expression_count": len(entry.get("expression_candidates") or []),
                    "quote_recommended": bool(entry.get("quote_guidance", {}).get("recommended")),
                    "pre_injection_keys": list(pre_injections.keys()),
                    "timings": {
                        "debounce_ms": debounce_ms,
                        "render_ms": render_ms,
                        "hooks_ms": hooks_ms,
                        "hook_breakdown_ms": hook_timings_ms,
                        "dialogue_ms": dialogue_ms,
                        "session_epoch": session_epoch,
                        "context_budget": budget_stats,
                        "expression_metrics": self._last_expr_metrics.pop(sid, None),
                    },
                    "events_preview": preview_lines,
                },
                batch_id=batch.batch_id,
                grant_id=grant.grant_id,
                latency_ms=render_ms,
            )
        return payload, image_contents

    def _clamp_timeout(self, value: Any) -> float:
        server = self._config_manager.config.server
        if value is None:
            return server.default_wait_timeout_seconds
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return server.default_wait_timeout_seconds
        return max(1.0, min(parsed, server.max_wait_timeout_seconds))

    @staticmethod
    def _is_lightweight_private_chat(cfg: AppConfig, session_id: str) -> bool:
        return is_lightweight_private_chat_for_config(cfg, session_id)

    @staticmethod
    def _build_chat_prompt(cfg: AppConfig) -> Dict[str, Any]:
        return build_authorized_chat_prompt(cfg, compact=False)[0]

    @staticmethod
    def _format_attention_drift(drift: AttentionDriftConfig) -> Dict[str, Any]:
        level_desc = {
            "subtle": "轻微发散，仅偶尔顺带联想",
            "active": "活跃联想，容易接住有趣支线",
            "scattered": "发散跳脱，容易被梗和反差点吸引",
            "wild": "高度发散，可自然借题发挥再回扣",
        }
        anchor_desc = {
            "strict": "紧扣原话题，发散后尽快拉回",
            "balanced": "自然平衡，既接新梗也不丢当前语境",
            "loose": "允许顺着新支线自然延展",
        }
        reaction_desc = {
            "reserved": "克制少用短句感叹",
            "natural": "自然穿插短句或吐槽",
            "lively": "活泼使用短反应、吐槽或语气词",
        }
        return {
            "enabled": drift.enabled,
            "drift_level": drift.drift_level,
            "anchor_policy": drift.anchor_policy,
            "reaction_style": drift.reaction_style,
            "hint": (
                f"注意力漂移已开启：{level_desc.get(drift.drift_level, drift.drift_level)}；"
                f"回钩策略：{anchor_desc.get(drift.anchor_policy, drift.anchor_policy)}；"
                f"短反应：{reaction_desc.get(drift.reaction_style, drift.reaction_style)}。"
            ),
        }

    def _embedding_model_sig(self) -> str:
        if self._llm is None:
            return ""
        info = self._llm.resolve_task_info("embedding")
        if info is None:
            return ""
        provider, task = info
        return f"{provider.name.strip()}:{task.model.strip()}"

    def _save_expr_embeddings_sync(self, updates: List[Tuple[int, List[float]]], model_sig: str) -> None:
        if not updates:
            return
        with self._db.session() as session:
            for eid, vec in updates:
                rec = session.get(ExpressionRecord, eid)
                if rec is None:
                    continue
                rec.embedding_json = json.dumps([round(float(x), 6) for x in vec], separators=(",", ":"))
                rec.embedding_model = model_sig
                session.add(rec)

    def _schedule_expr_backfill(self, missing_rows: List[Tuple[int, str, str, str]], model_sig: str) -> None:
        if not missing_rows or self._llm is None:
            return
        if any(t.get_name() == "protocol.expr_vec_backfill" and not t.done() for t in self._bg_tasks):
            return

        async def _run_backfill() -> None:
            assert self._llm is not None
            chunk_size = 32
            for start in range(0, len(missing_rows), chunk_size):
                chunk = missing_rows[start : start + chunk_size]
                texts = [text for _eid, _key, text, _sig in chunk]
                try:
                    vectors = await self._llm.create_embeddings("embedding", texts)
                except Exception as exc:
                    logger.debug("异步回填表达向量失败: %s", exc)
                    return
                updates: List[Tuple[int, List[float]]] = []
                for (eid, key, _text, _sig), vec in zip(chunk, vectors, strict=False):
                    if vec:
                        self._expr_vec_cache[key] = vec
                        if len(self._expr_vec_cache) > 512:
                            self._expr_vec_cache.pop(next(iter(self._expr_vec_cache)), None)
                        if eid > 0:
                            updates.append((eid, vec))
                if updates:
                    await asyncio.to_thread(self._save_expr_embeddings_sync, updates, model_sig)

        task = asyncio.create_task(_run_backfill(), name="protocol.expr_vec_backfill")
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _select_expressions_for_reply(
        self,
        session_id: str,
        context_text: str,
        limit: int,
        *,
        apply_anti_slop: bool = False,
        extra_skip_ids: Optional[set[int]] = None,
    ) -> List[Dict[str, Any]]:
        cfg = self._config_manager.config
        anti_cfg = cfg.post_process.anti_slop
        use_decay = apply_anti_slop and anti_cfg.enabled and anti_cfg.expr_exposure_decay_enabled
        skip_ids: set[int] = set(extra_skip_ids) if extra_skip_ids else set()
        exposure_counts: Dict[int, int] = {}
        if use_decay:
            recent_skip, exposure_counts = self._expr_exposure.get_penalties(session_id)
            skip_ids.update(recent_skip)
        min_sim = anti_cfg.expr_min_similarity if (apply_anti_slop and anti_cfg.enabled) else 0.0

        def _strip_internal(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            return [
                {k: v for k, v in item.items() if k not in ("is_curated", "embedding_json", "embedding_model")}
                for item in items
            ]

        if not (
            cfg.learning.use_vector_expression
            and context_text.strip()
            and self._llm is not None
            and self._llm.is_task_configured("embedding")
        ):
            fetched = await asyncio.to_thread(self._fetch_expressions_sync, session_id, limit, True, skip_ids)
            return _strip_internal(fetched)

        pool = await asyncio.to_thread(self._fetch_expressions_sync, session_id, 60, False, skip_ids)
        if not pool:
            return []
        if len(pool) <= limit and min_sim <= 0.0:
            chosen_ids = [int(item["id"]) for item in pool if item.get("id") is not None]
            if chosen_ids:
                await asyncio.to_thread(self._touch_expression_active_sync, chosen_ids)
            return _strip_internal(pool)

        expr_t0 = time.monotonic()
        embed_ms = 0
        missing_count = 0
        timed_out = False
        model_sig = self._embedding_model_sig()

        # Hydrate in-memory vector cache from persisted SQLite embeddings (zero remote calls for stored expressions).
        missing_rows: List[Tuple[int, str, str, str]] = []
        item_keys: List[str] = []
        for item in pool:
            key = f"{item['situation']}|{item['style']}"
            item_keys.append(key)
            if key in self._expr_vec_cache:
                continue
            raw_emb = str(item.get("embedding_json") or "").strip()
            emb_model = str(item.get("embedding_model") or "").strip()
            hydrated = False
            if raw_emb and (not model_sig or not emb_model or emb_model == model_sig):
                try:
                    parsed_vec = json.loads(raw_emb)
                    if isinstance(parsed_vec, list) and parsed_vec:
                        self._expr_vec_cache[key] = [float(x) for x in parsed_vec]
                        if len(self._expr_vec_cache) > 512:
                            self._expr_vec_cache.pop(next(iter(self._expr_vec_cache)), None)
                        hydrated = True
                except (ValueError, TypeError):
                    hydrated = False
            if not hydrated:
                missing_rows.append(
                    (
                        int(item["id"]) if item.get("id") is not None else 0,
                        key,
                        f"情景：{item['situation']}\n风格：{item['style']}".strip(),
                        model_sig,
                    )
                )

        missing_count = len(missing_rows)
        has_any_cached = any(key in self._expr_vec_cache for key in item_keys)
        inline_small_cold = (not has_any_cached) and 0 < missing_count <= 8
        if missing_rows and not inline_small_cold:
            self._schedule_expr_backfill(missing_rows, model_sig)

        async def _rank() -> List[Dict[str, Any]]:
            nonlocal embed_ms
            assert self._llm is not None
            if inline_small_cold:
                emb_t0 = time.monotonic()
                query_texts = [context_text.strip()[:300], *[row[2] for row in missing_rows]]
                vectors = await self._llm.create_embeddings("embedding", query_texts)
                embed_ms = int(round((time.monotonic() - emb_t0) * 1000))
                if not vectors or not vectors[0]:
                    return sample_expression_candidates(pool, limit)
                query_vec = vectors[0]
                updates: List[Tuple[int, List[float]]] = []
                for (eid, key, _txt, _sig), vec in zip(missing_rows, vectors[1:], strict=False):
                    if vec:
                        self._expr_vec_cache[key] = vec
                        if len(self._expr_vec_cache) > 512:
                            self._expr_vec_cache.pop(next(iter(self._expr_vec_cache)), None)
                        if eid > 0:
                            updates.append((eid, vec))
                if updates:
                    await asyncio.to_thread(self._save_expr_embeddings_sync, updates, model_sig)
                vec_pairs = [
                    (item, self._expr_vec_cache[key])
                    for item, key in zip(pool, item_keys, strict=True)
                    if key in self._expr_vec_cache
                ]
                if not vec_pairs:
                    return sample_expression_candidates(pool, limit)
                return select_mmr_diverse_expressions(
                    query_vec,
                    vec_pairs,
                    limit,
                    min_similarity=min_sim,
                    skip_ids=list(skip_ids) if skip_ids else None,
                    exposure_counts=exposure_counts if exposure_counts else None,
                )

            vec_pairs = [
                (item, self._expr_vec_cache[key])
                for item, key in zip(pool, item_keys, strict=True)
                if key in self._expr_vec_cache
            ]
            if not vec_pairs:
                # Large cold pool before background pre-embedding finishes: do not block foreground wait_events.
                return sample_expression_candidates(pool, limit)

            emb_t0 = time.monotonic()
            vectors = await self._llm.create_embeddings("embedding", [context_text.strip()[:300]])
            embed_ms = int(round((time.monotonic() - emb_t0) * 1000))
            if not vectors or not vectors[0]:
                return sample_expression_candidates(pool, limit)
            query_vec = vectors[0]
            return select_mmr_diverse_expressions(
                query_vec,
                vec_pairs,
                limit,
                min_similarity=min_sim,
                skip_ids=list(skip_ids) if skip_ids else None,
                exposure_counts=exposure_counts if exposure_counts else None,
            )

        try:
            chosen = await asyncio.wait_for(_rank(), timeout=2.5)
        except asyncio.TimeoutError:
            timed_out = True
            elapsed_ms = int(round((time.monotonic() - expr_t0) * 1000))
            logger.warning(
                "向量表达召回超时 (%dms, missing=%d, pool=%d, cache=%d)，回退常规表达抽取",
                elapsed_ms,
                missing_count,
                len(pool),
                len(self._expr_vec_cache),
            )
            chosen = sample_expression_candidates(pool, limit)
        except Exception as exc:
            elapsed_ms = int(round((time.monotonic() - expr_t0) * 1000))
            logger.warning(
                "向量表达召回失败 (%s: %s, %dms, missing=%d)，回退常规表达抽取",
                type(exc).__name__,
                exc,
                elapsed_ms,
                missing_count,
            )
            chosen = sample_expression_candidates(pool, limit)
        if len(self._last_expr_metrics) >= 64 and session_id not in self._last_expr_metrics:
            self._last_expr_metrics.pop(next(iter(self._last_expr_metrics)), None)
        self._last_expr_metrics[session_id] = {
            "elapsed_ms": int(round((time.monotonic() - expr_t0) * 1000)),
            "embed_ms": embed_ms,
            "missing_count": missing_count,
            "pool_size": len(pool),
            "cache_size": len(self._expr_vec_cache),
            "timed_out": timed_out,
        }
        chosen_ids = [int(item["id"]) for item in chosen if item.get("id") is not None]
        if chosen_ids:
            await asyncio.to_thread(self._touch_expression_active_sync, chosen_ids)
        return _strip_internal(chosen)

    @staticmethod
    def _session_allowed_in_runtime(runtime: FocusGroupRuntime, session_id: str) -> bool:
        try:
            platform, chat_type, target_id = parse_session_id(session_id)
        except ValueError:
            return False
        return any(rule_matches(rule, platform, chat_type, target_id) for rule in runtime.config.targets)

    @classmethod
    def _session_allowed_for_grant(
        cls,
        grant: McpGrantRecord,
        runtime: FocusGroupRuntime,
        session_id: str,
    ) -> bool:
        if not cls._session_allowed_in_runtime(runtime, session_id):
            return False
        try:
            _, chat_type, _ = parse_session_id(session_id)
        except ValueError:
            return False
        grant_ct = (grant.allowed_chat_type or "").strip().lower()
        if grant_ct in ("group", "private") and chat_type != grant_ct:
            return False
        allowed_sids = parse_grant_allowed_sids(grant)
        if allowed_sids and session_id not in allowed_sids:
            return False
        return True

    @staticmethod
    def _latest_clear_marker_id_sync(session: Any, session_id: str) -> Optional[int]:
        marker_stmt = (
            select(MessageRecord.id)
            .where(
                MessageRecord.session_id == session_id,
                MessageRecord.clear_context_marker == True,  # noqa: E712
            )
            .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
            .limit(1)
        )
        marker_id = session.exec(marker_stmt).first()
        return int(marker_id) if marker_id is not None else None

    def _resolve_mention_targets_sync(
        self,
        *,
        session_id: str,
        batch_events: List[InboundEvent],
        raw_tokens: List[str],
    ) -> List[str]:
        """Resolve mention_user_ids / attach_at tokens (supporting both msg_id and user_id like MaiBot)."""
        if not raw_tokens:
            return []
        msg_to_sender: Dict[str, str] = {
            ev.platform_msg_id: ev.sender_id
            for ev in batch_events
            if ev.session_id == session_id and ev.platform_msg_id and ev.sender_id
        }
        unresolved = [tok for tok in raw_tokens if tok not in msg_to_sender]
        if unresolved:
            with self._db.session(auto_commit=False) as session:
                stmt = select(MessageRecord.platform_msg_id, MessageRecord.sender_id).where(
                    MessageRecord.session_id == session_id,
                    MessageRecord.platform_msg_id.in_(unresolved),  # type: ignore[union-attr]
                )
                for mid, sid_uid in session.exec(stmt).all():
                    if mid and sid_uid:
                        msg_to_sender[str(mid)] = str(sid_uid)
        bot_qq = (self._onebot.bot_qq or "").strip()
        resolved: List[str] = []
        for tok in raw_tokens:
            cleaned = tok.lstrip("@").strip()
            if not cleaned or cleaned == "all":
                continue
            uid = msg_to_sender.get(cleaned) or (cleaned if cleaned.isdigit() else "")
            if uid and uid != bot_qq and uid not in resolved:
                resolved.append(uid)
        return resolved

    def _compute_quote_guidance_sync(self, session_id: str, is_group: bool, target_msg_id: str) -> Dict[str, Any]:
        timing = self._config_manager.config.reply_timing
        frequency = timing.group_quote_frequency if is_group else timing.private_quote_frequency
        with self._db.session(auto_commit=False) as session:
            clear_id = self._latest_clear_marker_id_sync(session, session_id)
            stmt = select(MessageRecord).where(
                MessageRecord.session_id == session_id,
                MessageRecord.event_kind == "message",
                MessageRecord.is_notify == False,  # noqa: E712
                MessageRecord.is_command == False,  # noqa: E712
            )
            if clear_id is not None:
                stmt = stmt.where(MessageRecord.id > clear_id)  # type: ignore[operator]
            stmt = stmt.order_by(MessageRecord.id.desc()).limit(40)  # type: ignore[union-attr]
            recent = list(session.exec(stmt).all())

        target_found = False
        target_sender_id = ""
        target_distance = 0
        target_text_len = 0
        if target_msg_id:
            for idx, rec in enumerate(recent):
                if rec.platform_msg_id == target_msg_id:
                    target_found = True
                    target_sender_id = rec.sender_id
                    target_distance = idx
                    target_text_len = len(rec.plain_text.strip())
                    break

        prev_sender_self = bool(recent[0].is_self) if recent else False
        prev_seconds = max(0.0, time.time() - recent[0].timestamp) if recent else 999.0
        prev_burst = 1
        if recent and not recent[0].is_self:
            sender = recent[0].sender_id
            for rec in recent[1:]:
                if rec.sender_id == sender and not rec.is_self:
                    prev_burst += 1
                else:
                    break

        guidance = build_quote_guidance(
            is_group=is_group,
            frequency=frequency,
            target_distance=target_distance,
            target_text_length=target_text_len,
            previous_sender_self=prev_sender_self,
            previous_seconds=prev_seconds,
            previous_burst=prev_burst,
            target_found=target_found,
        )
        out = guidance.to_dict()
        out["target_found"] = target_found
        out["target_sender_id"] = target_sender_id
        return out

    def _touch_expression_active_sync(self, expr_ids: List[int]) -> None:
        if not expr_ids:
            return
        now = time.time()
        with self._db.session() as session:
            stmt = select(ExpressionRecord).where(ExpressionRecord.id.in_(expr_ids))  # type: ignore[union-attr]
            for rec in session.exec(stmt).all():
                rec.last_active_time = now
                session.add(rec)

    def _fetch_expressions_sync(
        self,
        session_id: str,
        limit: int,
        touch_active: bool = True,
        skip_ids: Optional[set[int]] = None,
    ) -> List[Dict[str, Any]]:
        cfg = self._config_manager.config
        ov = cfg.chat_overrides.get(session_id)
        use_expr = (
            (ov.use_expression == "on")
            if (ov is not None and ov.use_expression != "inherit")
            else cfg.learning.use_expression
        )
        if not use_expr:
            return []
        scopes = self._focus_manager.sharing.resolve_scopes(session_id, "expression")
        with self._db.session(auto_commit=False) as session:
            stmt = select(ExpressionRecord).where(
                (ExpressionRecord.session_id.in_(scopes)) | (ExpressionRecord.is_global == True),  # type: ignore[union-attr] # noqa: E712
                ExpressionRecord.rejected == False,  # noqa: E712
            )
            if cfg.learning.expression_checked_only:
                stmt = stmt.where(
                    ExpressionRecord.checked == True,  # noqa: E712
                    ExpressionRecord.modified_by == "user",
                )
            records = list(session.exec(stmt).all())

        filter_cliche = cfg.post_process.anti_slop.enabled and cfg.post_process.anti_slop.expr_cliche_filter_enabled
        excluded = skip_ids or set()
        all_items: List[Dict[str, Any]] = []
        for rec in records:
            if not (rec.situation or rec.style):
                continue
            if not rec.checked and (rec.domain or "real_chat") != "real_chat":
                continue
            if rec.id is not None and int(rec.id) in excluded:
                continue
            is_curated = bool(rec.checked and rec.modified_by == "user")
            if filter_cliche and not is_curated and is_cliche_expression(rec.situation, rec.style):
                continue
            all_items.append(
                {
                    "id": rec.id,
                    "situation": rec.situation,
                    "style": rec.style,
                    "count": rec.count,
                    "is_curated": is_curated,
                    "embedding_json": rec.embedding_json,
                    "embedding_model": rec.embedding_model,
                }
            )
        if not all_items:
            return []
        sampled = sample_expression_candidates(all_items, limit) if limit > 0 else all_items
        if touch_active:
            chosen_ids = [int(item["id"]) for item in sampled if item.get("id") is not None]
            if chosen_ids:
                self._touch_expression_active_sync(chosen_ids)
        return sampled

    def simulation_context_sync(
        self, session_id: str, *, account_id: Optional[str] = None,
    ) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
        with self._db.session(auto_commit=False) as session:
            chat = session.get(ChatSessionRecord, session_id)
            if chat is None:
                return None
            if account_id is not None and (
                (chat.platform, chat.chat_type, chat.target_id) != parse_session_id(session_id)
                or (chat.account_id and chat.account_id != account_id)
            ):
                return None
            kind = chat.chat_type
        recent = self._query_recent_messages_sync(
            session_id, 20, "", simulation_only=True, account_id=account_id,
        )
        return kind, recent["messages"]

    def _query_recent_messages_sync(
        self,
        session_id: str,
        limit: int,
        before_msg_id: str,
        *,
        keyword: str = "",
        since_hours: Optional[float] = None,
        simulation_only: bool = False,
        account_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            chat_rec = session.get(ChatSessionRecord, session_id)
            clear_id = self._latest_clear_marker_id_sync(session, session_id)
            before_db_id: Optional[int] = None
            if before_msg_id:
                target_stmt = select(MessageRecord).where(
                    MessageRecord.session_id == session_id,
                    MessageRecord.platform_msg_id == before_msg_id,
                )
                target_rec = session.exec(target_stmt).first()
                if target_rec is not None and target_rec.id is not None:
                    before_db_id = target_rec.id

            stmt = select(MessageRecord).where(
                MessageRecord.session_id == session_id,
                MessageRecord.recalled == False,  # noqa: E712
                MessageRecord.is_command == False,  # noqa: E712
            )
            if simulation_only:
                if account_id is not None:
                    stmt = stmt.where(or_(MessageRecord.account_id == "", MessageRecord.account_id == account_id))
                stmt = stmt.where(
                    MessageRecord.domain == "real_chat", MessageRecord.event_kind == "message",
                    MessageRecord.is_notify == False,  # noqa: E712
                    MessageRecord.clear_context_marker == False,  # noqa: E712
                    MessageRecord.plain_text != "",
                )
            if clear_id is not None:
                stmt = stmt.where(MessageRecord.id > clear_id)  # type: ignore[operator]
            if before_db_id is not None:
                stmt = stmt.where(MessageRecord.id < before_db_id)  # type: ignore[operator]
            if since_hours is not None and since_hours > 0:
                cutoff_ts = time.time() - since_hours * 3600.0
                stmt = stmt.where(MessageRecord.timestamp >= cutoff_ts)  # type: ignore[operator]
            kw_low = keyword.strip().casefold()
            scan_limit = max(limit * 10, 600) if kw_low else limit
            stmt = stmt.order_by(MessageRecord.id.desc()).limit(scan_limit)  # type: ignore[union-attr]
            raw_records = list(session.exec(stmt).all())
            if kw_low:
                records = [r for r in raw_records if kw_low in (r.plain_text or "").casefold()][:limit]
                records.reverse()
            else:
                records = list(reversed(raw_records))

        messages = [
            {
                "db_id": rec.id,
                "msg_id": "" if rec.is_notify else rec.platform_msg_id,
                "event_kind": rec.event_kind,
                "sender_id": rec.sender_id,
                "sender_name": rec.sender_card or rec.sender_name or rec.sender_id,
                "is_self": rec.is_self,
                "is_at_bot": rec.is_at_bot,
                "is_notify": rec.is_notify,
                "reply_to_msg_id": rec.reply_to_msg_id,
                "text": rec.plain_text,
                "recalled": rec.recalled,
                "timestamp": rec.timestamp,
            }
            for rec in records
        ]
        return {
            "ok": True,
            "session_id": session_id,
            "display_name": chat_rec.display_name if chat_rec is not None else session_id,
            "count": len(messages),
            "messages": messages,
        }

    def _fetch_compact_private_dialogue_sync(
        self,
        session_id: str,
        max_non_self_msg_id: str,
        exclude_msg_ids: set[str],
        *,
        max_msgs: int,
        max_bytes: int,
        sanitize_older_bot_beyond: int = 0,
        min_db_id: int = 0,
        exclude_self: bool = False,
    ) -> Tuple[List[str], Optional[float]]:
        """Fetch compact speaker-merged private chat history packed newest-first into an exact UTF-8 byte budget."""
        clear_ts: Optional[float] = None
        with self._db.session(auto_commit=False) as session:
            clear_id = self._latest_clear_marker_id_sync(session, session_id)
            if clear_id is not None:
                clear_rec = session.get(MessageRecord, clear_id)
                if clear_rec is not None and clear_rec.timestamp:
                    raw_cts = float(clear_rec.timestamp)
                    clear_ts = raw_cts / 1000.0 if raw_cts > 1e12 else raw_cts
            max_non_self_db_id: Optional[int] = None
            if max_non_self_msg_id:
                target_stmt = select(MessageRecord).where(
                    MessageRecord.session_id == session_id,
                    MessageRecord.platform_msg_id == max_non_self_msg_id,
                )
                target_rec = session.exec(target_stmt).first()
                if target_rec is not None and target_rec.id is not None:
                    max_non_self_db_id = target_rec.id

            stmt = select(MessageRecord).where(
                MessageRecord.session_id == session_id,
                MessageRecord.event_kind == "message",
                MessageRecord.recalled == False,  # noqa: E712
                MessageRecord.is_notify == False,  # noqa: E712
                MessageRecord.is_command == False,  # noqa: E712
            )
            if clear_id is not None:
                stmt = stmt.where(MessageRecord.id > clear_id)  # type: ignore[operator]
            if min_db_id > 0:
                stmt = stmt.where(MessageRecord.id > min_db_id)  # type: ignore[operator]
            if exclude_self:
                stmt = stmt.where(MessageRecord.is_self == False)  # noqa: E712
            if max_non_self_db_id is not None:
                stmt = stmt.where(
                    or_(
                        MessageRecord.id <= max_non_self_db_id,  # type: ignore[operator]
                        MessageRecord.is_self == True,  # noqa: E712
                    )
                )
            stmt = stmt.order_by(MessageRecord.id.desc()).limit(max_msgs + len(exclude_msg_ids) + 12)  # type: ignore[union-attr]
            records = list(reversed(list(session.exec(stmt).all())))

        bot_nick = self._config_manager.config.personality.nickname or "bot"
        cleaned_rows: List[Tuple[float, bool, str, str]] = []
        for rec in records:
            mid = rec.platform_msg_id or ""
            if mid and mid in exclude_msg_ids:
                continue
            text = (rec.plain_text or "").strip().replace("\n", " ")
            if not text:
                if rec.media_json and '"image"' in rec.media_json:
                    text = "[已发送图片]" if rec.is_self else "[图片]"
                else:
                    continue
            ts_val = float(rec.timestamp or 0.0)
            if ts_val > 1e12:
                ts_val /= 1000.0
            speaker = f"我({bot_nick})" if rec.is_self else (rec.sender_card or rec.sender_name or rec.sender_id or "对方")
            cleaned_rows.append((ts_val, bool(rec.is_self), speaker, text))

        if not cleaned_rows:
            return [], clear_ts

        cleaned_rows = cleaned_rows[-max_msgs:]
        total_rows = len(cleaned_rows)

        # Merge consecutive same-speaker bubbles within 90s on the same calendar day; asymmetrically de-slop older bot lines.
        merged_turns: List[Tuple[float, str, str, List[str]]] = []
        for idx, (ts_val, is_self, speaker, raw_text) in enumerate(cleaned_rows):
            dist_from_end = total_rows - idx
            if is_self and sanitize_older_bot_beyond > 0 and dist_from_end > sanitize_older_bot_beyond:
                piece = sanitize_historical_bot_line(raw_text, max_chars=45)
                if not piece:
                    continue
            else:
                piece = raw_text[:157] + "..." if len(raw_text) > 160 else raw_text
            day_key = datetime.datetime.fromtimestamp(ts_val).strftime("%Y-%m-%d") if ts_val > 0 else ""
            if (
                merged_turns
                and merged_turns[-1][2] == speaker
                and merged_turns[-1][1] == day_key
                and abs(ts_val - merged_turns[-1][0]) <= 90.0
                and sum(len(x) for x in merged_turns[-1][3]) + len(piece) <= 210
            ):
                merged_turns[-1][3].append(piece)
                merged_turns[-1] = (ts_val, day_key, speaker, merged_turns[-1][3])
            else:
                merged_turns.append((ts_val, day_key, speaker, [piece]))

        if not merged_turns:
            return [], clear_ts

        # Build timeline-annotated lines (insert [MM-DD HH:MM] anchor across >=30min gap or day change).
        formatted: List[str] = []
        prev_ts: Optional[float] = None
        prev_day = ""
        for ts_val, day_key, speaker, pieces in merged_turns:
            if ts_val > 0 and (
                prev_ts is None
                or day_key != prev_day
                or (ts_val - prev_ts) >= 1800.0
            ):
                if prev_ts is not None:
                    anchor = datetime.datetime.fromtimestamp(ts_val).strftime("%m-%d %H:%M")
                    formatted.append(f"--- [{anchor}] ---")
            joined = " / ".join(pieces)
            formatted.append(f"[{speaker}]: {joined}")
            prev_ts = ts_val
            prev_day = day_key

        # Pack newest-first into exact UTF-8 JSON byte budget, then restore chronological order.
        packed: List[str] = []
        used_bytes = 0
        for line in reversed(formatted):
            cost = len(json.dumps(line, ensure_ascii=False).encode("utf-8")) + (1 if packed else 0)
            if used_bytes + cost > max_bytes:
                break
            packed.append(line)
            used_bytes += cost
        packed.reverse()
        # Drop any orphaned leading time divider if the message before it didn't fit, and annotate oldest anchor if cross-day.
        while packed and packed[0].startswith("--- ["):
            packed.pop(0)
        return packed, clear_ts

    def _fetch_recent_dialogue_lines_sync(
        self,
        session_id: str,
        max_non_self_msg_id: str,
        exclude_msg_ids: set[str],
        limit: int = 12,
        *,
        min_db_id: int = 0,
        exclude_self: bool = False,
    ) -> List[str]:
        with self._db.session(auto_commit=False) as session:
            clear_id = self._latest_clear_marker_id_sync(session, session_id)
            max_non_self_db_id: Optional[int] = None
            if max_non_self_msg_id:
                target_stmt = select(MessageRecord).where(
                    MessageRecord.session_id == session_id,
                    MessageRecord.platform_msg_id == max_non_self_msg_id,
                )
                target_rec = session.exec(target_stmt).first()
                if target_rec is not None and target_rec.id is not None:
                    max_non_self_db_id = target_rec.id

            stmt = select(MessageRecord).where(
                MessageRecord.session_id == session_id,
                MessageRecord.event_kind == "message",
                MessageRecord.is_notify == False,  # noqa: E712
                MessageRecord.is_command == False,  # noqa: E712
            )
            if clear_id is not None:
                stmt = stmt.where(MessageRecord.id > clear_id)  # type: ignore[operator]
            if min_db_id > 0:
                stmt = stmt.where(MessageRecord.id > min_db_id)  # type: ignore[operator]
            if exclude_self:
                stmt = stmt.where(MessageRecord.is_self == False)  # noqa: E712
            if max_non_self_db_id is not None:
                stmt = stmt.where(
                    or_(
                        MessageRecord.id <= max_non_self_db_id,  # type: ignore[operator]
                        MessageRecord.is_self == True,  # noqa: E712
                    )
                )
            stmt = stmt.order_by(MessageRecord.id.desc()).limit(limit + len(exclude_msg_ids) + 4)  # type: ignore[union-attr]
            records = list(reversed(list(session.exec(stmt).all())))

        bot_nick = self._config_manager.config.personality.nickname or "bot"
        lines: List[str] = []
        for rec in records:
            if rec.recalled:
                continue
            mid = rec.platform_msg_id or ""
            if mid and mid in exclude_msg_ids:
                continue
            text = (rec.plain_text or "").strip().replace("\n", " ")
            if not text:
                if rec.media_json and '"image"' in rec.media_json:
                    text = "[已发送图片]" if rec.is_self else "[图片]"
                else:
                    continue
            if len(text) > 160:
                text = text[:157] + "..."
            speaker = f"我({bot_nick})" if rec.is_self else (rec.sender_card or rec.sender_name or rec.sender_id or "对方")
            lines.append(f"[{speaker}]: {text}")
        return lines[-limit:]

    def _record_trace_sync(
        self,
        *,
        session_id: str,
        display_name: str,
        stage: str,
        action: str = "",
        summary: str = "",
        detail: Optional[Dict[str, Any]] = None,
        batch_id: str = "",
        plan_id: str = "",
        grant_id: str = "",
        latency_ms: Optional[int] = None,
    ) -> None:
        srv = self._config_manager.config.server
        if not srv.save_reasoning_trace:
            return
        limit = max(50, int(srv.reasoning_trace_limit))
        resolved_name = display_name.strip()
        with self._db.session() as session:
            if not resolved_name or resolved_name == session_id:
                chat_rec = session.get(ChatSessionRecord, session_id)
                if chat_rec is not None and chat_rec.display_name:
                    resolved_name = chat_rec.display_name
            rec = ReasoningTraceRecord(
                session_id=session_id,
                display_name=resolved_name or session_id,
                batch_id=batch_id,
                plan_id=plan_id,
                grant_id=grant_id,
                stage=stage,
                action=action,
                summary=summary[:400],
                detail_json=json.dumps(detail or {}, ensure_ascii=False)[:8000],
                latency_ms=latency_ms,
                status="error" if action == "error" else "ok",
                created_at=time.time(),
            )
            session.add(rec)
            session.flush()
            stale_ids = list(
                session.exec(
                    select(ReasoningTraceRecord.id)
                    .order_by(ReasoningTraceRecord.id.desc())  # type: ignore[union-attr]
                    .offset(limit)
                ).all()
            )
            for old_id in stale_ids:
                if old_id is None:
                    continue
                old_row = session.get(ReasoningTraceRecord, old_id)
                if old_row is not None:
                    session.delete(old_row)

    async def _record_trace(
        self,
        *,
        session_id: str,
        display_name: str,
        stage: str,
        action: str = "",
        summary: str = "",
        detail: Optional[Dict[str, Any]] = None,
        batch_id: str = "",
        plan_id: str = "",
        grant_id: str = "",
        latency_ms: Optional[int] = None,
    ) -> None:
        if not self._config_manager.config.server.save_reasoning_trace:
            return
        try:
            await asyncio.to_thread(
                self._record_trace_sync,
                session_id=session_id,
                display_name=display_name,
                stage=stage,
                action=action,
                summary=summary,
                detail=detail,
                batch_id=batch_id,
                plan_id=plan_id,
                grant_id=grant_id,
                latency_ms=latency_ms,
            )
        except Exception as exc:
            logger.debug("记录推理追踪失败 (%s/%s): %s", stage, session_id, exc)

    def _insert_plan_sync(self, plan: McpPlanRecord) -> None:
        with self._db.session() as session:
            session.add(plan)

    def _get_plan_sync(self, plan_id: str) -> Optional[McpPlanRecord]:
        with self._db.session(auto_commit=False) as session:
            return session.get(McpPlanRecord, plan_id)

    def _update_plan_status_sync(self, plan_id: str, status: str) -> None:
        with self._db.session() as session:
            rec = session.get(McpPlanRecord, plan_id)
            if rec is not None:
                rec.status = status
                session.add(rec)

    def _get_operation_sync(self, grant_id: str, idempotency_key: str) -> Optional[McpOperationRecord]:
        with self._db.session(auto_commit=False) as session:
            stmt = select(McpOperationRecord).where(
                McpOperationRecord.grant_id == grant_id,
                McpOperationRecord.idempotency_key == idempotency_key,
            )
            return session.exec(stmt).first()

    def _start_operation_sync(self, op: McpOperationRecord, plan_id: str) -> int:
        with self._db.session() as session:
            session.add(op)
            plan = session.get(McpPlanRecord, plan_id)
            if plan is not None:
                plan.status = "EXECUTING"
                session.add(plan)
            session.flush()
            return int(op.id or 0)

    def _finish_operation_sync(
        self,
        op_id: int,
        plan_id: str,
        op_status: str,
        plan_status: str,
        receipt_json: str,
        error_message: str,
    ) -> None:
        with self._db.session() as session:
            op = session.get(McpOperationRecord, op_id)
            if op is not None:
                op.status = op_status
                op.receipt_json = receipt_json
                op.error_message = error_message
                op.updated_at = time.time()
                session.add(op)
            plan = session.get(McpPlanRecord, plan_id)
            if plan is not None:
                plan.status = plan_status
                session.add(plan)

    @staticmethod
    def _json_result(payload: Dict[str, Any]) -> List[types.TextContent]:
        return [types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))]

    @staticmethod
    def _build_content_list(
        payload: Dict[str, Any],
        images: List[types.ImageContent],
    ) -> List[types.TextContent | types.ImageContent]:
        items: List[types.TextContent | types.ImageContent] = [
            types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        ]
        items.extend(images)
        return items


def _hash_send_request(
    plan_id: str,
    text: str,
    bubbles: Optional[List[str]],
    quote: Any,
    mention_ids: List[str],
) -> str:
    body = json.dumps(
        {
            "plan_id": plan_id,
            "text": text,
            "bubbles": bubbles,
            "quote": quote,
            "mention_ids": mention_ids,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return sha256(body.encode("utf-8")).hexdigest()


def _hash_execute_request(
    *,
    batch_id: str,
    session_id: str,
    text: str,
    bubbles: Optional[List[str]],
    emoji_query: str,
    emoji_hash: str,
    quote: Any,
    mention_ids: List[str],
    attachment_ids: dict[str, list[str]] | None = None,
) -> str:
    payload: Dict[str, Any] = {
        "batch_id": batch_id,
        "session_id": session_id,
        "text": text,
        "bubbles": bubbles,
        "emoji_query": emoji_query,
        "emoji_hash": emoji_hash,
        "quote": quote,
        "mention_ids": mention_ids,
    }
    payload.update(attachment_ids or {})
    body = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
    )
    return sha256(body.encode("utf-8")).hexdigest()
