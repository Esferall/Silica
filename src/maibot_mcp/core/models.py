"""SQLModel schema for Silica independent SQLite storage."""

from __future__ import annotations

from typing import Optional

from sqlmodel import Field, Index, SQLModel

import time


def _now() -> float:
    return time.time()


class BotInterestRecord(SQLModel, table=True):
    """A bot's private curiosity, never a fact about the other participant."""

    id: str = Field(primary_key=True)
    session_id: str = Field(index=True)
    grant_id: str
    text: str
    updated_at: float
    last_offered: float = 0.0


class ChatSessionRecord(SQLModel, table=True):
    __tablename__ = "chat_sessions"

    session_id: str = Field(primary_key=True)
    platform: str = Field(default="qq", index=True)
    chat_type: str = Field(default="group", index=True)  # "group" | "private"
    target_id: str = Field(index=True)
    display_name: str = Field(default="")
    account_id: str = Field(default="")
    last_active_at: float = Field(default_factory=_now, index=True)
    created_at: float = Field(default_factory=_now)


class MessageRecord(SQLModel, table=True):
    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_session_seq", "session_id", "id"),
        Index("ix_messages_session_ts", "session_id", "timestamp"),
        Index("ix_messages_session_platform_id", "session_id", "platform_msg_id"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(index=True)
    account_id: str = Field(default="")
    platform_msg_id: str = Field(default="", index=True)
    sender_id: str = Field(default="", index=True)
    sender_name: str = Field(default="")
    sender_card: str = Field(default="")
    is_self: bool = Field(default=False)
    is_at_bot: bool = Field(default=False)
    reply_to_msg_id: str = Field(default="")
    event_kind: str = Field(default="message")  # message | reaction | poke | recall | system
    plain_text: str = Field(default="")
    segments_json: str = Field(default="[]")
    media_json: str = Field(default="[]")
    timestamp: float = Field(default_factory=_now)
    received_at: float = Field(default_factory=_now)
    recalled: bool = Field(default=False)
    is_notify: bool = Field(default=False)
    is_command: bool = Field(default=False)
    clear_context_marker: bool = Field(default=False)
    domain: str = Field(default="real_chat")


class PersonRecord(SQLModel, table=True):
    __tablename__ = "persons"

    person_id: str = Field(primary_key=True)
    platform: str = Field(default="qq", index=True)
    user_id: str = Field(index=True)
    nickname: str = Field(default="")
    cardname: str = Field(default="")
    aliases_json: str = Field(default="[]")
    profile_summary: str = Field(default="")
    updated_at: float = Field(default_factory=_now)


class FocusCheckpointRecord(SQLModel, table=True):
    __tablename__ = "focus_checkpoints"

    group_id: str = Field(primary_key=True)
    sequence: int = Field(default=0)
    considered_json: str = Field(default="{}")
    wait_until: Optional[float] = Field(default=None)
    updated_at: float = Field(default_factory=_now)


class McpGrantRecord(SQLModel, table=True):
    __tablename__ = "mcp_grants"

    grant_id: str = Field(primary_key=True)
    name: str = Field(default="default")
    token_hash: str = Field(unique=True, index=True)
    token_prefix: str = Field(default="")
    focus_group_id: str = Field(default="default", index=True)
    allowed_chat_type: str = Field(default="")  # "" | "group" | "private"
    allowed_session_ids: str = Field(default="")  # JSON array or comma-separated session_ids
    enabled: bool = Field(default=True)
    allow_send: bool = Field(default=True)
    allow_images: bool = Field(default=True)
    allow_reactions: bool = Field(default=True)
    allow_poke: bool = Field(default=True)
    allow_files: bool = Field(default=True)
    allow_background_tasks: bool = Field(default=False)
    created_at: float = Field(default_factory=_now)
    last_used_at: Optional[float] = Field(default=None)


class McpPlanRecord(SQLModel, table=True):
    __tablename__ = "mcp_plans"
    __table_args__ = (Index("ix_mcp_plans_group_created", "focus_group_id", "created_at"),)

    plan_id: str = Field(primary_key=True)
    grant_id: str = Field(index=True)
    focus_group_id: str = Field(index=True)
    batch_id: str = Field(index=True)
    action: str = Field(default="reply")  # reply | silence | wait
    target_session_id: str = Field(default="")
    target_msg_id: str = Field(default="")
    target_watermark: int = Field(default=0)
    intent: str = Field(default="")
    reply_style: str = Field(default="正常回复")
    status: str = Field(default="READY", index=True)  # READY | EXECUTING | COMPLETED | EXPIRED | CANCELLED
    payload_json: str = Field(default="{}")
    created_at: float = Field(default_factory=_now)
    expires_at: float = Field(default_factory=_now)


class McpOperationRecord(SQLModel, table=True):
    __tablename__ = "mcp_operations"
    __table_args__ = (Index("ix_mcp_ops_grant_idem", "grant_id", "idempotency_key", unique=True),)

    id: Optional[int] = Field(default=None, primary_key=True)
    grant_id: str = Field(index=True)
    idempotency_key: str = Field(index=True)
    plan_id: str = Field(default="", index=True)
    operation_type: str = Field(default="send_reply")
    target_session_id: str = Field(default="")
    request_hash: str = Field(default="")
    status: str = Field(default="EXECUTING")  # EXECUTING | SUCCEEDED | FAILED | UNKNOWN | CANCELLED
    receipt_json: str = Field(default="{}")
    error_message: str = Field(default="")
    created_at: float = Field(default_factory=_now)
    updated_at: float = Field(default_factory=_now)


class ExpressionRecord(SQLModel, table=True):
    __tablename__ = "expressions"
    __table_args__ = (Index("ix_expressions_session_count", "session_id", "count"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(default="", index=True)
    situation: str = Field(default="")
    style: str = Field(default="")
    count: float = Field(default=1.0)
    checked: bool = Field(default=False)
    rejected: bool = Field(default=False)
    modified_by: str = Field(default="")  # "" | "user"
    is_global: bool = Field(default=False, index=True)
    embedding_json: str = Field(default="")
    embedding_model: str = Field(default="")
    domain: str = Field(default="real_chat")
    created_at: float = Field(default_factory=_now)
    last_active_time: float = Field(default_factory=_now)


class JargonRecord(SQLModel, table=True):
    __tablename__ = "jargons"
    __table_args__ = (Index("ix_jargons_session_count", "session_id", "count"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(default="", index=True)
    content: str = Field(index=True)
    meaning: str = Field(default="")
    is_jargon: bool = Field(default=False)
    is_complete: bool = Field(default=False)
    is_global: bool = Field(default=False)
    auto_update_paused: bool = Field(default=False)
    created_by: str = Field(default="AI")  # "AI" | "MANUAL"
    count: int = Field(default=1)
    raw_content_json: str = Field(default="[]")
    domain: str = Field(default="real_chat")
    created_at: float = Field(default_factory=_now)
    updated_at: float = Field(default_factory=_now)


class EmojiRecord(SQLModel, table=True):
    __tablename__ = "emojis"

    emoji_hash: str = Field(primary_key=True)
    file_path: str = Field(default="")
    description: str = Field(default="")
    emotion_tags_json: str = Field(default="[]")
    content_tags_json: str = Field(default="[]")
    is_registered: bool = Field(default=False, index=True)
    is_banned: bool = Field(default=False, index=True)
    is_locked: bool = Field(default=False, index=True)
    usage_count: int = Field(default=0)
    last_used_at: Optional[float] = Field(default=None)
    registered_at: Optional[float] = Field(default=None)
    created_at: float = Field(default_factory=_now)


class TextLearningJobRecord(SQLModel, table=True):
    __tablename__ = "text_learning_jobs"

    job_id: str = Field(primary_key=True)
    kind: str = Field(index=True)  # "expression" | "jargon"
    mode: str = Field(default="queue")  # "queue" | "api"
    status: str = Field(default="PENDING", index=True)  # PENDING | PROCESSING | READY | IMPORTED | FAILED
    chunks_total: int = Field(default=0)
    chunks_done: int = Field(default=0)
    candidates_json: str = Field(default="[]")
    error_message: str = Field(default="")
    created_at: float = Field(default_factory=_now)
    updated_at: float = Field(default_factory=_now)


class BackgroundTaskRecord(SQLModel, table=True):
    __tablename__ = "background_tasks"
    __table_args__ = (
        Index("ix_bg_tasks_status_created", "status", "created_at"),
        Index("ix_bg_tasks_type_status", "task_type", "status"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: str = Field(unique=True, index=True)
    task_type: str = Field(index=True)  # chat_learn | image_caption | emoji_tag
    session_id: str = Field(default="", index=True)
    dedup_key: str = Field(unique=True, index=True)
    status: str = Field(default="PENDING", index=True)  # PENDING | CLAIMED | COMPLETED | FAILED
    claimed_by: str = Field(default="")
    claimed_at: Optional[float] = Field(default=None)
    payload_json: str = Field(default="{}")
    result_json: str = Field(default="{}")
    error_message: str = Field(default="")
    created_at: float = Field(default_factory=_now)
    updated_at: float = Field(default_factory=_now)


class PersonWritebackCandidate(SQLModel, table=True):
    """指向本地任务复核项，原话和候选正文不另存副本。"""

    __table_args__ = (Index("ix_person_retry_due", "attempts", "retry_at"),)

    candidate_id: str = Field(primary_key=True)
    task_id: str = Field(foreign_key="background_tasks.task_id", ondelete="CASCADE", index=True)
    review_index: int
    attempts: int = Field(default=0)
    retry_at: float


class ChatFileRecord(SQLModel, table=True):
    __tablename__ = "chat_files"
    __table_args__ = (Index("ix_chat_files_session_created", "session_id", "created_at"),)

    file_id: str = Field(primary_key=True)
    session_id: str = Field(default="", index=True)
    platform_file_id: str = Field(default="", index=True)
    busid: int = Field(default=0)
    file_name: str = Field(default="")
    mime_type: str = Field(default="application/octet-stream")
    byte_size: int = Field(default=0)
    sha256: str = Field(default="", index=True)
    local_path: str = Field(default="")
    source_url: str = Field(default="")
    sender_id: str = Field(default="")
    sender_name: str = Field(default="")
    direction: str = Field(default="inbound")  # inbound | outbound
    created_at: float = Field(default_factory=_now)


class ScheduleRecord(SQLModel, table=True):
    __tablename__ = "schedules"
    __table_args__ = (Index("ix_schedules_status_due", "status", "due_at"),)

    todo_id: str = Field(primary_key=True)
    session_id: str = Field(index=True)
    session_name: str = Field(default="")
    creator_user_id: str = Field(default="")
    creator_name: str = Field(default="")
    text: str = Field(default="")
    due_at: float = Field(default=0.0, index=True)
    status: str = Field(default="pending", index=True)  # pending | dispatching | done | cancelled | failed
    revision: int = Field(default=1)
    error_message: str = Field(default="")
    created_at: float = Field(default_factory=_now)
    updated_at: float = Field(default_factory=_now)


class ReasoningTraceRecord(SQLModel, table=True):
    __tablename__ = "reasoning_traces"
    __table_args__ = (Index("ix_reasoning_traces_session_created", "session_id", "created_at"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    batch_id: str = Field(default="", index=True)
    plan_id: str = Field(default="")
    grant_id: str = Field(default="")
    session_id: str = Field(default="", index=True)
    display_name: str = Field(default="")
    stage: str = Field(default="", index=True)  # wait_events | plan_reply | stage_batch_notes | execute_reply | send_and_wait | schedule | clear_context
    action: str = Field(default="")
    summary: str = Field(default="")
    detail_json: str = Field(default="{}")
    latency_ms: Optional[float] = Field(default=None)
    status: str = Field(default="ok")  # ok | stale | error | blocked
    created_at: float = Field(default_factory=_now, index=True)
