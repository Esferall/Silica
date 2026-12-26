"""Focus group runtime and manager with per-session debouncing and offline DB ingestion."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4
from weakref import WeakValueDictionary

from sqlmodel import col, select

import asyncio
import json
import re
import sqlite3
import time

from maibot_mcp.core.config import AppConfig, ConfigManager, FocusGroupConfig, MessageFilterConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import BotInterestRecord, ChatSessionRecord, FocusCheckpointRecord, MessageRecord, PersonRecord
from maibot_mcp.core.turn_control import TurnControl
from maibot_mcp.onebot.models import InboundEvent, InboundImage, parse_session_id

from .debouncer import MessageDebouncer
from .sharing import SharingGroupResolver, resolve_effective_talk_value, rule_matches
from .turn_gate import RECENT_PRESENCE_WINDOW_SECONDS, GroupSessionTurnGate, TurnGateOutcome

logger = get_logger("focus")

PostIngestHook = Callable[[InboundEvent], Awaitable[None]]
PreIngestHook = Callable[[InboundEvent], Awaitable[None]]
CommandDeniedHook = Callable[[InboundEvent, str], Awaitable[None]]
PluginCommandHook = Callable[[InboundEvent], Awaitable[bool]]

CLEAR_CONTEXT_COMMAND = "/clear"
_BASE64_MEDIA_KEYS = frozenset({"file", "url", "data", "content"})
_INLINE_BASE64_MIN_LEN = 2048
_RAW_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=\s_-]+$")


def _strip_base64_value(raw: str) -> Optional[str]:
    """If `raw` contains an inline base64 media payload, replace it with a compact hash/size reference."""
    val = raw.strip()
    if not val:
        return None
    payload = ""
    if val.startswith("base64://"):
        payload = val[len("base64://") :]
    elif val.startswith("data:") and ";base64," in val[:96]:
        payload = val.split(";base64,", 1)[1]
    elif len(val) >= _INLINE_BASE64_MIN_LEN and _RAW_BASE64_RE.fullmatch(val) is not None:
        payload = val
    else:
        return None
    digest = sha256(payload.encode("ascii", errors="ignore")).hexdigest()[:16]
    est_bytes = (len(payload) * 3) // 4
    return f"base64_stripped:sha256:{digest}:bytes={est_bytes}"


def sanitize_segments_for_storage(segments: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """Return a storage-safe copy of OneBot segments with inline Base64 blobs replaced by compact refs."""
    if not segments:
        return [], 0
    cleaned: List[Dict[str, Any]] = []
    stripped_count = 0
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        seg_copy = dict(seg)
        data = seg_copy.get("data")
        if isinstance(data, dict):
            data_copy = dict(data)
            for k, v in list(data_copy.items()):
                if not isinstance(v, str):
                    continue
                if k in _BASE64_MEDIA_KEYS or v.startswith("base64://") or (v.startswith("data:") and ";base64," in v[:96]):
                    replacement = _strip_base64_value(v)
                    if replacement is not None:
                        data_copy[k] = replacement
                        stripped_count += 1
            seg_copy["data"] = data_copy
        cleaned.append(seg_copy)
    return cleaned, stripped_count


def compact_base64_segments_sync(
    db_path: Path,
    *,
    dry_run: bool = True,
    vacuum: bool = True,
    batch_size: int = 200,
) -> Dict[str, Any]:
    """Strip inline Base64 blobs from historical `messages.segments_json` rows and optionally VACUUM."""
    conn = sqlite3.connect(str(db_path))
    rows_scanned = 0
    rows_updated = 0
    blobs_stripped = 0
    bytes_before = 0
    bytes_after = 0
    try:
        file_bytes_before = db_path.stat().st_size if db_path.is_file() else 0
        cursor = conn.execute(
            "SELECT id, segments_json FROM messages "
            "WHERE segments_json LIKE '%base64://%' OR segments_json LIKE '%;base64,%'"
        )
        pending_updates: List[Tuple[str, int]] = []
        for row_id, raw_json in cursor.fetchall():
            rows_scanned += 1
            raw_str = str(raw_json or "[]")
            bytes_before += len(raw_str.encode("utf-8"))
            try:
                segs = json.loads(raw_str)
            except ValueError:
                bytes_after += len(raw_str.encode("utf-8"))
                continue
            if not isinstance(segs, list):
                bytes_after += len(raw_str.encode("utf-8"))
                continue
            sanitized, n_stripped = sanitize_segments_for_storage(segs)
            if n_stripped <= 0:
                bytes_after += len(raw_str.encode("utf-8"))
                continue
            new_str = json.dumps(sanitized, ensure_ascii=False)
            bytes_after += len(new_str.encode("utf-8"))
            blobs_stripped += n_stripped
            rows_updated += 1
            if not dry_run:
                pending_updates.append((new_str, int(row_id)))
                if len(pending_updates) >= batch_size:
                    conn.executemany("UPDATE messages SET segments_json = ? WHERE id = ?", pending_updates)
                    conn.commit()
                    pending_updates.clear()
        if not dry_run and pending_updates:
            conn.executemany("UPDATE messages SET segments_json = ? WHERE id = ?", pending_updates)
            conn.commit()
            pending_updates.clear()
        if not dry_run and rows_updated > 0:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if vacuum:
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        file_bytes_after = db_path.stat().st_size if db_path.is_file() else 0
    finally:
        conn.close()
    return {
        "dry_run": dry_run,
        "rows_scanned": rows_scanned,
        "rows_updated": rows_updated,
        "blobs_stripped": blobs_stripped,
        "segments_bytes_before": bytes_before,
        "segments_bytes_after": bytes_after,
        "file_bytes_before": file_bytes_before,
        "file_bytes_after": file_bytes_after,
    }


def matches_message_filter(text: str, cfg: MessageFilterConfig) -> Optional[str]:
    """Return a filter reason if text matches any configured ban_words or ban_msgs_regex."""
    cleaned = text or ""
    if not cleaned:
        return None
    lowered = cleaned.lower()
    for word in cfg.ban_words:
        token = word.strip()
        if token and token.lower() in lowered:
            return f"ban_word:{token}"
    for pattern in cfg.ban_msgs_regex:
        pat = pattern.strip()
        if not pat:
            continue
        try:
            if re.search(pat, cleaned):
                return f"ban_regex:{pat}"
        except re.error as exc:
            logger.warning("忽略非法屏蔽正则 %r: %s", pat, exc)
    return None


@dataclass
class _SessionBuffer:
    session_id: str
    chat_type: str
    display_name: str
    debouncer: MessageDebouncer = field(default_factory=MessageDebouncer)
    pending_events: List[InboundEvent] = field(default_factory=list)
    gated_events: List[InboundEvent] = field(default_factory=list)
    timer_task: Optional[asyncio.Task[None]] = None
    gate_timer_task: Optional[asyncio.Task[None]] = None
    last_debounce_reason: str = ""
    group_gate: Optional[GroupSessionTurnGate] = None
    private_wait_until_mono: float = 0.0


MAX_CHAT_CONTINUES = 3


@dataclass
class FocusBatch:
    batch_id: str
    group_id: str
    created_at: float
    expires_at: float
    events: List[InboundEvent]
    session_watermarks: Dict[str, int]
    session_names: Dict[str, str]
    session_clear_epochs: Dict[str, int] = field(default_factory=dict)
    recalled_msg_ids: set[Tuple[str, str]] = field(default_factory=set)
    settled: bool = False
    bridge_epoch: int = 0
    continue_depth: int = 0
    interrupted: bool = False
    control: TurnControl = field(default_factory=TurnControl, repr=False, compare=False)
    new_interest: Optional[Dict[str, str]] = None


class FocusGroupRuntime:
    """Manages per-session debounce buffers, ready queue, watermarks, and pause state for one Focus group."""

    def __init__(
        self,
        group_config: FocusGroupConfig,
        config_manager: ConfigManager,
        db: DatabaseManager,
    ) -> None:
        self.config = group_config
        self._config_manager = config_manager
        self._db = db

        self._sequence: int = 0
        self._considered_seq: Dict[str, int] = {}
        self._latest_non_self_seq: Dict[str, int] = {}
        self._session_names: Dict[str, str] = {}
        self._buffers: Dict[str, _SessionBuffer] = {}
        self._ready_events: List[InboundEvent] = []
        self._ready_event = asyncio.Event()
        self._waiter_events: set[asyncio.Event] = set()
        self._wait_wakeup_event = asyncio.Event()
        self._paused: bool = False
        self._wait_until: Optional[float] = None
        self._consecutive_silence_count: int = 0
        self._consecutive_stale_count: Dict[str, int] = {}
        self._recalled_messages: OrderedDict[Tuple[str, str], float] = OrderedDict()
        self._backoff_pending_counter: int = 0
        self._active_batches: Dict[str, FocusBatch] = {}
        # Only the same authenticated channel worker can pick up a requested next turn.
        self._chat_continues: Dict[Tuple[str, str], FocusBatch] = {}
        self._batch_settled_events: OrderedDict[str, asyncio.Event] = OrderedDict()
        self._cleared_batch_ids: OrderedDict[str, float] = OrderedDict()
        self._pending_context_rotations: set[str] = set()
        self._session_clear_epoch: Dict[str, int] = {}
        self._active_sid_waiters: Dict[str, int] = {}
        self._last_sid_poll_at: Dict[str, float] = {}
        self._last_agent_poll_at: Optional[float] = None
        self._last_agent_grant_id: str = ""
        self._active_waiters: int = 0
        self._load_checkpoint_sync()

    @property
    def group_id(self) -> str:
        return self.config.id

    @property
    def paused(self) -> bool:
        return self._paused

    def _load_checkpoint_sync(self) -> None:
        now_wall = time.time()
        with self._db.session(auto_commit=False) as session:
            record = session.get(FocusCheckpointRecord, self.group_id)
            if record is not None:
                self._sequence = int(record.sequence)
                try:
                    loaded = json.loads(record.considered_json or "{}")
                    if isinstance(loaded, dict):
                        self._considered_seq = {str(k): int(v) for k, v in loaded.items()}
                except ValueError:
                    self._considered_seq = {}

            chat_rows = list(session.exec(select(ChatSessionRecord)).all())
            for chat_row in chat_rows:
                if not any(
                    rule_matches(rule, chat_row.platform, chat_row.chat_type, chat_row.target_id)
                    for rule in self.config.targets
                ):
                    continue
                self._session_names[chat_row.session_id] = chat_row.display_name or chat_row.session_id
                if chat_row.chat_type != "group":
                    continue
                buf = self._get_or_create_buffer(chat_row.session_id, "group")
                if buf.group_gate is None:
                    continue
                recent_stmt = select(MessageRecord).where(
                    MessageRecord.session_id == chat_row.session_id,
                    MessageRecord.event_kind == "message",
                    MessageRecord.timestamp >= now_wall - RECENT_PRESENCE_WINDOW_SECONDS,
                )
                recent_rows = list(session.exec(recent_stmt).all())
                last_self_stmt = (
                    select(MessageRecord)
                    .where(
                        MessageRecord.session_id == chat_row.session_id,
                        MessageRecord.is_self == True,  # noqa: E712
                    )
                    .order_by(MessageRecord.timestamp.desc())  # type: ignore[union-attr]
                    .limit(1)
                )
                last_self_row = session.exec(last_self_stmt).first()
                buf.group_gate.activity.seed(
                    [
                        (float(r.timestamp if r.is_self else (r.received_at or r.timestamp)), bool(r.is_self))
                        for r in recent_rows
                    ],
                    last_self_at=float(last_self_row.timestamp) if last_self_row is not None else None,
                )

    def _save_checkpoint_sync(self) -> None:
        with self._db.session() as session:
            record = session.get(FocusCheckpointRecord, self.group_id)
            if record is None:
                record = FocusCheckpointRecord(group_id=self.group_id)
                session.add(record)
            record.sequence = self._sequence
            record.considered_json = json.dumps(self._considered_seq, ensure_ascii=False)
            record.wait_until = self._wait_until
            record.updated_at = time.time()

    async def save_checkpoint(self) -> None:
        await asyncio.to_thread(self._save_checkpoint_sync)

    def matches(self, event: InboundEvent) -> bool:
        if not self.config.enabled:
            return False
        return any(rule_matches(rule, event.platform, event.chat_type, event.target_id) for rule in self.config.targets)

    def update_config(self, new_config: FocusGroupConfig) -> None:
        self.config = new_config

    def _next_seq(self) -> int:
        self._sequence += 1
        return self._sequence

    def _debounce_mode_for(self, chat_type: str) -> str:
        timing = self._config_manager.config.reply_timing
        return timing.group_debounce_mode if chat_type == "group" else timing.private_debounce_mode

    def _get_or_create_buffer(self, session_id: str, chat_type: str) -> _SessionBuffer:
        buf = self._buffers.get(session_id)
        display_name = self._session_names.get(session_id, session_id)
        if buf is None:
            buf = _SessionBuffer(
                session_id=session_id,
                chat_type=chat_type,
                display_name=display_name,
                group_gate=GroupSessionTurnGate() if chat_type == "group" else None,
            )
            self._buffers[session_id] = buf
        else:
            buf.display_name = display_name
            if chat_type == "group" and buf.group_gate is None:
                buf.group_gate = GroupSessionTurnGate()
        return buf

    def enqueue_event(self, event: InboundEvent) -> None:
        """Accept a persisted inbound event into this Focus group."""
        self._session_names[event.session_id] = event.display_name or self._session_names.get(event.session_id, event.session_id)
        if event.event_kind == "recall":
            recalled_id = (event.reply_to_msg_id or event.platform_msg_id).strip()
            if recalled_id and not recalled_id.startswith("recall:"):
                self._record_recalled_message(event.session_id, recalled_id)

        buf = self._get_or_create_buffer(event.session_id, event.chat_type)
        wall_now = time.time()
        if buf.group_gate is not None and event.event_kind == "message":
            act_ts = (event.timestamp if event.is_self else event.received_at) or event.timestamp or wall_now
            buf.group_gate.activity.observe(float(act_ts), is_self=event.is_self)

        if event.is_self or event.is_command:
            return
        cfg = self._config_manager.config
        chat_override = cfg.chat_overrides.get(event.session_id)
        if chat_override is not None and chat_override.paused == "on":
            return
        if event.chat_type == "private" and cfg.reply_timing.private_reply_paused:
            if chat_override is None or chat_override.paused != "off":
                return

        # Align with MaiBot: notify events (recall/reaction/non-bot poke) do not trigger debounce
        # or wake the Planner on their own; they ride along if a real message flushes.
        if event.is_notify and not (event.event_kind == "poke" and event.is_at_bot):
            seq = self._next_seq()
            event.focus_seq = seq
            buf.gated_events.append(event)
            self._prune_gated_buffer(buf)
            return

        if event.event_kind in ("schedule", "proactive"):
            seq = self._next_seq()
            event.focus_seq = seq
            self._latest_non_self_seq[event.session_id] = seq
            buf.gated_events.append(event)
            self._flush_buffer(buf, on_new_message=False, bypass_gate=True)
            return

        names = [cfg.personality.nickname, *cfg.personality.alias_names]
        is_mentioned = GroupSessionTurnGate.is_event_mentioned(event, names)
        bypass_at = event.is_at_bot and cfg.reply_timing.inevitable_at_reply
        bypass_mention = is_mentioned and cfg.reply_timing.mentioned_bot_reply
        if event.chat_type == "group":
            eff_talk, _ = resolve_effective_talk_value(cfg.reply_timing, event.session_id)
            if eff_talk <= 0.0 and not (bypass_at or bypass_mention):
                return

        now_mono = time.monotonic()
        if self._wait_until is not None and now_mono < self._wait_until:
            self._backoff_pending_counter += 1
            bypass_count = cfg.reply_timing.no_action_backoff_bypass_pending_count
            if bypass_at or bypass_mention or (bypass_count > 0 and self._backoff_pending_counter >= bypass_count):
                self._wait_until = None
                self._backoff_pending_counter = 0
                self._wait_wakeup_event.set()

        seq = self._next_seq()
        event.focus_seq = seq
        self._latest_non_self_seq[event.session_id] = seq

        buf.pending_events.append(event)
        mode = self._debounce_mode_for(event.chat_type)
        is_pure_emoji = event.is_pure_emoji or event.event_kind in ("reaction", "recall")
        buf.last_debounce_reason = buf.debouncer.observe(
            author=event.sender_id or event.session_id,
            is_bare_image=event.is_bare_image,
            is_pure_emoji=is_pure_emoji,
            at_bot=event.is_at_bot,
            received_at=event.received_at or wall_now,
            wall_time=wall_now,
            now=now_mono,
            mode=mode,  # type: ignore[arg-type]
            chat_type=event.chat_type,
            text=(event.pure_text or event.plain_text),
            is_voice=bool(event.audios),
        )
        if mode == "off" or (buf.debouncer.deadline is not None and buf.debouncer.deadline <= now_mono):
            self._flush_buffer(buf, on_new_message=True)
        elif buf.timer_task is None or buf.timer_task.done():
            buf.timer_task = asyncio.create_task(
                self._debounce_timer(buf),
                name=f"focus.debounce.{self.group_id}.{event.session_id}",
            )

    async def _debounce_timer(self, buf: _SessionBuffer) -> None:
        try:
            while True:
                buf.debouncer.changed.clear()
                deadline = buf.debouncer.deadline
                if deadline is None:
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._flush_buffer(buf, on_new_message=True)
                    return
                try:
                    await asyncio.wait_for(buf.debouncer.changed.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    if buf.debouncer.deadline is not None and buf.debouncer.deadline <= time.monotonic() + 1e-4:
                        self._flush_buffer(buf, on_new_message=True)
                        return
        except asyncio.CancelledError:
            raise

    def _arm_gate_timer(self, buf: _SessionBuffer, delay_seconds: float) -> None:
        if buf.gate_timer_task is not None and not buf.gate_timer_task.done():
            buf.gate_timer_task.cancel()
        buf.gate_timer_task = asyncio.create_task(
            self._gate_timer(buf, max(0.01, float(delay_seconds))),
            name=f"focus.gate_delay.{self.group_id}.{buf.session_id}",
        )

    async def _gate_timer(self, buf: _SessionBuffer, delay_seconds: float) -> None:
        try:
            await asyncio.sleep(delay_seconds)
            if buf.timer_task is not None and not buf.timer_task.done():
                return
            self._flush_buffer(buf, on_new_message=False)
        except asyncio.CancelledError:
            raise

    def _prune_gated_buffer(self, buf: _SessionBuffer) -> None:
        if not buf.gated_events:
            return
        considered = self._considered_seq.get(buf.session_id, 0)
        buf.gated_events = [ev for ev in buf.gated_events if ev.focus_seq > considered]
        max_cap = max(10, int(self._config_manager.config.reply_timing.max_context_size))
        if len(buf.gated_events) > max_cap:
            dropped = buf.gated_events[:-max_cap]
            buf.gated_events = buf.gated_events[-max_cap:]
            if dropped:
                self._considered_seq[buf.session_id] = max(considered, dropped[-1].focus_seq)

    def _notify_ready_waiters(self) -> None:
        self._ready_event.set()
        for waiter_ev in list(self._waiter_events):
            waiter_ev.set()

    def _release_gated_to_ready(self, buf: _SessionBuffer) -> None:
        if buf.gate_timer_task is not None and not buf.gate_timer_task.done():
            buf.gate_timer_task.cancel()
            buf.gate_timer_task = None
        if buf.gated_events:
            self._ready_events.extend(buf.gated_events)
            buf.gated_events.clear()
            if not self._paused:
                self._notify_ready_waiters()

    def _flush_buffer(self, buf: _SessionBuffer, *, on_new_message: bool = True, bypass_gate: bool = False) -> None:
        if buf.pending_events:
            buf.gated_events.extend(buf.pending_events)
            buf.pending_events.clear()
        buf.debouncer.consume()
        self._prune_gated_buffer(buf)
        if not buf.gated_events:
            return

        if bypass_gate:
            self._release_gated_to_ready(buf)
            return

        now_mono = time.monotonic()
        if buf.chat_type != "group" or buf.group_gate is None:
            if on_new_message and buf.private_wait_until_mono > 0.0:
                buf.private_wait_until_mono = 0.0
            elif buf.private_wait_until_mono > now_mono:
                self._arm_gate_timer(buf, buf.private_wait_until_mono - now_mono)
                return
            self._release_gated_to_ready(buf)
            return

        cfg = self._config_manager.config
        eff_talk, _ = resolve_effective_talk_value(cfg.reply_timing, buf.session_id)
        names = [cfg.personality.nickname, *cfg.personality.alias_names]
        gate = buf.group_gate
        if cfg.reply_timing.group_dynamic_gate_enabled:
            outcome = gate.evaluate(
                buf.gated_events,
                frequency=eff_talk,
                bot_names=names,
                cfg=cfg.reply_timing,
                now_wall=time.time(),
                now_mono=now_mono,
                on_new_message_arrival=on_new_message,
            )
        else:
            forced = gate.has_forced_trigger(buf.gated_events, bot_names=names, cfg=cfg.reply_timing)
            if forced:
                gate.wait_state.clear()
                outcome = TurnGateOutcome(decision="trigger", detail="强制触发(动态门控已关闭)")
            else:
                wait_rem = gate.wait_state.remaining_seconds(now_mono)
                backoff_rem = gate.idle_backoff.get_delay_seconds(len(buf.gated_events), cfg.reply_timing, now_mono)
                delay_rem = max(wait_rem, backoff_rem)
                if delay_rem > 0.0:
                    outcome = TurnGateOutcome(decision="delay", detail=f"延迟等待 {delay_rem:.1f}s", delay_seconds=delay_rem)
                else:
                    outcome = TurnGateOutcome(decision="trigger", detail="动态门控已关闭直接放行")
            gate.last_detail = outcome.detail

        if outcome.decision == "trigger":
            logger.info("群触发放行 [%s]: %s", buf.display_name, outcome.detail)
            self._release_gated_to_ready(buf)
        elif outcome.decision == "delay":
            logger.debug("群触发延后 [%s]: %s", buf.display_name, outcome.detail)
            self._arm_gate_timer(buf, outcome.delay_seconds)
        else:
            logger.info("群触发攒批(不唤醒Planner) [%s]: %s", buf.display_name, outcome.detail)

    def flush_session(self, session_id: str) -> None:
        """Immediately flush pending & gated events for a single session into the ready queue."""
        buf = self._buffers.get(session_id)
        if buf is None:
            return
        if buf.timer_task is not None and not buf.timer_task.done():
            buf.timer_task.cancel()
            buf.timer_task = None
        if buf.gate_timer_task is not None and not buf.gate_timer_task.done():
            buf.gate_timer_task.cancel()
            buf.gate_timer_task = None
        self._flush_buffer(buf, on_new_message=False, bypass_gate=True)

    def has_ready_unconsidered(self) -> bool:
        self._prune_ready_events()
        return bool(self._ready_events)

    def _prune_ready_events(self) -> None:
        if not self._ready_events:
            return
        self._ready_events = [
            ev for ev in self._ready_events if ev.focus_seq > self._considered_seq.get(ev.session_id, 0)
        ]

    def _prune_expired_batches(self) -> None:
        now = time.monotonic()
        expired = [bid for bid, batch in self._active_batches.items() if batch.expires_at <= now]
        for bid in expired:
            self._active_batches.pop(bid, None)
        if expired:
            for key, prev in list(self._chat_continues.items()):
                if prev.expires_at <= now:
                    del self._chat_continues[key]

    def _build_batch(self, events: List[InboundEvent]) -> FocusBatch:
        self._prune_expired_batches()
        ttl = self._config_manager.config.server.batch_ttl_seconds
        now = time.monotonic()
        watermarks: Dict[str, int] = {}
        names: Dict[str, str] = {}
        for ev in events:
            prev = watermarks.get(ev.session_id, 0)
            if ev.focus_seq > prev:
                watermarks[ev.session_id] = ev.focus_seq
            names[ev.session_id] = self._session_names.get(ev.session_id, ev.display_name or ev.session_id)
        batch = FocusBatch(
            batch_id=f"bat_{uuid4().hex[:12]}",
            group_id=self.group_id,
            created_at=now,
            expires_at=now + ttl,
            events=list(events),
            session_watermarks=watermarks,
            session_names=names,
            session_clear_epochs={sid: self.clear_epoch(sid) for sid in watermarks},
            recalled_msg_ids={
                (ev.session_id, ev.platform_msg_id)
                for ev in events
                if ev.platform_msg_id and (ev.session_id, ev.platform_msg_id) in self._recalled_messages
            },
        )
        self._active_batches[batch.batch_id] = batch
        self._batch_settled_events[batch.batch_id] = asyncio.Event()
        while len(self._batch_settled_events) > 256:
            _, old_ev = self._batch_settled_events.popitem(last=False)
            old_ev.set()
        return batch

    def interrupt_chat_continue(self, sid: str) -> None:
        for key in [k for k in self._chat_continues if k[1] == sid]:
            del self._chat_continues[key]
        for batch in self._active_batches.values():
            if batch.bridge_epoch and sid in batch.session_watermarks:
                batch.interrupted = True
                if batch.continue_depth and not batch.settled:
                    self.mark_batch_settled(batch.batch_id)

    def request_chat_continue(self, grant_id: str, sid: str, batch: FocusBatch) -> None:
        if (not batch.bridge_epoch or batch.continue_depth >= MAX_CHAT_CONTINUES or batch.interrupted
                or self.get_batch(batch.batch_id) is not batch or not batch.settled
                or self.is_session_stale(sid, batch.session_watermarks[sid])
                or self.proactive_block_reason(sid, parse_session_id(sid)[1])):
            return
        self._chat_continues[(grant_id, sid)] = batch
        self._notify_ready_waiters()

    def _take_chat_continue(self, grant_id: str, sid: str, epoch: int) -> Optional[FocusBatch]:
        prev = self._chat_continues.pop((grant_id, sid), None)
        if prev is None or prev.bridge_epoch != epoch or prev.interrupted:
            return None
        kind = parse_session_id(sid)[1]
        if kind == "group" and not self._config_manager.config.reply_timing.group_continue_chat:
            return None
        if (self.get_batch(prev.batch_id) is not prev or self.proactive_block_reason(sid, kind)
                or self.is_session_stale(sid, prev.session_watermarks[sid])
                or self.clear_epoch(sid) != prev.session_clear_epochs[sid]):
            return None
        # This turn has no new inbound message. Keep the last real watermark so a
        # user interruption cannot be consumed or acknowledged by the continuation.
        batch = self._build_batch([])
        batch.session_watermarks[sid] = prev.session_watermarks[sid]
        batch.session_clear_epochs[sid] = prev.session_clear_epochs[sid]
        batch.session_names[sid] = prev.session_names[sid]
        batch.bridge_epoch = epoch
        batch.continue_depth = prev.continue_depth + 1
        batch.new_interest = prev.new_interest
        return batch

    def get_batch(self, batch_id: str) -> Optional[FocusBatch]:
        self._prune_expired_batches()
        return self._active_batches.get(batch_id)

    def current_batch_for(self, grant_id: str, sid: str) -> Optional[FocusBatch]:
        """Resolve only unambiguous session-scoped calls, never infer private data access."""
        self._prune_expired_batches()
        candidates = [
            b for b in self._active_batches.values()
            if not b.settled and b.control.owner == grant_id and (not sid or sid in b.session_watermarks)
        ]
        return candidates[0] if len(candidates) == 1 else None

    def unsettled_batch_session_ids(self) -> set[str]:
        """Return session_ids belonging to currently active, unsettled batches."""
        self._prune_expired_batches()
        active_sids: set[str] = set()
        for bid, batch in self._active_batches.items():
            settled_ev = self._batch_settled_events.get(bid)
            if settled_ev is None or not settled_ev.is_set():
                active_sids.update(batch.session_watermarks.keys())
        return active_sids

    def allowed_private_context_session_ids(self, *, batch_id: str = "") -> set[str]:
        """Return session_ids proven by an explicit unexpired batch_id (fail-closed when omitted)."""
        cleaned_bid = batch_id.strip()
        if not cleaned_bid:
            return set()
        batch = self.get_batch(cleaned_bid)
        return set(batch.session_watermarks.keys()) if batch is not None else set()

    def mark_batch_settled(self, batch_id: str) -> None:
        """Signal that a batch's send/acknowledge phase has finished so pipelined wait_events can proceed."""
        cleaned = batch_id.strip()
        if not cleaned:
            return
        batch = self._active_batches.get(cleaned)
        if batch is not None:
            batch.settled = True
        ev = self._batch_settled_events.get(cleaned)
        if ev is None:
            ev = asyncio.Event()
            self._batch_settled_events[cleaned] = ev
            while len(self._batch_settled_events) > 256:
                _, old_ev = self._batch_settled_events.popitem(last=False)
                old_ev.set()
        ev.set()

    def is_batch_settled(self, batch_id: str) -> bool:
        """Return True if batch_id is missing, expired, or has already been settled/completed."""
        cleaned = batch_id.strip()
        if not cleaned:
            return True
        batch = self.get_batch(cleaned)
        if batch is None or batch.settled:
            return True
        ev = self._batch_settled_events.get(cleaned)
        return bool(ev is not None and ev.is_set())

    async def wait_for_batch_settled(
        self,
        batch_id: str,
        *,
        timeout: float,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> bool:
        """Wait until batch_id is marked settled, unknown/already pruned, timed out, or cancelled."""
        cleaned = batch_id.strip()
        if not cleaned or timeout <= 0:
            return True
        ev = self._batch_settled_events.get(cleaned)
        if ev is None or ev.is_set():
            return True
        cancelled = await self._sleep_or_interrupt(timeout, cancel_event, ev)
        if cancelled:
            return False
        return ev.is_set()

    def _record_recalled_message(self, session_id: str, platform_msg_id: str) -> None:
        cleaned = platform_msg_id.strip()
        if not cleaned:
            return
        key = (session_id, cleaned)
        self._recalled_messages[key] = time.monotonic()
        self._recalled_messages.move_to_end(key)
        for batch in self._active_batches.values():
            if any(ev.session_id == session_id and ev.platform_msg_id == cleaned for ev in batch.events):
                batch.recalled_msg_ids.add(key)
        if len(self._recalled_messages) > 1024:
            live_keys = {
                (ev.session_id, ev.platform_msg_id)
                for ev in self._ready_events
                if ev.platform_msg_id
            }
            for buf in self._buffers.values():
                for ev in (*buf.pending_events, *buf.gated_events):
                    if ev.platform_msg_id:
                        live_keys.add((ev.session_id, ev.platform_msg_id))
            for old_k in list(self._recalled_messages.keys()):
                if len(self._recalled_messages) <= 1024:
                    break
                if old_k not in live_keys:
                    self._recalled_messages.pop(old_k, None)

    def is_message_recalled(self, session_id: str, platform_msg_id: str) -> bool:
        """Return True if the specified message in session_id has been recalled (including pinned on active batches)."""
        cleaned = platform_msg_id.strip()
        if not cleaned:
            return False
        key = (session_id, cleaned)
        if key in self._recalled_messages:
            return True
        return any(key in b.recalled_msg_ids for b in self._active_batches.values())

    def is_session_stale(self, session_id: str, expected_watermark: int) -> bool:
        """Check whether a newer non-self event arrived in target session after expected_watermark."""
        latest = self._latest_non_self_seq.get(session_id, 0)
        return latest > expected_watermark

    def check_and_record_stale(
        self,
        session_id: str,
        expected_watermark: int,
        *,
        max_consecutive: int = 1,
    ) -> Tuple[bool, int]:
        """Check staleness with a per-session consecutive interrupt cap to prevent rapid-message livelock.

        Returns `(should_abort_stale, consecutive_stale_count)`:
        - `(False, 0)` when session is fresh.
        - `(True, count)` when stale and `count <= max_consecutive` (caller should abort and recompute).
        - `(False, count)` when stale and `count > max_consecutive` (anti-livelock bypass: caller sends
          current reply and acknowledges up to `expected_watermark`, leaving newer arrivals for next batch).
        """
        if not self.is_session_stale(session_id, expected_watermark):
            self._consecutive_stale_count.pop(session_id, None)
            return False, 0
        count = self._consecutive_stale_count.get(session_id, 0) + 1
        if count <= max(0, int(max_consecutive)):
            self._consecutive_stale_count[session_id] = count
            return True, count
        self._consecutive_stale_count.pop(session_id, None)
        return False, count

    def reset_stale_count(self, session_id: str) -> None:
        """Reset consecutive stale counter for a session."""
        self._consecutive_stale_count.pop(session_id, None)

    def get_updated_session_events(self, session_id: str, after_seq: int) -> List[InboundEvent]:
        """Flush session buffer and return all events newer than after_seq for stale recovery."""
        self.flush_session(session_id)
        return [ev for ev in self._ready_events if ev.session_id == session_id and ev.focus_seq > after_seq]

    def create_recovery_batch_for_session(self, session_id: str) -> Optional[FocusBatch]:
        """Flush target session and issue a fresh batch including its latest events."""
        self.flush_session(session_id)
        self._prune_ready_events()
        session_events = [ev for ev in self._ready_events if ev.session_id == session_id]
        if not session_events:
            return None
        return self._build_batch(session_events)

    async def acknowledge_sessions(self, watermarks: Dict[str, int]) -> None:
        """Advance considered_seq per session up to provided watermarks (never skipping newer arrivals)."""
        changed = False
        for session_id, seq in watermarks.items():
            prev = self._considered_seq.get(session_id, 0)
            if seq > prev:
                self._considered_seq[session_id] = seq
                changed = True
            buf = self._buffers.get(session_id)
            if buf is not None:
                self._prune_gated_buffer(buf)
        self._prune_ready_events()
        if not self._ready_events:
            self._ready_event.clear()
        if changed:
            await self.save_checkpoint()

    def set_wait_until(self, seconds: float) -> None:
        if seconds <= 0:
            self._wait_until = None
            self._wait_wakeup_event.set()
        else:
            self._wait_wakeup_event.clear()
            self._wait_until = time.monotonic() + seconds

    def set_session_wait(self, session_id: str, seconds: float) -> None:
        """Apply active wait(seconds) to a specific session without blocking other sessions."""
        buf = self._buffers.get(session_id)
        if buf is None:
            return
        now_mono = time.monotonic()
        bounded = max(0.0, float(seconds))
        if buf.chat_type == "group" and buf.group_gate is not None:
            buf.group_gate.wait_state.start(bounded, now_mono)
        else:
            buf.private_wait_until_mono = (now_mono + bounded) if bounded > 0.0 else 0.0
        if bounded > 0.0 and buf.gated_events:
            self._arm_gate_timer(buf, bounded)

    def record_session_silence(self, session_id: str) -> float:
        """Record a silence decision for a single session (group-only exponential backoff)."""
        buf = self._buffers.get(session_id)
        if buf is None or buf.chat_type != "group" or buf.group_gate is None:
            return 0.0
        delay = buf.group_gate.idle_backoff.record_silence(
            self._config_manager.config.reply_timing,
            time.monotonic(),
        )
        if delay > 0.0 and buf.gated_events:
            self._arm_gate_timer(buf, delay)
        return delay

    def record_silence(self) -> float:
        """Legacy group-level silence helper (kept for compatibility)."""
        self._consecutive_silence_count += 1
        rt = self._config_manager.config.reply_timing
        if not rt.no_action_backoff_enabled:
            return 0.0
        if self._consecutive_silence_count < rt.no_action_backoff_start_count:
            return 0.0
        exponent = self._consecutive_silence_count - rt.no_action_backoff_start_count
        delay = min(rt.no_action_backoff_cap_seconds, rt.no_action_backoff_base_seconds * (2 ** min(exponent, 10)))
        self._backoff_pending_counter = 0
        self.set_wait_until(delay)
        return float(delay)

    def reset_session_backoff(self, session_id: str) -> None:
        """Reset per-session idle backoff without affecting other sessions."""
        buf = self._buffers.get(session_id)
        if buf is not None and buf.group_gate is not None:
            buf.group_gate.idle_backoff.reset()
            self._consecutive_silence_count = 0
            self._backoff_pending_counter = 0

    def record_reply_activity(self, session_id: Optional[str] = None, *, delivered: bool = False) -> None:
        """Reset silence backoff (and record delivered reply quota) for target session only."""
        if session_id:
            buf = self._buffers.get(session_id)
            if buf is not None and buf.group_gate is not None:
                buf.group_gate.idle_backoff.reset()
                if delivered:
                    buf.group_gate.dynamic_gate.record_reply(time.time())
                self._consecutive_silence_count = 0
                self._backoff_pending_counter = 0
            return
        self._consecutive_silence_count = 0
        self._backoff_pending_counter = 0

    def _matching_ready_events(
        self,
        *,
        session_id: str = "",
        chat_type: str = "",
    ) -> List[InboundEvent]:
        self._prune_ready_events()
        if not self._ready_events:
            return []
        target_sid = session_id.strip()
        if target_sid:
            return [ev for ev in self._ready_events if ev.session_id == target_sid]
        target_type = chat_type.strip().lower()
        if target_type in ("private", "group"):
            return [ev for ev in self._ready_events if ev.chat_type == target_type]
        return list(self._ready_events)

    async def wait_for_batch(
        self,
        *,
        grant_id: str,
        deadline_monotonic: float,
        cancel_event: Optional[asyncio.Event] = None,
        session_id: str = "",
        chat_type: str = "",
        session_epoch: int = 0,
    ) -> Optional[FocusBatch]:
        """Wait until matching ready events are available, deadline expires, or cancelled."""
        self._active_waiters += 1
        self._last_agent_poll_at = time.time()
        self._last_agent_grant_id = grant_id
        waiter_ev = asyncio.Event()
        self._waiter_events.add(waiter_ev)
        target_sid = session_id.strip()
        target_type = chat_type.strip().lower()
        if target_sid:
            self._active_sid_waiters[target_sid] = self._active_sid_waiters.get(target_sid, 0) + 1
            self._last_sid_poll_at[target_sid] = time.time()
        is_private_scoped = target_type == "private"
        if not is_private_scoped and target_sid:
            try:
                _, parsed_type, _ = parse_session_id(target_sid)
                is_private_scoped = parsed_type == "private"
            except ValueError:
                is_private_scoped = False
        try:
            while True:
                now = time.monotonic()
                if cancel_event is not None and cancel_event.is_set():
                    return None

                if not is_private_scoped and self._wait_until is not None:
                    if now < self._wait_until:
                        sleep_for = min(self._wait_until - now, max(0.0, deadline_monotonic - now))
                        if sleep_for <= 0:
                            return None
                        self._wait_wakeup_event.clear()
                        cancelled = await self._sleep_or_interrupt(sleep_for, cancel_event, self._wait_wakeup_event)
                        if cancelled:
                            return None
                        continue
                    self._wait_until = None

                waiter_ev.clear()
                if self.has_pending_context_rotation(scope_sid=target_sid, scope_type=target_type):
                    return None
                if not self._paused:
                    matched = self._matching_ready_events(session_id=target_sid, chat_type=target_type)
                    if not self._ready_events:
                        self._ready_event.clear()
                    if matched:
                        batch = self._build_batch(matched)
                        batch.control.owner = grant_id
                        if target_sid and session_epoch and (
                            is_private_scoped or self._config_manager.config.reply_timing.group_continue_chat
                        ):
                            self._chat_continues.pop((grant_id, target_sid), None)
                            batch.bridge_epoch = session_epoch
                        return batch
                    if target_sid and session_epoch:
                        followup = self._take_chat_continue(grant_id, target_sid, session_epoch)
                        if followup is not None:
                            followup.control.owner = grant_id
                            return followup

                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    return None

                wait_tasks = [asyncio.create_task(waiter_ev.wait())]
                if cancel_event is not None:
                    wait_tasks.append(asyncio.create_task(cancel_event.wait()))
                try:
                    done, pending = await asyncio.wait(
                        wait_tasks,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    if not done:
                        return None
                except asyncio.CancelledError:
                    for task in wait_tasks:
                        task.cancel()
                    await asyncio.gather(*wait_tasks, return_exceptions=True)
                    raise
        finally:
            now_poll = time.time()
            if target_sid:
                rem = self._active_sid_waiters.get(target_sid, 0) - 1
                if rem > 0:
                    self._active_sid_waiters[target_sid] = rem
                else:
                    self._active_sid_waiters.pop(target_sid, None)
                self._last_sid_poll_at[target_sid] = now_poll
            self._waiter_events.discard(waiter_ev)
            self._active_waiters = max(0, self._active_waiters - 1)
            self._last_agent_poll_at = now_poll

    def has_recent_listener(self, session_id: str, *, grace_seconds: float = 45.0) -> bool:
        """Return True if an active or recently polling MCP waiter covers session_id."""
        sid = session_id.strip()
        now = time.time()
        if sid and self._active_sid_waiters.get(sid, 0) > 0:
            return True
        if sid and (now - self._last_sid_poll_at.get(sid, 0.0)) <= max(0.0, grace_seconds):
            return True
        sid_scoped_total = sum(self._active_sid_waiters.values())
        if self._active_waiters > sid_scoped_total:
            return True
        if (
            self._last_agent_poll_at is not None
            and not self._last_sid_poll_at
            and (now - self._last_agent_poll_at) <= max(0.0, grace_seconds)
        ):
            return True
        return False

    def proactive_block_reason(self, session_id: str, chat_type: str) -> Optional[str]:
        """Return a short reason if proactive wakeup should not fire for session_id right now."""
        if self._paused:
            return "group_paused"
        cfg = self._config_manager.config
        chat_override = cfg.chat_overrides.get(session_id)
        if chat_override is not None and chat_override.paused == "on":
            return "session_paused"
        if chat_type == "private" and cfg.reply_timing.private_reply_paused:
            if chat_override is None or chat_override.paused != "off":
                return "private_paused"
        if session_id in self.unsettled_batch_session_ids():
            return "busy_batch"
        self._prune_ready_events()
        if any(ev.session_id == session_id for ev in self._ready_events):
            return "busy_ready"
        buf = self._buffers.get(session_id)
        if buf is not None:
            self._prune_gated_buffer(buf)
            if buf.pending_events or buf.gated_events:
                return "busy_buffer"
        return None

    @staticmethod
    async def _sleep_or_cancel(seconds: float, cancel_event: Optional[asyncio.Event]) -> bool:
        if cancel_event is None:
            await asyncio.sleep(seconds)
            return False
        if cancel_event.is_set():
            return True
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    @staticmethod
    async def _sleep_or_interrupt(
        seconds: float,
        cancel_event: Optional[asyncio.Event],
        wakeup_event: asyncio.Event,
    ) -> bool:
        """Sleep up to seconds; return True only if cancelled, False if woken or timed out."""
        if cancel_event is not None and cancel_event.is_set():
            return True
        if wakeup_event.is_set():
            return False
        tasks: List[asyncio.Task[Any]] = [asyncio.create_task(wakeup_event.wait())]
        cancel_task: Optional[asyncio.Task[Any]] = None
        if cancel_event is not None:
            cancel_task = asyncio.create_task(cancel_event.wait())
            tasks.append(cancel_task)
        try:
            await asyncio.wait(tasks, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
            return bool(cancel_task is not None and cancel_task.done() and not cancel_task.cancelled())
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def pause(self) -> None:
        self._paused = True
        self._ready_event.clear()

    def resume(self) -> None:
        self._paused = False
        self._prune_ready_events()
        if self._ready_events:
            self._notify_ready_waiters()

    def clear_session_buffers(self, session_id: str) -> None:
        """Drop pending, gated, ready, and in-flight batches for a session, and flag context rotation (/clear)."""
        self.interrupt_chat_continue(session_id)
        latest = self._latest_non_self_seq.get(session_id, 0)
        if latest > self._considered_seq.get(session_id, 0):
            self._considered_seq[session_id] = latest
        buf = self._buffers.get(session_id)
        if buf is not None:
            if buf.timer_task is not None and not buf.timer_task.done():
                buf.timer_task.cancel()
                buf.timer_task = None
            if buf.gate_timer_task is not None and not buf.gate_timer_task.done():
                buf.gate_timer_task.cancel()
                buf.gate_timer_task = None
            buf.pending_events.clear()
            buf.gated_events.clear()
            buf.private_wait_until_mono = 0.0
            buf.debouncer.consume()
            if buf.group_gate is not None:
                buf.group_gate.wait_state.clear()
                buf.group_gate.idle_backoff.reset()
        self._ready_events = [ev for ev in self._ready_events if ev.session_id != session_id]
        if not self._ready_events:
            self._ready_event.clear()

        stale_bids: List[str] = []
        for bid, batch in list(self._active_batches.items()):
            if session_id not in batch.session_watermarks:
                continue
            if len(batch.session_watermarks) <= 1:
                stale_bids.append(bid)
            else:
                batch.session_watermarks.pop(session_id, None)
                batch.session_names.pop(session_id, None)
                batch.events = [ev for ev in batch.events if ev.session_id != session_id]
        now_clear = time.monotonic()
        for bid in stale_bids:
            self._active_batches.pop(bid, None)
            self._cleared_batch_ids[bid] = now_clear
            while len(self._cleared_batch_ids) > 128:
                self._cleared_batch_ids.popitem(last=False)
            settled_ev = self._batch_settled_events.get(bid)
            if settled_ev is not None:
                settled_ev.set()

        self._session_clear_epoch[session_id] = self._session_clear_epoch.get(session_id, 0) + 1
        self._pending_context_rotations.add(session_id)
        self._wait_wakeup_event.set()
        self._notify_ready_waiters()

    def is_batch_cleared(self, batch_id: str) -> bool:
        """Return True if batch_id was recently invalidated by /clear."""
        bid = batch_id.strip()
        if not bid:
            return False
        ts = self._cleared_batch_ids.get(bid)
        if ts is None:
            return False
        if (time.monotonic() - ts) > 600.0:
            self._cleared_batch_ids.pop(bid, None)
            return False
        return True

    def is_session_busy_direct(self, session_id: str) -> bool:
        """Return True if this runtime holds an unsettled batch, ready event, or buffered event for session_id."""
        if session_id in self.unsettled_batch_session_ids():
            return True
        self._prune_ready_events()
        if any(ev.session_id == session_id for ev in self._ready_events):
            return True
        buf = self._buffers.get(session_id)
        if buf is not None:
            self._prune_gated_buffer(buf)
            if buf.pending_events or buf.gated_events:
                return True
        return False

    def clear_epoch(self, session_id: str) -> int:
        return self._session_clear_epoch.get(session_id, 0)

    def has_pending_context_rotation(self, *, scope_sid: str = "", scope_type: str = "") -> bool:
        if not self._pending_context_rotations:
            return False
        cleaned_sid = scope_sid.strip()
        cleaned_type = scope_type.strip().lower()
        if cleaned_sid:
            return cleaned_sid in self._pending_context_rotations
        return any(
            self._active_sid_waiters.get(sid, 0) == 0
            and (not cleaned_type or f":{cleaned_type}:" in sid)
            for sid in self._pending_context_rotations
        )

    def consume_context_rotation(self, *, scope_sid: str = "", scope_type: str = "") -> bool:
        """Consume pending /clear rotation flag matching the waiter's session/type scope."""
        if not self._pending_context_rotations:
            return False
        cleaned_sid = scope_sid.strip()
        cleaned_type = scope_type.strip().lower()
        if cleaned_sid:
            if cleaned_sid in self._pending_context_rotations:
                self._pending_context_rotations.discard(cleaned_sid)
                return True
            return False
        matched = [
            sid
            for sid in self._pending_context_rotations
            if self._active_sid_waiters.get(sid, 0) == 0
            and (not cleaned_type or f":{cleaned_type}:" in sid)
        ]
        if not matched:
            return False
        for sid in matched:
            self._pending_context_rotations.discard(sid)
        return True

    async def reset_checkpoint(self) -> None:
        """Advance all known sessions to current sequence and clear ready buffers."""
        for sid, seq in self._latest_non_self_seq.items():
            self._considered_seq[sid] = max(self._considered_seq.get(sid, 0), seq)
        for buf in self._buffers.values():
            if buf.timer_task is not None and not buf.timer_task.done():
                buf.timer_task.cancel()
                buf.timer_task = None
            if buf.gate_timer_task is not None and not buf.gate_timer_task.done():
                buf.gate_timer_task.cancel()
                buf.gate_timer_task = None
            buf.pending_events.clear()
            buf.gated_events.clear()
            buf.private_wait_until_mono = 0.0
            if buf.group_gate is not None:
                buf.group_gate.wait_state.clear()
                buf.group_gate.idle_backoff.reset()
            buf.debouncer.consume()
        self._ready_events.clear()
        self._chat_continues.clear()
        self._active_batches.clear()
        for settled_ev in self._batch_settled_events.values():
            settled_ev.set()
        self._batch_settled_events.clear()
        self._wait_until = None
        self._consecutive_silence_count = 0
        self._backoff_pending_counter = 0
        self._wait_wakeup_event.set()
        self._ready_event.clear()
        await self.save_checkpoint()

    async def stop(self) -> None:
        self._chat_continues.clear()
        for buf in self._buffers.values():
            if buf.timer_task is not None and not buf.timer_task.done():
                buf.timer_task.cancel()
                try:
                    await buf.timer_task
                except asyncio.CancelledError:
                    pass
                buf.timer_task = None
            if buf.gate_timer_task is not None and not buf.gate_timer_task.done():
                buf.gate_timer_task.cancel()
                try:
                    await buf.gate_timer_task
                except asyncio.CancelledError:
                    pass
                buf.gate_timer_task = None
        await self.save_checkpoint()

    def snapshot(self) -> Dict[str, Any]:
        self._prune_ready_events()
        now_mono = time.monotonic()
        rt_cfg = self._config_manager.config.reply_timing
        pending_count = sum(len(buf.pending_events) for buf in self._buffers.values())
        gated_count = sum(len(buf.gated_events) for buf in self._buffers.values())
        sessions_out: List[Dict[str, Any]] = []
        for sid in sorted(set(self._session_names.keys()) | set(self._latest_non_self_seq.keys())):
            buf = self._buffers.get(sid)
            debouncing = bool(buf is not None and buf.pending_events and buf.timer_task is not None and not buf.timer_task.done())
            wait_remaining_s = 0.0
            backoff_remaining_s = 0.0
            last_gate_detail = ""
            if buf is not None:
                if buf.group_gate is not None:
                    wait_remaining_s = buf.group_gate.wait_state.remaining_seconds(now_mono)
                    backoff_remaining_s = buf.group_gate.idle_backoff.get_delay_seconds(
                        len(buf.gated_events),
                        rt_cfg,
                        now_mono,
                    )
                    last_gate_detail = buf.group_gate.last_detail
                elif buf.private_wait_until_mono > now_mono:
                    wait_remaining_s = buf.private_wait_until_mono - now_mono
            sessions_out.append(
                {
                    "session_id": sid,
                    "display_name": self._session_names.get(sid, sid),
                    "latest_seq": self._latest_non_self_seq.get(sid, 0),
                    "considered_seq": self._considered_seq.get(sid, 0),
                    "pending_count": len(buf.pending_events) if buf is not None else 0,
                    "gated_count": len(buf.gated_events) if buf is not None else 0,
                    "debouncing": debouncing,
                    "wait_remaining_s": round(wait_remaining_s, 2),
                    "backoff_remaining_s": round(backoff_remaining_s, 2),
                    "last_debounce_reason": buf.last_debounce_reason if buf is not None else "",
                    "last_gate_detail": last_gate_detail,
                }
            )
        return {
            "group_id": self.group_id,
            "name": self.config.name,
            "enabled": self.config.enabled,
            "paused": self._paused,
            "sequence": self._sequence,
            "ready_count": len(self._ready_events),
            "debouncing_count": pending_count,
            "gated_count": gated_count,
            "active_waiters": self._active_waiters,
            "last_agent_poll_at": self._last_agent_poll_at,
            "last_agent_grant_id": self._last_agent_grant_id,
            "sessions": sessions_out,
        }


class FocusManager:
    """Owns all FocusGroupRuntime instances, SharingGroupResolver, and always-on DB event ingestion."""

    def __init__(self, config_manager: ConfigManager, db: DatabaseManager) -> None:
        self._config_manager = config_manager
        self._db = db
        self._runtimes: Dict[str, FocusGroupRuntime] = {}
        self._sharing = SharingGroupResolver(config_manager.config.sharing_groups)
        self._pre_ingest_hooks: List[PreIngestHook] = []
        self._post_ingest_hooks: List[PostIngestHook] = []
        self._session_clear_hooks: List[Callable[[str], None]] = []
        self._command_denied_hook: Optional[CommandDeniedHook] = None
        self._plugin_command_hook: Optional[PluginCommandHook] = None
        self._session_domain_resolver: Optional[Callable[[str], str]] = None
        self._bg_hook_tasks: set[asyncio.Task[None]] = set()
        self._ingest_locks: WeakValueDictionary[tuple[str, str, str, str, float], asyncio.Lock] = WeakValueDictionary()
        self._sync_groups(config_manager.config)
        config_manager.register_reload_callback(self.on_config_reload)

    @property
    def sharing(self) -> SharingGroupResolver:
        return self._sharing

    def set_command_denied_hook(self, hook: Optional[CommandDeniedHook]) -> None:
        self._command_denied_hook = hook

    def set_plugin_command_hook(self, hook: Optional[PluginCommandHook]) -> None:
        self._plugin_command_hook = hook

    def register_pre_ingest_hook(self, hook: PreIngestHook) -> None:
        if hook not in self._pre_ingest_hooks:
            self._pre_ingest_hooks.append(hook)

    def register_post_ingest_hook(self, hook: PostIngestHook) -> None:
        if hook not in self._post_ingest_hooks:
            self._post_ingest_hooks.append(hook)

    def register_session_clear_hook(self, hook: Callable[[str], None]) -> None:
        if hook not in self._session_clear_hooks:
            self._session_clear_hooks.append(hook)

    def register_session_domain_resolver(self, resolver: Optional[Callable[[str], str]]) -> None:
        """Register a fast non-blocking callback returning active domain for a session_id."""
        self._session_domain_resolver = resolver

    @property
    def plugin_usage_permissions(self):
        return self._config_manager.config.modules.usage_permissions

    def resolve_session_domain(self, session_id: str) -> str:
        """Return the active session domain declared by a trusted plugin."""
        sid = session_id.strip()
        if not sid or self._session_domain_resolver is None:
            return "real_chat"
        try:
            resolved = str(self._session_domain_resolver(sid) or "").strip()
        except Exception as exc:
            logger.warning("解析会话域失败 (%s): %s", sid, exc)
            return "real_chat"
        return resolved if resolved and len(resolved) <= 64 and resolved.replace("_", "").isalnum() else "real_chat"

    def _sync_groups(self, cfg: AppConfig) -> None:
        self._sharing.update_groups(cfg.sharing_groups)
        desired_ids = {group.id for group in cfg.focus_groups}
        for group in cfg.focus_groups:
            if group.id in self._runtimes:
                self._runtimes[group.id].update_config(group)
            else:
                self._runtimes[group.id] = FocusGroupRuntime(group, self._config_manager, self._db)
        removed = [gid for gid in self._runtimes if gid not in desired_ids]
        for gid in removed:
            self._runtimes.pop(gid, None)

    async def on_config_reload(self, cfg: AppConfig) -> None:
        self._sync_groups(cfg)

    def get_runtime(self, group_id: str) -> Optional[FocusGroupRuntime]:
        return self._runtimes.get(group_id)

    def list_runtimes(self) -> List[FocusGroupRuntime]:
        return list(self._runtimes.values())

    def _persist_event_sync(self, event: InboundEvent) -> int:
        with self._db.session() as session:
            if event.clear_context_marker:
                for item in session.exec(select(BotInterestRecord).where(BotInterestRecord.session_id == event.session_id)).all():
                    session.delete(item)
            chat_rec = session.get(ChatSessionRecord, event.session_id)
            if chat_rec is None:
                chat_rec = ChatSessionRecord(
                    session_id=event.session_id,
                    platform=event.platform,
                    chat_type=event.chat_type,
                    target_id=event.target_id,
                    display_name=event.display_name or event.session_id,
                    account_id=event.account_id,
                    last_active_at=event.timestamp or time.time(),
                )
                session.add(chat_rec)
            else:
                if (
                    event.display_name
                    and event.display_name != event.session_id
                    and not event.display_name.startswith("群 ")
                ):
                    chat_rec.display_name = event.display_name
                elif not chat_rec.display_name and event.display_name:
                    chat_rec.display_name = event.display_name
                if event.account_id:
                    chat_rec.account_id = event.account_id
                chat_rec.last_active_at = max(chat_rec.last_active_at, event.timestamp or time.time())

            if event.sender_id and not event.is_self:
                person_id = f"{event.platform}:{event.sender_id}"
                raw_nick = event.sender_nickname.strip()
                fallback_nick = event.sender_name.strip()
                raw_card = event.sender_card.strip()
                effective_card = "" if raw_card == event.sender_id else raw_card
                is_group_msg = event.chat_type == "group" and event.event_kind == "message" and not event.is_notify
                person = session.get(PersonRecord, person_id)
                if person is None:
                    init_nick = raw_nick or (fallback_nick if fallback_nick != event.sender_id else "") or event.sender_id
                    person = PersonRecord(
                        person_id=person_id,
                        platform=event.platform,
                        user_id=event.sender_id,
                        nickname=init_nick,
                        cardname=effective_card if is_group_msg else "",
                        updated_at=time.time(),
                    )
                    session.add(person)
                else:
                    if raw_nick and raw_nick != event.sender_id:
                        person.nickname = raw_nick
                    elif (not person.nickname or person.nickname == event.sender_id) and fallback_nick and fallback_nick != event.sender_id:
                        person.nickname = fallback_nick
                    if is_group_msg:
                        person.cardname = effective_card
                    person.updated_at = time.time()

            if event.event_kind == "recall" and event.reply_to_msg_id:
                stmt = select(MessageRecord).where(
                    MessageRecord.session_id == event.session_id,
                    MessageRecord.platform_msg_id == event.reply_to_msg_id,
                )
                recalled_msg = session.exec(stmt).first()
                if recalled_msg is not None:
                    recalled_msg.recalled = True

            media_list = [
                {
                    "index": img.index,
                    "url": img.url,
                    "file_id": img.file_id,
                    "summary": img.summary,
                    "is_emoji": img.is_emoji,
                    "local_path": img.local_path,
                    "sha256": img.sha256,
                    "mime_type": img.mime_type,
                }
                for img in event.images
            ]
            msg_rec = MessageRecord(
                session_id=event.session_id,
                account_id=event.account_id,
                platform_msg_id=event.platform_msg_id,
                sender_id=event.sender_id,
                sender_name=event.sender_name,
                sender_card=event.sender_card,
                is_self=event.is_self,
                is_at_bot=event.is_at_bot,
                reply_to_msg_id=event.reply_to_msg_id,
                event_kind=event.event_kind,
                plain_text=event.plain_text,
                segments_json=json.dumps(sanitize_segments_for_storage(event.segments)[0], ensure_ascii=False),
                media_json=json.dumps(media_list, ensure_ascii=False),
                timestamp=event.timestamp or time.time(),
                received_at=event.received_at or time.time(),
                is_notify=event.is_notify,
                is_command=event.is_command,
                clear_context_marker=event.clear_context_marker,
                domain=event.domain or "real_chat",
            )
            session.add(msg_rec)
            session.flush()
            return int(msg_rec.id or 0)

    def _mark_message_command_sync(self, db_id: int) -> None:
        if db_id <= 0:
            return
        with self._db.session() as session:
            rec = session.get(MessageRecord, db_id)
            if rec is not None and not rec.is_command:
                rec.is_command = True
                session.add(rec)

    @staticmethod
    def _is_command_target_allowed(event: InboundEvent, require_self_mention: bool) -> bool:
        """1:1 port of MaiBot bot.py:is_command_target_allowed."""
        if not require_self_mention:
            return True
        at_targets: List[str] = []
        for seg in event.segments:
            if isinstance(seg, dict) and str(seg.get("type") or "").lower() == "at":
                data = seg.get("data")
                qq = str(data.get("qq") or "").strip() if isinstance(data, dict) else ""
                if qq:
                    at_targets.append(qq)
        if not at_targets:
            return True
        if event.is_at_bot:
            return True
        account = event.account_id.strip()
        return bool(account and account in at_targets)

    @staticmethod
    def _matches_qq_admin_principal(platform: str, user_id: str, principals: List[str]) -> bool:
        """Strictly match QQ admin principals ('qq:12345' or bare QQ '12345' on platform=='qq' only)."""
        uid = user_id.strip()
        if not uid or platform.strip().lower() != "qq":
            return False
        for raw in principals:
            item = str(raw).strip()
            if not item:
                continue
            if ":" in item:
                plat_part, _, id_part = item.partition(":")
                if plat_part.strip().lower() == "qq" and id_part.strip() == uid:
                    return True
            elif item == uid:
                return True
        return False

    @staticmethod
    def matches_user_principal(platform: str, user_id: str, principals: List[str]) -> bool:
        """Match platform-scoped ('qq:12345') or bare ('12345') user IDs strictly fail-closed."""
        uid = user_id.strip()
        if not uid:
            return False
        norm_platform = platform.strip().lower()
        scoped_uid = f"{norm_platform}:{uid}" if norm_platform else ""
        for raw in principals:
            item = str(raw).strip()
            if not item:
                continue
            if ":" in item:
                plat_part, _, id_part = item.partition(":")
                if scoped_uid and f"{plat_part.strip().lower()}:{id_part.strip()}" == scoped_uid:
                    return True
            elif item == uid:
                return True
        return False

    def _evaluate_clear_context_command(self, event: InboundEvent) -> str:
        """Return 'not_command', 'allowed', or 'denied' for built-in /clear command (fail-closed)."""
        cmd_text = (event.pure_text or event.plain_text).strip()
        if cmd_text != CLEAR_CONTEXT_COMMAND:
            return "not_command"
        modules = self._config_manager.config.modules
        disabled = {c.strip() for c in modules.disabled_commands if c.strip()}
        if not modules.clear_context_enabled or "core.clear" in disabled:
            return "not_command"
        if not self._is_command_target_allowed(event, modules.command_require_self_mention):
            return "not_command"
        if self.matches_user_principal(event.platform, event.sender_id, modules.clear_context_admin_users):
            return "allowed"
        rule = modules.command_permissions.get("core.clear")
        if rule is None:
            return "denied"
        if self.matches_user_principal(event.platform, event.sender_id, rule.allow_users):
            return "allowed"
        rule_chats = {c.strip() for c in rule.allow_chats if c.strip()}
        if event.session_id.strip() in rule_chats:
            return "allowed"
        return "denied"

    async def insert_clear_context_marker(self, session_id: str, *, sender_id: str = "system") -> int:
        """Persist a /clear boundary marker and clear active buffers for session_id."""
        platform, chat_type, target_id = parse_session_id(session_id)
        now = time.time()
        marker = InboundEvent(
            event_kind="system",
            session_id=session_id,
            platform=platform,
            chat_type=chat_type,
            target_id=target_id,
            display_name=session_id,
            account_id="",
            platform_msg_id=f"clear:{int(now * 1000)}",
            sender_id=sender_id,
            sender_name=sender_id,
            sender_card="",
            is_self=False,
            is_at_bot=False,
            reply_to_msg_id="",
            plain_text=CLEAR_CONTEXT_COMMAND,
            segments=[{"type": "text", "data": {"text": CLEAR_CONTEXT_COMMAND}}],
            pure_text="",
            timestamp=now,
            received_at=now,
            is_notify=False,
            is_command=True,
            clear_context_marker=True,
        )
        db_id = await asyncio.to_thread(self._persist_event_sync, marker)
        for runtime in self._runtimes.values():
            if runtime.matches(marker):
                runtime.clear_session_buffers(session_id)
                await runtime.save_checkpoint()
        for hook in self._session_clear_hooks:
            try:
                hook(session_id)
            except Exception as exc:
                logger.warning("执行 session_clear_hook 失败 (%s): %s", session_id, exc)
        logger.info("已写入上下文清理边界 (/clear): session=%s db_id=%d", session_id, db_id)
        return db_id

    async def enqueue_schedule_wakeup(
        self,
        *,
        session_id: str,
        session_name: str,
        todo_id: str,
        text: str,
        due_at: float,
        creator_user_id: str = "",
        creator_name: str = "",
    ) -> bool:
        """Deliver a due schedule reminder directly into matching Focus runtimes."""
        platform, chat_type, target_id = parse_session_id(session_id)
        now = time.time()
        clean_uid = str(creator_user_id or "").strip()
        clean_cname = str(creator_name or "").strip()
        creator_label = ""
        if clean_cname and clean_uid:
            creator_label = f"{clean_cname} ({clean_uid})"
        elif clean_cname or clean_uid:
            creator_label = clean_cname or clean_uid
        plain_text = (
            f"[日程到期:{todo_id}] (发起人: {creator_label}) {text}"
            if creator_label
            else f"[日程到期:{todo_id}] {text}"
        )
        event = InboundEvent(
            event_kind="schedule",
            session_id=session_id,
            platform=platform,
            chat_type=chat_type,
            target_id=target_id,
            display_name=session_name or session_id,
            account_id="",
            platform_msg_id=f"schedule:{todo_id}",
            sender_id="schedule",
            sender_name="定时日程",
            sender_card="",
            is_self=False,
            is_at_bot=True,
            reply_to_msg_id="",
            plain_text=plain_text,
            segments=[
                {
                    "type": "schedule_due",
                    "data": {
                        "todo_id": todo_id,
                        "text": text,
                        "due_at": due_at,
                        "creator_user_id": clean_uid,
                        "creator_name": clean_cname,
                    },
                }
            ],
            pure_text=text,
            timestamp=now,
            received_at=now,
            is_notify=False,
            is_command=False,
        )
        matched_any = False
        for runtime in self._runtimes.values():
            if runtime.matches(event):
                runtime.enqueue_event(event)
                matched_any = True
        return matched_any

    async def enqueue_proactive_wakeup(
        self,
        *,
        session_id: str,
        session_name: str,
        trigger_id: str,
        text: str,
        intent: str,
        metadata: Optional[Dict[str, Any]] = None,
        require_active_listener: bool = True,
        listener_grace_seconds: float = 45.0,
        sender_id: str = "proactive",
        sender_name: str = "主动消息",
        images: Optional[List[InboundImage]] = None,
    ) -> Tuple[bool, str]:
        """Deliver an ephemeral proactive-chat wakeup into matching Focus runtimes without polluting SQLite history."""
        platform, chat_type, target_id = parse_session_id(session_id)
        now = time.time()
        event = InboundEvent(
            event_kind="proactive",
            session_id=session_id,
            platform=platform,
            chat_type=chat_type,
            target_id=target_id,
            display_name=session_name or session_id,
            account_id="",
            platform_msg_id=f"proactive:{trigger_id}",
            sender_id=sender_id.strip() or "proactive",
            sender_name=sender_name.strip() or "主动消息",
            sender_card="",
            is_self=False,
            is_at_bot=False,
            reply_to_msg_id="",
            plain_text=text,
            segments=[
                {
                    "type": "proactive_wakeup",
                    "data": {
                        "trigger_id": trigger_id,
                        "intent": intent,
                        **(dict(metadata) if isinstance(metadata, dict) else {}),
                    },
                }
            ],
            pure_text=intent,
            images=list(images) if images else [],
            timestamp=now,
            received_at=now,
            is_notify=False,
            is_command=False,
        )
        matched_runtimes = [rt for rt in self._runtimes.values() if rt.matches(event)]
        if not matched_runtimes:
            return False, "no_focus_group"

        deliverable: List[FocusGroupRuntime] = []
        last_reason = "no_listener"
        for rt in matched_runtimes:
            block_reason = rt.proactive_block_reason(session_id, chat_type)
            if block_reason is not None:
                last_reason = block_reason
                continue
            if require_active_listener and not rt.has_recent_listener(
                session_id,
                grace_seconds=listener_grace_seconds,
            ):
                last_reason = "no_listener"
                continue
            deliverable.append(rt)

        if not deliverable:
            return False, last_reason

        for rt in deliverable:
            rt.enqueue_event(event)
        return True, "delivered"

    def is_session_busy(self, session_id: str) -> bool:
        """Return True if any Focus runtime currently holds an unsettled batch or pending events for session_id."""
        sid = session_id.strip()
        if not sid:
            return False
        for rt in self._runtimes.values():
            if rt.is_session_busy_direct(sid):
                return True
        return False

    @staticmethod
    async def _invoke_hook_safe(hook: PostIngestHook, event: InboundEvent) -> None:
        try:
            await hook(event)
        except Exception as exc:
            logger.exception("后台入库后置钩子异常: %s", exc)

    async def _run_post_ingest_hooks(self, event: InboundEvent) -> None:
        hooks = list(self._post_ingest_hooks)
        if not hooks:
            return
        if len(hooks) == 1:
            await self._invoke_hook_safe(hooks[0], event)
            return
        await asyncio.gather(*(self._invoke_hook_safe(hook, event) for hook in hooks))

    def _already_ingested_sync(self, event: InboundEvent) -> bool:
        # Probe the session/message index without loading any message contents.
        with self._db.session(auto_commit=False) as session:
            return session.exec(select(MessageRecord.id).where(
                MessageRecord.session_id == event.session_id,
                MessageRecord.platform_msg_id == event.platform_msg_id,
                MessageRecord.account_id == event.account_id,
                MessageRecord.sender_id == event.sender_id,
                MessageRecord.timestamp == event.timestamp,
                MessageRecord.event_kind == "message",
                col(MessageRecord.is_self).is_(False),
            ).limit(1)).first() is not None

    async def ingest_event(self, event: InboundEvent, *, background_hooks: bool = False) -> None:
        """Suppress replay before command callbacks, media work and scheduling."""
        if (
            event.platform == "qq" and event.event_kind == "message" and not event.is_self
            and event.account_id and event.platform_msg_id and event.sender_id and event.timestamp > 0
        ):
            key = (event.account_id, event.session_id, event.sender_id, event.platform_msg_id, event.timestamp)
            lock = self._ingest_locks.setdefault(key, asyncio.Lock())
            async with lock:
                if await asyncio.to_thread(self._already_ingested_sync, event):
                    return
                await self._ingest_new_event(event, background_hooks=background_hooks)
            return
        await self._ingest_new_event(event, background_hooks=background_hooks)

    async def _ingest_new_event(self, event: InboundEvent, *, background_hooks: bool) -> None:
        """Persist every inbound event regardless of Agent online state, then route to Focus runtimes."""
        if not event.domain or event.domain == "real_chat":
            event.domain = self.resolve_session_domain(event.session_id)
        if not event.is_self and event.event_kind == "message":
            clear_status = self._evaluate_clear_context_command(event)
            if clear_status == "allowed":
                event.is_command = True
                event.clear_context_marker = True
                event.db_id = await asyncio.to_thread(self._persist_event_sync, event)
                for runtime in self._runtimes.values():
                    if runtime.matches(event):
                        runtime.clear_session_buffers(event.session_id)
                        await runtime.save_checkpoint()
                for hook in self._session_clear_hooks:
                    try:
                        hook(event.session_id)
                    except Exception as exc:
                        logger.warning("执行 session_clear_hook 失败 (%s): %s", event.session_id, exc)
                logger.info("收到 /clear 上下文清理指令，已截断会话短期历史: session=%s sender=%s", event.session_id, event.sender_id)
                return
            if clear_status == "denied":
                event.is_command = True
                event.db_id = await asyncio.to_thread(self._persist_event_sync, event)
                logger.info("拒绝无权限的 /clear 指令: session=%s sender=%s", event.session_id, event.sender_id)
                if not self._config_manager.config.modules.silent_permission_denied and self._command_denied_hook is not None:
                    try:
                        await self._command_denied_hook(event, "你没有权限使用此命令。")
                    except Exception as exc:
                        logger.warning("发送无权限提示失败: %s", exc)
                return
            if event.chat_type == "private" or self._config_manager.config.reply_timing.group_continue_chat:
                for runtime in self._runtimes.values():
                    runtime.interrupt_chat_continue(event.session_id)
            for pre_hook in list(self._pre_ingest_hooks):
                try:
                    await pre_hook(event)
                except Exception as exc:
                    logger.warning("入站前置钩子异常: %s", exc)
            reason = matches_message_filter(event.plain_text, self._config_manager.config.message_filter)
            if reason is not None:
                logger.info("消息已被屏蔽规则拦截 (%s): session=%s", reason, event.session_id)
                return
        event.db_id = await asyncio.to_thread(self._persist_event_sync, event)
        if not event.is_self and event.event_kind == "message" and self._plugin_command_hook is not None:
            try:
                blocked = await self._plugin_command_hook(event)
                if event.is_command and event.db_id:
                    await asyncio.to_thread(self._mark_message_command_sync, event.db_id)
                if blocked:
                    return
            except Exception as exc:
                logger.warning("插件命令调度异常: %s", exc)
        for runtime in self._runtimes.values():
            if runtime.matches(event):
                runtime.enqueue_event(event)
        if not self._post_ingest_hooks:
            return
        if background_hooks:
            task = asyncio.create_task(
                self._run_post_ingest_hooks(event),
                name=f"focus.post_ingest.{event.session_id}",
            )
            self._bg_hook_tasks.add(task)
            task.add_done_callback(self._bg_hook_tasks.discard)
        else:
            await self._run_post_ingest_hooks(event)

    async def record_self_message(
        self,
        *,
        session_id: str,
        platform: str,
        chat_type: str,
        target_id: str,
        display_name: str,
        account_id: str,
        platform_msg_id: str,
        text: str,
        segments: List[Dict[str, Any]],
        reply_to_msg_id: str = "",
        is_command: bool = False,
    ) -> InboundEvent:
        """Persist a bot-sent message to SQLite without re-triggering foreground debounce."""
        now = time.time()
        event = InboundEvent(
            event_kind="message",
            session_id=session_id,
            platform=platform,
            chat_type=chat_type,
            target_id=target_id,
            display_name=display_name,
            account_id=account_id,
            platform_msg_id=platform_msg_id,
            sender_id=account_id,
            sender_name=self._config_manager.config.personality.nickname,
            sender_card="",
            is_self=True,
            is_at_bot=False,
            reply_to_msg_id=reply_to_msg_id,
            plain_text=text,
            segments=segments,
            timestamp=now,
            received_at=now,
            is_command=bool(is_command),
        )
        await self.ingest_event(event)
        return event

    def list_sessions_for_group_sync(self, group_id: str) -> List[Dict[str, Any]]:
        runtime = self._runtimes.get(group_id)
        if runtime is None:
            return []
        with self._db.session(auto_commit=False) as session:
            stmt = select(ChatSessionRecord).order_by(ChatSessionRecord.last_active_at.desc())  # type: ignore[union-attr]
            records = list(session.exec(stmt).all())
        matched: List[Dict[str, Any]] = []
        for rec in records:
            if any(rule_matches(rule, rec.platform, rec.chat_type, rec.target_id) for rule in runtime.config.targets):
                matched.append(
                    {
                        "session_id": rec.session_id,
                        "platform": rec.platform,
                        "chat_type": rec.chat_type,
                        "target_id": rec.target_id,
                        "display_name": rec.display_name or rec.session_id,
                        "last_active_at": rec.last_active_at,
                    }
                )
        return matched

    async def stop_all(self) -> None:
        if self._bg_hook_tasks:
            pending = list(self._bg_hook_tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._bg_hook_tasks.clear()
        for runtime in self._runtimes.values():
            await runtime.stop()
