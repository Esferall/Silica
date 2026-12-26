"""Ephemeral, batch-scoped dispatch state. Never retain tool payloads or replies."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Any

# Requests, asynchronous tails and native plugins retain the originating batch's
# stop signal. An ordinary connection closing is not a reason to stop a paced tail.
delivery_stop: ContextVar[asyncio.Event | None] = ContextVar("silica_delivery_stop", default=None)

# Wait/poll, recent messages and every tool that may write or send stay outside this list.
_COUNTED_READS = frozenset({
    "read_forward", "search_memory", "search_person_profile", "search_image_memory",
    "search_emoji", "list_chat_files", "read_chat_file", "list_local_files",
    "search_local_files", "read_local_file", "describe_plugin_tool",
})


@dataclass(slots=True)
class QueryCount:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    successes: int = 0


@dataclass(slots=True)
class TurnControl:
    owner: str = ""
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    requests: set[asyncio.Event] = field(default_factory=set)
    reads: dict[bytes, QueryCount] = field(default_factory=dict)

    def cancel(self) -> None:
        self.stop.set()
        for event in self.requests:
            event.set()

    def read_counter(self, grant_id: str, session_id: str, name: str, args: dict[str, Any]) -> QueryCount | None:
        if not session_id or name not in _COUNTED_READS:
            return None
        params = {k: v for k, v in args.items() if k not in ("batch_id", "session_id") and v is not None}
        for key in ("query", "person_query", "person_id", "mode", "file_id", "forward_id"):
            if isinstance(params.get(key), str):
                params[key] = params[key].strip()
        for key in ("limit", "offset", "page", "page_size"):
            if isinstance(params.get(key), str) and params[key].strip().isascii() and params[key].strip().isdigit():
                params[key] = int(params[key])
        canonical = json.dumps([grant_id, session_id, name, params], sort_keys=True, ensure_ascii=False)
        digest = sha256(canonical.encode()).digest()
        if digest not in self.reads:
            if len(self.reads) >= 256:
                # Bounded per turn. Never evict a running counter.
                evict = next((k for k, value in self.reads.items() if not value.lock.locked()), None)
                if evict is None:
                    return None
                del self.reads[evict]
            self.reads[digest] = QueryCount()
        return self.reads[digest]


def read_succeeded(first_content: Any) -> bool:
    text = getattr(first_content, "text", None)
    if not isinstance(text, str):
        return False
    try:
        data = json.loads(text)
    except ValueError:
        return False
    return (
        isinstance(data, dict)
        and data.get("ok") is not False
        and data.get("success") is not False
        and not any(data.get(k) for k in ("error", "error_type", "cancelled", "retryable"))
        and data.get("status") not in ("error", "failed", "pending", "timeout", "running")
    )
