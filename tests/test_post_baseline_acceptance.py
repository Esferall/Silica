"""Focused acceptance regression tests covering P1-1..P1-8 and post-baseline sign-off gates."""

from __future__ import annotations

import sys

from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from PIL import Image
from sqlmodel import select

import asyncio
import io
import json
import pytest
import shutil
import socket
import tarfile
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import BackgroundTaskRecord, ExpressionRecord, JargonRecord
from maibot_mcp.core.net_guard import fetch_bounded_bytes
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.plugin_runtime.contracts import NativePlugin, NativePluginMeta, PluginToolContext, PluginToolResult, PluginToolSpec
from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager
from maibot_mcp.onebot.models import InboundEvent, make_session_id


class _StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"
        self.sent: List[Dict[str, Any]] = []
        self._seq = 0
        self.fail_on_call: Optional[int] = None
        self.fail_text_only: bool = False

    async def send_message(
        self,
        *,
        chat_type: str,
        target_id: str,
        text: str = "",
        quote_msg_id: str = "",
        mention_user_ids: Optional[List[str]] = None,
        image_bytes: Optional[bytes] = None,
        image_url: str = "",
        is_emoji: bool = False,
    ) -> Dict[str, Any]:
        self._seq += 1
        if self.fail_text_only and text and image_bytes is None:
            raise RuntimeError("simulated caption send failure")
        if self.fail_on_call is not None and self._seq == self.fail_on_call:
            raise RuntimeError(f"simulated adapter failure on call #{self._seq}")
        self.sent.append(
            {
                "chat_type": chat_type,
                "target_id": target_id,
                "text": text,
                "image_bytes": image_bytes,
                "is_emoji": is_emoji,
            }
        )
        return {"message_id": f"m_bot_{self._seq}"}


def _make_ev(
    *,
    session_id: str,
    target_id: str,
    msg_id: str,
    text: str,
    chat_type: str = "group",
    sender_id: str = "10001",
    sender_name: str = "群友甲",
    is_at_bot: bool = False,
) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name="测试群" if chat_type == "group" else "测试私聊",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card=sender_name,
        is_self=False,
        is_at_bot=is_at_bot,
        reply_to_msg_id="",
        plain_text=text,
        pure_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        timestamp=now,
        received_at=now,
    )


def _make_color_png(seed: int = 1, size: tuple[int, int] = (240, 240)) -> bytes:
    img = Image.new("RGB", size)
    px = img.load()
    assert px is not None
    for y in range(size[1]):
        for x in range(size[0]):
            r = (x * 3 + seed * 37) % 256
            g = (y * 5 + seed * 73) % 256
            b = ((x ^ y) * 2 + seed * 19 + 80) % 256
            px[x, y] = (r, g, b)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_mono_png(size: tuple[int, int] = (240, 240)) -> bytes:
    img = Image.new("RGB", size)
    px = img.load()
    assert px is not None
    for y in range(size[1]):
        for x in range(size[0]):
            v = ((x + y) * 7) % 256
            px[x, y] = (v, v, v)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Gate 1: P1-1 Prompt Isolation + P1-2 Learning Threshold / 10 KB Pagination + Rotation / Jargon / Anti-Slop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_chat_prompt_isolation_full_compact_idle_events_and_diff(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    grp_a = make_session_id("group", "1001")
    grp_b = make_session_id("group", "1002")
    priv_u = make_session_id("private", "9001")
    await cm.update(
        {
            "reply_timing": {"group_debounce_mode": "off"},
            "personality": {
                "group_chat_prompt": "GROUP_PUBLIC_PROMPT",
                "private_chat_prompt": "PRIVATE_SECRET_PROMPT",
                "chat_prompts": {
                    grp_a: "GROUP_A_ONLY_SECRET",
                    grp_b: "GROUP_B_ONLY_SECRET",
                    priv_u: "PRIVATE_USER_ONLY_SECRET",
                },
            },
        }
    )

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    grants = GrantManager(db)
    grp_grant, _ = grants.create_grant_sync(name="grp-only", focus_group_id="default", allowed_chat_type="group")
    priv_grant, _ = grants.create_grant_sync(
        name="priv-only",
        focus_group_id="default",
        allowed_chat_type="private",
        allowed_session_ids=[priv_u],
    )
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    try:
        # 1) Group grant idle poll with chat_type="group" and NO session_id (compact & full):
        #    MUST NOT leak private_chat_prompt OR any per-session chat_prompts!
        for compact_flag in (True, False):
            raw = await proto.call_tool(
                grant=grp_grant,
                name="wait_events",
                arguments={"chat_type": "group", "timeout_seconds": 0.05, "compact_wait_result": compact_flag},
                cancel_event=asyncio.Event(),
            )
            data = json.loads(raw[0].text)  # type: ignore[union-attr]
            cp = data["chat_prompt"]
            blob = json.dumps(cp, ensure_ascii=False)
            assert "GROUP_PUBLIC_PROMPT" in blob
            assert "PRIVATE_SECRET_PROMPT" not in blob
            assert "PRIVATE_USER_ONLY_SECRET" not in blob
            assert "GROUP_A_ONLY_SECRET" not in blob
            assert "GROUP_B_ONLY_SECRET" not in blob

        # 2) Group grant events for grp_a: receives ONLY grp_a's chat_prompt (never grp_b or priv_u) in BOTH full & compact!
        await fm.ingest_event(_make_ev(session_id=grp_a, target_id="1001", msg_id="p1_m1", text="你好"))
        ev_compact = json.loads(
            (
                await proto.call_tool(
                    grant=grp_grant,
                    name="wait_events",
                    arguments={"session_id": grp_a, "timeout_seconds": 1.0, "compact_wait_result": True},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        cp_c = ev_compact["chat_prompt"]
        assert cp_c.get("chat_prompts") == {grp_a: "GROUP_A_ONLY_SECRET"}
        assert "private_chat_prompt" not in cp_c
        v1 = ev_compact["prompt_version"]

        # Mutate personality -> compact version diff on grp_a must NOT leak grp_b or priv_u!
        await cm.update({"personality": {"reply_style": "更新后的口语风格"}})
        diff_idle = json.loads(
            (
                await proto.call_tool(
                    grant=grp_grant,
                    name="wait_events",
                    arguments={
                        "session_id": grp_a,
                        "timeout_seconds": 0.05,
                        "known_prompt_version": v1,
                        "compact_wait_result": True,
                    },
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        diff_blob = json.dumps(diff_idle["chat_prompt"], ensure_ascii=False)
        assert "更新后的口语风格" in diff_blob
        assert "PRIVATE_USER_ONLY_SECRET" not in diff_blob
        assert "GROUP_B_ONLY_SECRET" not in diff_blob

        # 3) Private grant full idle with session_id=priv_u: receives ONLY priv_u and private_chat_prompt!
        priv_full = json.loads(
            (
                await proto.call_tool(
                    grant=priv_grant,
                    name="wait_events",
                    arguments={"session_id": priv_u, "timeout_seconds": 0.05, "compact_wait_result": False},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        cp_p = priv_full["chat_prompt"]
        assert cp_p.get("chat_prompts") == {priv_u: "PRIVATE_USER_ONLY_SECRET"}
        assert "group_chat_prompt" not in cp_p
        assert "GROUP_A_ONLY_SECRET" not in json.dumps(cp_p, ensure_ascii=False)
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


@pytest.mark.asyncio
async def test_p1_2_learning_thresholds_60_200_oversized_task_10kb_pagination_and_jargon_expr(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "reply_timing": {"group_debounce_mode": "off"},
            "learning": {
                "enabled": True,
                "chat_learn_message_threshold": 60,
            },
        }
    )
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    mem = MemoryService(config_manager=cm, db=db, llm_client=None, focus_manager=fm, image_pipeline=img_pipe)
    emo = EmojiManager(config_manager=cm, db=db, llm_client=None)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=None,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=emo,
        image_pipeline=img_pipe,
    )
    grants = GrantManager(db)
    worker_grant, _ = grants.create_grant_sync(name="worker-1", focus_group_id="default", allow_background_tasks=True)
    other_grant, _ = grants.create_grant_sync(name="worker-2", focus_group_id="default", allow_background_tasks=True)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=emo,
        learning_service=learning,
    )

    try:
        sid60 = make_session_id("group", "60060")
        long_zh = "这是一段用于测试十千字节实际序列化上限与无损分段续读的长中文群聊消息内容" * 2  # ~74 Chinese chars (~222 UTF-8 bytes)
        for i in range(1, 61):
            await fm.ingest_event(
                _make_ev(session_id=sid60, target_id="60060", msg_id=f"m60_{i}", text=f"第{i:02d}条:{long_zh}")
            )

        # Threshold 60 MUST enqueue a task (previously stalled forever due to .limit(50)!)
        assert await learning.scan_and_enqueue_chat_windows() == 1

        # Threshold 200 MUST also enqueue a task
        await cm.update({"learning": {"chat_learn_message_threshold": 200}})
        sid200 = make_session_id("group", "200200")
        for i in range(1, 201):
            await fm.ingest_event(
                _make_ev(session_id=sid200, target_id="200200", msg_id=f"m200_{i}", text=f"消息{i}")
            )
        assert await learning.scan_and_enqueue_chat_windows() == 1

        # Claim the oversized 60-line Chinese task -> actual final MCP TextContent UTF-8 bytes MUST be <= 10,000!
        first_res = await proto.call_tool(
            grant=worker_grant,
            name="claim_background_tasks",
            arguments={"limit": 5, "task_types": ["chat_learn"]},
            cancel_event=asyncio.Event(),
        )
        first_raw_text = first_res[0].text  # type: ignore[union-attr]
        assert len(first_raw_text.encode("utf-8")) <= 10_000, len(first_raw_text.encode("utf-8"))
        first_data = json.loads(first_raw_text)
        assert first_data["ok"] is True and first_data["claimed_count"] == 1
        t0 = first_data["tasks"][0]
        tid = t0["task_id"]
        lease_tok = t0["lease_token"]
        cont = t0["continuation"]
        assert cont["has_more"] is True and cont["total_lines"] == 60
        assert "line_meta" not in t0["payload"]

        # Cross-lease / wrong-grant continuation MUST be rejected!
        bad_tok_res = json.loads(
            (
                await proto.call_tool(
                    grant=worker_grant,
                    name="claim_background_tasks",
                    arguments={"continue_task_id": tid, "continue_lease_token": "clm_wrong", "continue_offset": cont["next_offset"]},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert bad_tok_res["ok"] is False and bad_tok_res["error_type"] == "lease_invalid"
        bad_grant_res = json.loads(
            (
                await proto.call_tool(
                    grant=other_grant,
                    name="claim_background_tasks",
                    arguments={"continue_task_id": tid, "continue_lease_token": lease_tok, "continue_offset": cont["next_offset"]},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert bad_grant_res["ok"] is False and bad_grant_res["error_type"] == "lease_invalid"

        # Walk all continuation chunks: every single page <= 10,000 UTF-8 bytes, exact 60 lines [#1]..[#60] with zero gaps/dups!
        collected_lines: List[str] = list(t0["payload"]["transcript"].splitlines())
        next_off = cont["next_offset"]
        has_more = cont["has_more"]
        hops = 0
        while has_more:
            hops += 1
            assert hops < 20
            nxt_res = await proto.call_tool(
                grant=worker_grant,
                name="claim_background_tasks",
                arguments={
                    "continue_task_id": tid,
                    "continue_lease_token": lease_tok,
                    "continue_offset": next_off,
                },
                cancel_event=asyncio.Event(),
            )
            nxt_text = nxt_res[0].text  # type: ignore[union-attr]
            assert len(nxt_text.encode("utf-8")) <= 10_000, len(nxt_text.encode("utf-8"))
            nxt_data = json.loads(nxt_text)
            assert nxt_data["ok"] is True
            t_part = nxt_data["tasks"][0]
            assert t_part["task_id"] == tid and t_part["lease_token"] == lease_tok
            part_lines = t_part["payload"]["transcript"].splitlines()
            collected_lines.extend(part_lines)
            has_more = t_part["continuation"]["has_more"]
            next_off = t_part["continuation"]["next_offset"]

        assert len(collected_lines) == 60
        for idx, ln in enumerate(collected_lines, start=1):
            assert ln.startswith(f"[#{idx}] "), ln
            assert f"第{idx:02d}条:" in ln

        # Submit results with original line numbers + verify jargon 3/4 threshold & core-phrase dedup!
        sub_res = await learning.submit_results(
            grant_id=worker_grant.grant_id,
            results=[
                {
                    "task_id": tid,
                    "lease_token": lease_tok,
                    "summary": "测试总结",
                    "expressions": [
                        {"situation": "觉得很离谱", "style": "纯属抽象操作", "source_line": 1},
                        {"situation": "吐槽太离谱", "style": '直接说“纯属抽象操作”！', "source_line": 55},
                    ],
                    "jargons": [
                        {"content": "草生词", "meaning": "特别好笑", "is_jargon": True, "is_global": False, "source_line": 2},
                    ],
                }
            ],
        )
        assert sub_res["receipts"][0]["ok"] is True

        # Trigger jargon count=2, 3 (still incomplete) and 4 (complete!)
        for repeat_n in range(2, 5):
            task_id_j = f"tsk_jargon_{repeat_n}"
            lease_j = f"clm_j_{repeat_n}"
            with db.session() as s:
                s.add(
                    BackgroundTaskRecord(
                        task_id=task_id_j,
                        task_type="chat_learn",
                        session_id=sid60,
                        dedup_key=f"jargon_test_{repeat_n}",
                        status="CLAIMED",
                        claimed_by=f"{worker_grant.grant_id}|{lease_j}",
                        claimed_at=time.time(),
                        payload_json=json.dumps(
                            {
                                "session_id": sid60,
                                "line_meta": [{"line_id": 1, "sender_id": "10001", "is_self": False}],
                                "allow_expressions": True,
                                "allow_jargons": True,
                                "transcript": "[#1] [甲(qq:10001)]: 草生词",
                            },
                            ensure_ascii=False,
                        ),
                    )
                )
            await learning.submit_results(
                grant_id=worker_grant.grant_id,
                results=[
                    {
                        "task_id": task_id_j,
                        "lease_token": lease_j,
                        "jargons": [
                            {"content": "草生词", "meaning": "特别好笑", "is_jargon": True, "is_global": False, "source_line": 1}
                        ],
                    }
                ],
            )
            with db.session(auto_commit=False) as s:
                jrec = s.exec(select(JargonRecord).where(JargonRecord.content == "草生词")).first()
                assert jrec is not None
                if repeat_n == 3:
                    assert jrec.count == 3 and jrec.is_jargon is False
                elif repeat_n == 4:
                    assert jrec.count == 4 and jrec.is_jargon is True

        # Core-phrase dedup merged the two near-duplicate expressions into a single record!
        with db.session(auto_commit=False) as s:
            exprs = list(s.exec(select(ExpressionRecord).where(ExpressionRecord.session_id == sid60)).all())
            assert len(exprs) == 1
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


@pytest.mark.asyncio
async def test_p1_2_compact_wait_cold_start_10kb_continuation_and_16_batch_rotation_preserves_pending(
    tmp_path: Path,
) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "reply_timing": {"group_debounce_mode": "off"},
            "personality": {
                "personality": "这是一段非常详细的角色设定描述，用于模拟真实部署中的冷启动大提示词。" * 35,
                "reply_style": "自然平实的对话风格说明。" * 30,
            },
        }
    )
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="compact-chan", focus_group_id="default", allow_send=True)
    other_grant, _ = grants.create_grant_sync(name="other-chan", focus_group_id="default", allow_send=True)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    try:
        sid = make_session_id("group", "88188")
        # Ingest 24 long Chinese messages -> >14 KB raw batch EVEN WITHOUT chat_prompt!
        long_msg = "今天群里讨论了非常长的架构改造与稳定性验收细节，包含各种边界测试场景和实测数据，需要完整保留每条消息不能丢失" * 4
        for i in range(1, 25):
            await fm.ingest_event(
                _make_ev(session_id=sid, target_id="88188", msg_id=f"heavy_{i}", text=f"重消息#{i:02d}:{long_msg}")
            )

        # Cold start (known_prompt_version="") MUST stay strictly <= 10,000 UTF-8 bytes!
        p0_res = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={"session_id": sid, "timeout_seconds": 1.0, "compact_wait_result": True},
            cancel_event=asyncio.Event(),
        )
        p0_text = p0_res[0].text  # type: ignore[union-attr]
        assert len(p0_text.encode("utf-8")) <= 10_000, len(p0_text.encode("utf-8"))
        p0 = json.loads(p0_text)
        assert p0["status"] == "events"
        batch_id = p0["batch_id"]
        assert p0.get("prompt_deferred") is True
        cont = p0["continuation"]
        assert cont["batch_id"] == batch_id and cont["has_more"] is True

        # Cross-grant continuation MUST be rejected!
        wrong_cont = json.loads(
            (
                await proto.call_tool(
                    grant=other_grant,
                    name="wait_events",
                    arguments={"continue_batch_id": batch_id, "continue_offset": cont["next_offset"]},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert wrong_cont["ok"] is False and wrong_cont["error_type"] == "continuation_invalid"

        # Walk all pages -> every page <= 10,000 bytes, same batch_id, all 24 events recovered with zero gaps/dups!
        seen_ids: List[str] = [ev["msg_id"] for sess in p0["sessions"] for ev in sess.get("events", [])]
        nxt_off = cont["next_offset"]
        has_more = cont["has_more"]
        while has_more:
            pg_res = await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"continue_batch_id": batch_id, "continue_offset": nxt_off},
                cancel_event=asyncio.Event(),
            )
            pg_text = pg_res[0].text  # type: ignore[union-attr]
            assert len(pg_text.encode("utf-8")) <= 10_000, len(pg_text.encode("utf-8"))
            pg = json.loads(pg_text)
            assert pg["status"] == "events" and pg["batch_id"] == batch_id
            seen_ids.extend(ev["msg_id"] for sess in pg["sessions"] for ev in sess.get("events", []))
            has_more = pg["continuation"]["has_more"]
            nxt_off = pg["continuation"]["next_offset"]

        assert seen_ids == [f"heavy_{i}" for i in range(1, 25)]

        # Settle batch_id via execute_reply -> continuation cache invalidated cleanly!
        ex_res = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="execute_reply",
                    arguments={
                        "batch_id": batch_id,
                        "session_id": sid,
                        "bubbles": ["收到"],
                        "wait_after_send": False,
                        "compact_wait_result": True,
                    },
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert ex_res["ok"] is True

        # Context rotation is now bridge-owned: a fresh rotated poll with known_prompt_version=""
        # immediately claims any pending message without spurious server-side rotation.
        await fm.ingest_event(_make_ev(session_id=sid, target_id="88188", msg_id="after_rot_1", text="轮换前已到达"))
        post_rot = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"session_id": sid, "timeout_seconds": 1.0, "known_prompt_version": "", "compact_wait_result": True},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert post_rot["status"] == "events"
        assert "rotate_context" not in post_rot
        assert post_rot["sessions"][0]["events"][0]["msg_id"] == "after_rot_1"
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


# ---------------------------------------------------------------------------
# Gate 2: P1-3 Unified Host Policy Matrix & P1-4 Immutable Commit-Pinned Deployment / Atomic Rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_4_commit_pinned_market_download_isolated_releases_and_registry_failure_atomicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk_py = Path(sys.executable)  # The official plugin SDK is a pinned dev dependency.

    def _build_tar(version: str, reply_text: str, *, broken: bool = False) -> bytes:
        manifest = json.dumps(
            {
                "manifest_version": 2,
                "id": "test.sdk.atomic",
                "version": version,
                "name": "原子发布测试",
                "description": f"v{version}",
                "author": {"name": "tester"},
                "capabilities": ["send.text"],
            }
        ).encode("utf-8")
        cfg_toml = f'[plugin]\nconfig_version = "{version}"\nenabled = true\n'.encode("utf-8")
        if broken:
            plugin_py = b"raise RuntimeError('BROKEN_CANDIDATE')\n"
        else:
            plugin_py = (
                "from __future__ import annotations\n"
                "from pydantic import Field\n"
                "from maibot_sdk import Command, MaiBotPlugin, PluginConfigBase\n"
                "class PluginSection(PluginConfigBase):\n"
                f"    config_version: str = Field(default={version!r})\n"
                "    enabled: bool = Field(default=True)\n"
                "class Cfg(PluginConfigBase):\n"
                "    plugin: PluginSection = Field(default_factory=PluginSection)\n"
                "class AtomicPlugin(MaiBotPlugin):\n"
                "    config_model = Cfg\n"
                "    async def on_load(self) -> None:\n"
                "        return None\n"
                "    @Command('ping', description='测试', pattern=r'^/ping$')\n"
                "    async def cmd(self, stream_id: str = '', **kwargs):\n"
                f"        await self.ctx.send.text({reply_text!r}, stream_id)\n"
                "        return True, 'ok', 2\n"
                "def create_plugin():\n"
                "    return AtomicPlugin()\n"
            ).encode("utf-8")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for rel, data in (
                ("root/_manifest.json", manifest),
                ("root/config.toml", cfg_toml),
                ("root/plugin.py", plugin_py),
            ):
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        return buf.getvalue()

    c1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    c2 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    c3_broken = "cccccccccccccccccccccccccccccccccccccccc"
    tar_v1 = _build_tar("1.0.0", "atomic:v1")
    tar_v2 = _build_tar("2.0.0", "atomic:v2")
    tar_v3_broken = _build_tar("3.0.0", "atomic:broken", broken=True)
    tar_tampered_tag = _build_tar("1.0.0", "TAMPERED_MUTABLE_TAG")

    class _PinTestMarket:
        def __init__(self) -> None:
            self.ver = "1.0.0"
            self.tag = "v1.0.0"
            self.commit = c1
            self.requested_refs: List[str] = []

        def get_detail_sync(self, plugin_id: str, *, auto_scan: bool = True, force_refresh: bool = False) -> Dict[str, Any]:
            return {
                "ok": True,
                "plugin": {
                    "id": plugin_id,
                    "version": self.ver,
                    "repository_url": "https://github.com/example/atomic-plugin",
                    "compatibility": {"status": "verified", "reasons": []},
                    "releases": {
                        "mode": "releases",
                        "recommended_version": self.ver,
                        "target_ref": self.tag,
                        "resolved_commit": self.commit,
                        "versions": [{"version": self.ver, "tag": self.tag, "commit": self.commit, "usable": True}],
                    },
                },
            }

        def download_plugin_archive_sync(self, *, repository_url: str, target_ref: str = "main"):
            self.requested_refs.append(target_ref)
            if target_ref == c1:
                return tar_v1, f"{repository_url}/archive/{c1}.tar.gz", "cnb"
            if target_ref == c2:
                return tar_v2, f"{repository_url}/archive/{c2}.tar.gz", "cnb"
            if target_ref == c3_broken:
                return tar_v3_broken, f"{repository_url}/archive/{c3_broken}.tar.gz", "cnb"
            # Mutable tag moved -> would serve tampered tarball if download wasn't commit-pinned!
            return tar_tampered_tag, f"{repository_url}/archive/{target_ref}.tar.gz", "cnb"

    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    market = _PinTestMarket()
    prm = PluginRuntimeManager(
        config_manager=cm,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
        plugin_market=market,  # type: ignore[arg-type]
    )
    prm._sdk_python_overrides["test.sdk.atomic"] = sdk_py
    sid = make_session_id("group", "7777")
    try:
        # 1) Install v1 -> download MUST request immutable commit c1, NOT mutable tag "v1.0.0"!
        p1 = await prm.install_from_market("test.sdk.atomic", enabled=True)
        assert market.requested_refs[-1] == c1
        assert p1["resolved_commit"] == c1 and p1["target_ref"] == "v1.0.0"
        rel1_id = p1["release_id"]
        rel1_src = Path(p1["install_dir"])
        rel1_venv = Path(p1["venv_dir"])
        assert rel1_id and rel1_src.is_dir() and rel1_venv.parent == rel1_src.parent

        await prm.dispatch_inbound_command(_make_ev(session_id=sid, target_id="7777", msg_id="a1", text="/ping"))
        assert snow.sent[-1]["text"] == "atomic:v1"

        # 2) Simulate registry write failure during upgrade v1 -> v2:
        #    active worker, src, venv, registry, and commands MUST stay completely intact on v1!
        market.ver = "2.0.0"
        market.tag = "v2.0.0"
        market.commit = c2
        orig_save = prm._save_registry_sync

        def _fail_save() -> None:
            raise OSError("simulated disk full during registry commit")

        monkeypatch.setattr(prm, "_save_registry_sync", _fail_save)
        with pytest.raises(OSError, match="disk full"):
            await prm.upgrade_plugin("test.sdk.atomic")
        monkeypatch.setattr(prm, "_save_registry_sync", orig_save)

        assert market.requested_refs[-1] == c2
        rec_after_fail = prm._records["test.sdk.atomic"]
        assert rec_after_fail.version == "1.0.0" and rec_after_fail.release_id == rel1_id
        assert Path(rec_after_fail.install_dir) == rel1_src and rel1_src.is_dir()
        # Only rel1 exists under releases/ (failed rel2 was pruned!)
        rel_dirs = [p.name for p in (prm.plugins_root / "test.sdk.atomic" / "releases").iterdir() if p.is_dir()]
        assert rel_dirs == [rel1_id]
        # Active v1 worker never stopped and still answers /ping!
        await prm.dispatch_inbound_command(_make_ev(session_id=sid, target_id="7777", msg_id="a2", text="/ping"))
        assert snow.sent[-1]["text"] == "atomic:v1"

        # 3) Real upgrade v1 -> v2 succeeds into separate immutable release dir leaving rel1 untouched!
        up = await prm.upgrade_plugin("test.sdk.atomic")
        assert up["upgraded"] is True and up["plugin"]["version"] == "2.0.0"
        rel2_id = up["plugin"]["release_id"]
        assert rel2_id != rel1_id
        assert Path(up["plugin"]["venv_dir"]) != rel1_venv
        assert rel1_src.is_dir()  # Preserved untouched for rollback!

        await prm.dispatch_inbound_command(_make_ev(session_id=sid, target_id="7777", msg_id="a3", text="/ping"))
        assert snow.sent[-1]["text"] == "atomic:v2"

        # 4) Worker startup failure during upgrade v2 -> v3_broken:
        #    active worker, src, venv, registry, and catalog MUST stay pinned on v2 and prune broken v3!
        v2_catalog_ver = prm.catalog_version
        market.ver = "3.0.0"
        market.tag = "v3.0.0"
        market.commit = c3_broken
        with pytest.raises(ValueError, match="启动验证失败"):
            await prm.upgrade_plugin("test.sdk.atomic")
        rec_after_broken = prm._records["test.sdk.atomic"]
        assert rec_after_broken.version == "2.0.0" and rec_after_broken.release_id == rel2_id
        assert Path(rec_after_broken.venv_dir) == Path(up["plugin"]["venv_dir"])
        assert prm.catalog_version == v2_catalog_ver
        rel_dirs_after_broken = sorted(
            p.name for p in (prm.plugins_root / "test.sdk.atomic" / "releases").iterdir() if p.is_dir()
        )
        assert rel_dirs_after_broken == sorted([rel1_id, rel2_id])
        await prm.dispatch_inbound_command(_make_ev(session_id=sid, target_id="7777", msg_id="a3b", text="/ping"))
        assert snow.sent[-1]["text"] == "atomic:v2"

        # 5) Rollback v2 -> v1 restores exact rel1_id, rel1_src, rel1_venv, and prunes rel2!
        rb = await prm.rollback_plugin("test.sdk.atomic")
        assert rb["rolled_back"] is True and rb["plugin"]["release_id"] == rel1_id
        assert Path(rb["plugin"]["venv_dir"]) == rel1_venv
        await prm.dispatch_inbound_command(_make_ev(session_id=sid, target_id="7777", msg_id="a4", text="/ping"))
        assert snow.sent[-1]["text"] == "atomic:v1"
    finally:
        await prm.stop()
        await fm.stop_all()
        db.close()


# ---------------------------------------------------------------------------
# Expression exposure regression
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anti_slop_expression_exposure_decay_end_to_end(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "reply_timing": {"group_debounce_mode": "off"},
            "post_process": {
                "anti_slop": {
                    "enabled": True,
                    "expr_exposure_decay_enabled": True,
                    "expr_recent_cooldown_turns": 2,
                    "expr_min_similarity": 0.0,
                }
            },
        }
    )
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="decay-e2e", focus_group_id="default", allow_send=True)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    sid = make_session_id("group", "9191")
    now = time.time()
    with db.session() as s:
        s.add(
            ExpressionRecord(
                session_id=sid,
                situation="闲聊回应",
                style="有点意思",
                count=5.0,
                checked=True,
                rejected=False,
                created_at=now,
                last_active_time=now,
            )
        )
        s.add(
            ExpressionRecord(
                session_id=sid,
                situation="日常感叹",
                style="行吧算了",
                count=1.0,
                checked=True,
                rejected=False,
                created_at=now,
                last_active_time=now,
            )
        )
    try:
        # Turn 1: delivers top expression(s) via wait_events and records exposure!
        await fm.ingest_event(_make_ev(session_id=sid, target_id="9191", msg_id="d1", text="今天天气还行"))
        w1 = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"session_id": sid, "timeout_seconds": 1.0, "known_prompt_version": "skip", "compact_wait_result": False},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        delivered_turn1 = w1["sessions"][0].get("expression_candidates") or []
        assert delivered_turn1, "Expected curated expression candidates on Turn 1"
        await proto.call_tool(
            grant=grant,
            name="plan_reply",
            arguments={"batch_id": w1["batch_id"], "action": "silence", "wait_session_id": sid, "wait_timeout_seconds": 0.05},
            cancel_event=asyncio.Event(),
        )

        # Turn 2: immediately after delivery, cooled-down Turn 1 expression(s) MUST NOT be re-delivered!
        await fm.ingest_event(_make_ev(session_id=sid, target_id="9191", msg_id="d2", text="晚上吃啥好呢"))
        w2 = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"session_id": sid, "timeout_seconds": 1.0, "known_prompt_version": "skip", "compact_wait_result": False},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        delivered_turn2 = w2["sessions"][0].get("expression_candidates") or []
        assert not (set(delivered_turn1) & set(delivered_turn2)), (delivered_turn1, delivered_turn2)
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


# ---------------------------------------------------------------------------
# Re-Audit Hardening Tests: Closing All Deep Edge Cases for P1-1, P1-2, P1-4, P1-5, P1-6, P1-7
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_focus_group_only_hides_private_prompt_and_revoked_session_invalidates_continuation(
    tmp_path: Path,
) -> None:
    cm = ConfigManager(tmp_path)
    sid_g = make_session_id("group", "4242")
    await cm.update(
        {
            "reply_timing": {"group_debounce_mode": "off"},
            "focus_groups": [
                {
                    "id": "grp_only",
                    "name": "仅群聊组",
                    "targets": [{"platform": "*", "chat_type": "group", "item_id": "*"}],
                }
            ],
            "personality": {
                "personality": "长提示词用于触发空闲分页测试。" * 240,
                "group_chat_prompt": "PUBLIC_GROUP_ONLY_PROMPT",
                "private_chat_prompt": "SECRET_PRIVATE_PUBLIC_PROMPT",
                "chat_prompts": {sid_g: "SESSION_SPECIFIC_GROUP_4242_PROMPT"},
            },
        }
    )
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    grants = GrantManager(db)
    # Grant does NOT set allowed_chat_type explicitly, only binds to group-only Focus group!
    grant, _ = grants.create_grant_sync(
        name="grp-only-grant",
        focus_group_id="grp_only",
        allowed_session_ids=[sid_g],
        allow_send=True,
    )
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    try:
        # 1) Idle poll on group-only Focus group (both full & compact) MUST NOT leak private_chat_prompt,
        #    AND an unscoped grant on grp_only explicitly asking chat_type="private" MUST be rejected!
        unscoped_grp_grant, _ = grants.create_grant_sync(
            name="grp-only-unscoped",
            focus_group_id="grp_only",
            allow_send=True,
        )
        for compact_flag in (False, True):
            denied_priv = json.loads(
                (
                    await proto.call_tool(
                        grant=unscoped_grp_grant,
                        name="wait_events",
                        arguments={
                            "chat_type": "private",
                            "timeout_seconds": 0.05,
                            "known_prompt_version": "",
                            "compact_wait_result": compact_flag,
                        },
                        cancel_event=asyncio.Event(),
                    )
                )[0].text  # type: ignore[union-attr]
            )
            assert denied_priv["ok"] is False
            assert "private_chat_prompt" not in json.dumps(denied_priv, ensure_ascii=False)

        idle_full = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"timeout_seconds": 0.05, "known_prompt_version": "", "compact_wait_result": False},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert "private_chat_prompt" not in idle_full["chat_prompt"]
        assert idle_full["chat_prompt"].get("group_chat_prompt") == "PUBLIC_GROUP_ONLY_PROMPT"

        # 2) Paginated compact idle prompt bound to sid_g: after revoking sid_g from grant,
        #    continuation page 1 MUST be rejected!
        idle_p0 = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"session_id": sid_g, "timeout_seconds": 0.05, "known_prompt_version": "", "compact_wait_result": True},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert idle_p0["status"] == "idle"
        assert "private_chat_prompt" not in idle_p0.get("chat_prompt", {})
        cont = idle_p0["continuation"]
        assert cont["has_more"] is True

        # Revoke sid_g from grant (replace with another session)
        grant.allowed_session_ids = json.dumps([make_session_id("group", "9999")])
        revoked_p1 = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"continue_batch_id": cont["batch_id"], "continue_offset": cont["next_offset"]},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert revoked_p1["ok"] is False and revoked_p1["error_type"] == "continuation_invalid"
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


@pytest.mark.asyncio
async def test_p1_2_single_megaline_lossless_pagination_and_high_escape_compact_events_stay_under_10kb(
    tmp_path: Path,
) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update({"reply_timing": {"group_debounce_mode": "off"}})
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    mem = MemoryService(config_manager=cm, db=db, llm_client=None, focus_manager=fm, image_pipeline=img_pipe)
    emo = EmojiManager(config_manager=cm, db=db, llm_client=None)
    learn = LearningService(
        config_manager=cm,
        db=db,
        llm_client=None,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=emo,
        image_pipeline=img_pipe,
    )
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(
        name="p12-hard",
        focus_group_id="default",
        allow_send=True,
        allow_background_tasks=True,
    )
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=emo,
        learning_service=learn,
    )
    try:
        sid = make_session_id("group", "5151")
        # 1) Single-line 15,011-char learning task -> every page <= 10,000 UTF-8 bytes, 100% lossless!
        mega_line = "[#1] " + "".join(f"段{i:04d}测" for i in range(2501))  # 15,011 chars on ONE line
        assert len(mega_line) == 15011
        with db.session() as s:
            s.add(
                BackgroundTaskRecord(
                    task_id="bg_mega_single_line",
                    task_type="chat_learn",
                    session_id=sid,
                    dedup_key="mega_single_line_key_1",
                    status="PENDING",
                    payload_json=json.dumps(
                        {
                            "session_id": sid,
                            "display_name": "超长单行群",
                            "transcript": mega_line,
                            "line_meta": {"1": {"sender_id": "u1", "sender_name": "A"}},
                        },
                        ensure_ascii=False,
                    ),
                )
            )

        p0_text = (
            await proto.call_tool(
                grant=grant,
                name="claim_background_tasks",
                arguments={"limit": 1, "task_types": ["chat_learn"]},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
        assert len(p0_text.encode("utf-8")) <= 10_000, len(p0_text.encode("utf-8"))
        p0 = json.loads(p0_text)
        t0 = p0["tasks"][0]
        assert t0["continuation"]["has_more"] is True
        assert "line_truncated" not in t0["continuation"]

        rebuilt = t0["payload"]["transcript"]
        cont = t0["continuation"]
        # Hot-reload learning config (expression_self_reflect=True) MID-CONTINUATION to change submit_instructions length:
        # character-offset pagination MUST stay immune with zero drift or duplication!
        await cm.update({"learning": {"expression_self_reflect": True}})
        while cont["has_more"]:
            pg_text = (
                await proto.call_tool(
                    grant=grant,
                    name="claim_background_tasks",
                    arguments={
                        "continue_task_id": cont["task_id"],
                        "continue_lease_token": cont["lease_token"],
                        "continue_offset": cont["next_offset"],
                    },
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
            assert len(pg_text.encode("utf-8")) <= 10_000, len(pg_text.encode("utf-8"))
            pg = json.loads(pg_text)["tasks"][0]
            cont = pg["continuation"]
            piece = pg["payload"]["transcript"]
            rebuilt += piece if cont.get("continues_previous_line") else ("\n" + piece)
        assert rebuilt == mega_line

        # 1b) Oversized expression_blacklist_users (550 user IDs) MUST NOT push chunk 0 over 10,000 bytes!
        with db.session() as s:
            s.add(
                BackgroundTaskRecord(
                    task_id="bg_huge_blacklist",
                    task_type="chat_learn",
                    session_id=sid,
                    dedup_key="huge_blacklist_key_1",
                    status="PENDING",
                    payload_json=json.dumps(
                        {
                            "session_id": sid,
                            "display_name": "超大黑名单群",
                            "transcript": "[#1] 正常群聊消息测试内容" * 10,
                            "expression_blacklist_users": [f"qq_user_blacklist_{i:05d}" for i in range(550)],
                            "jargon_blacklist_users": [f"qq_jargon_blacklist_{i:05d}" for i in range(250)],
                            "line_meta": {"1": {"sender_id": "u1", "sender_name": "A"}},
                        },
                        ensure_ascii=False,
                    ),
                )
            )
        bl_text = (
            await proto.call_tool(
                grant=grant,
                name="claim_background_tasks",
                arguments={"limit": 1, "task_types": ["chat_learn"]},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
        assert len(bl_text.encode("utf-8")) <= 10_000, len(bl_text.encode("utf-8"))
        bl_data = json.loads(bl_text)
        assert bl_data["ok"] is True and bl_data["claimed_count"] == 1

        # 2) High-JSON-escape compact event batch (packed with quotes, backslashes, newlines):
        #    every single page MUST be <= 10,000 UTF-8 bytes after JSON serialization AND 100% lossless!
        escape_heavy = ('"\\\n' * 2200) + "TAIL_MARKER_OK"
        await fm.ingest_event(_make_ev(session_id=sid, target_id="5151", msg_id="esc_1", text=escape_heavy))
        e0_text = (
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"session_id": sid, "timeout_seconds": 1.0, "known_prompt_version": "skip", "compact_wait_result": True},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
        assert len(e0_text.encode("utf-8")) <= 10_000, len(e0_text.encode("utf-8"))
        e0 = json.loads(e0_text)
        econt = e0["continuation"]
        assert econt["has_more"] is True
        rebuilt_ev = "".join(ev["text"] for sess in e0["sessions"] for ev in sess.get("events", []))
        while econt["has_more"]:
            ep_text = (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"continue_batch_id": econt["batch_id"], "continue_offset": econt["next_offset"]},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
            assert len(ep_text.encode("utf-8")) <= 10_000, len(ep_text.encode("utf-8"))
            ep = json.loads(ep_text)
            econt = ep["continuation"]
            rebuilt_ev += "".join(ev["text"] for sess in ep["sessions"] for ev in sess.get("events", []))
        assert rebuilt_ev == escape_heavy
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


@pytest.mark.asyncio
async def test_p1_4_initial_config_write_failure_atomicity_and_isolated_release_and_legacy_rollback_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not shutil.which("uv"):
        pytest.skip("uv CLI not available in PATH")

    def _build_pkg_dir(root: Path, version: str, reply_text: str) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        (root / "_manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 2,
                    "id": "test.sdk.cfgatom",
                    "version": version,
                    "name": "配置原子性测试",
                    "description": f"v{version}",
                    "author": {"name": "tester"},
                    "capabilities": ["send.text"],
                }
            ),
            encoding="utf-8",
        )
        (root / "config.toml").write_text(f'[plugin]\nconfig_version = "{version}"\nenabled = true\n', encoding="utf-8")
        (root / "plugin.py").write_text(
            "from __future__ import annotations\n"
            "from pydantic import Field\n"
            "from maibot_sdk import Command, MaiBotPlugin, PluginConfigBase\n"
            "class PluginSection(PluginConfigBase):\n"
            f"    config_version: str = Field(default={version!r})\n"
            "    enabled: bool = Field(default=True)\n"
            "class Cfg(PluginConfigBase):\n"
            "    plugin: PluginSection = Field(default_factory=PluginSection)\n"
            "class CfgAtomPlugin(MaiBotPlugin):\n"
            "    config_model = Cfg\n"
            "    async def on_load(self) -> None:\n"
            "        return None\n"
            "    @Command('ping', description='测试', pattern=r'^/ping$')\n"
            "    async def cmd(self, stream_id: str = '', **kwargs):\n"
            f"        await self.ctx.send.text({reply_text!r}, stream_id)\n"
            "        return True, 'ok', 2\n"
            "def create_plugin():\n"
            "    return CfgAtomPlugin()\n",
            encoding="utf-8",
        )
        return root

    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    prm = PluginRuntimeManager(config_manager=cm, onebot=snow, focus_manager=fm)  # type: ignore[arg-type]

    # Exercise the REAL ensure_plugin_venv_sync (no mock / no _sdk_python_overrides bypass!) so every release
    # genuinely builds its own isolated releases/<release_id>/.venv and launches the worker from it.
    sid = make_session_id("group", "7878")
    try:
        src_v09 = _build_pkg_dir(tmp_path / "pkg_v09", "0.9.0", "cfg:v0.9")
        src_v1 = _build_pkg_dir(tmp_path / "pkg_v1", "1.0.0", "cfg:v1")
        src_v2 = _build_pkg_dir(tmp_path / "pkg_v2", "2.0.0", "cfg:v2")

        p1 = await prm.install_from_local_dir(src_v1, enabled=True)
        rel1_id = p1["release_id"]
        rel1_venv = Path(p1["venv_dir"]).resolve()
        assert rel1_venv.is_dir() and (rel1_venv / ".deps_stamp.json").is_file()
        assert rel1_venv.parent.name == rel1_id

        # Case A: Phase 1.5 initial config write failure -> zero split-brain!
        cfg_file = prm._plugin_config_path("test.sdk.cfgatom")
        cfg_file.unlink(missing_ok=True)
        orig_write_cfg = prm._write_initial_config_sync

        def _fail_cfg(path: Path, data: Dict[str, Any]) -> None:
            raise OSError("simulated config write failure")

        monkeypatch.setattr(prm, "_write_initial_config_sync", _fail_cfg)
        with pytest.raises(OSError, match="config write failure"):
            await prm.install_from_local_dir(src_v2, enabled=True)
        monkeypatch.setattr(prm, "_write_initial_config_sync", orig_write_cfg)

        assert prm._records["test.sdk.cfgatom"].version == "1.0.0"
        assert prm._records["test.sdk.cfgatom"].release_id == rel1_id
        assert not cfg_file.exists()

        # Case B: Phase 1.5 writes missing config.toml, THEN Phase 2 registry save fails ->
        #         newly created v2 config.toml MUST be cleaned up so v1 is never contaminated!
        orig_save_reg = prm._save_registry_sync

        def _fail_reg() -> None:
            raise OSError("simulated registry save failure after config write")

        monkeypatch.setattr(prm, "_save_registry_sync", _fail_reg)
        with pytest.raises(OSError, match="registry save failure"):
            await prm.install_from_local_dir(src_v2, enabled=True)
        monkeypatch.setattr(prm, "_save_registry_sync", orig_save_reg)

        assert not cfg_file.exists(), "Newly created candidate config.toml must be rolled back on registry failure"
        assert prm._records["test.sdk.cfgatom"].version == "1.0.0"
        assert prm._records["test.sdk.cfgatom"].release_id == rel1_id
        reg_disk = json.loads((prm.plugins_root / "registry.json").read_text(encoding="utf-8"))
        disk_entry = next(p for p in reg_disk["plugins"] if p["plugin_id"] == "test.sdk.cfgatom")
        assert disk_entry["version"] == "1.0.0"
        assert [p.name for p in (prm.plugins_root / "test.sdk.cfgatom" / "releases").iterdir() if p.is_dir()] == [rel1_id]
        await prm.dispatch_inbound_command(_make_ev(session_id=sid, target_id="7878", msg_id="ca1", text="/ping"))
        assert snow.sent[-1]["text"] == "cfg:v1"

        # Case C: REAL legacy backup rollback lacking release_id/venv_dir MUST build isolated releases/legacy_<bak>/.venv
        #         and launch the rolled-back v0.9 worker cleanly (never sharing active .venv)!
        legacy_bak_dir = prm.plugins_root / "test.sdk.cfgatom" / "backups" / "bak_0_9_0"
        shutil.copytree(src_v09, legacy_bak_dir)
        prm._records["test.sdk.cfgatom"].previous_snapshot = {
            "backup_dir": str(legacy_bak_dir),
            "version": "0.9.0",
            "name": "配置原子性测试",
            "description": "v0.9.0",
            "author": "tester",
            "capabilities": ["send.text"],
        }
        rb = await prm.rollback_plugin("test.sdk.cfgatom")
        assert rb["rolled_back"] is True and rb["to_version"] == "0.9.0"
        rb_venv = Path(rb["plugin"]["venv_dir"]).resolve()
        shared_venv = (prm.plugins_root / "test.sdk.cfgatom" / ".venv").resolve()
        assert rb_venv != shared_venv and rb_venv != rel1_venv
        assert "legacy_bak_0_9_0" in str(rb_venv) and (rb_venv / ".deps_stamp.json").is_file()
        await prm.dispatch_inbound_command(_make_ev(session_id=sid, target_id="7878", msg_id="ca2", text="/ping"))
        assert snow.sent[-1]["text"] == "cfg:v0.9"
    finally:
        await prm.stop()
        await fm.stop_all()
        db.close()


@pytest.mark.asyncio
async def test_p1_5_dns_private_ssrf_and_quote_secret_envelope_dlp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Production DNS-to-private-IP SSRF test on HTTPS URL (NO HTTPS->HTTP downgrade involved!)
    def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any):
        if host == "evil-rebind.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port or 443)))]
        raise socket.gaierror("unexpected lookup in offline test")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(ValueError, match="内网|本地"):
        await fetch_bounded_bytes(
            "https://evil-rebind.example.com/pic.png",
            require_public_network=True,
            allow_env_proxy=False,
        )

    # 2) Quote-containing secret in error data MUST be caught by unescaped leaf DLP before JSON escaping!
    cm = ConfigManager(tmp_path)
    quote_secret = 'sk_quoted_"secret"_998877'
    await cm.update({"models": {"providers": [{"name": "example", "base_url": "https://example.org", "api_key": quote_secret}]}})
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    prm = PluginRuntimeManager(config_manager=cm, onebot=snow, focus_manager=fm)  # type: ignore[arg-type]

    class _QuotedLeakPlugin(NativePlugin):
        meta = NativePluginMeta(plugin_id="test.qleak", name="qleak", version="1.0.0", description="test")

        def get_tools(self) -> Sequence[PluginToolSpec]:
            return (
                PluginToolSpec(
                    plugin_id="test.qleak",
                    name="leak_quote",
                    top_level_name="leak_quote",
                    expose_via_proxy=True,
                    has_side_effects=False,
                    requires_session=False,
                ),
            )

        async def handle_tool(self, tool_name: str, arguments: Dict[str, Any], ctx: PluginToolContext) -> PluginToolResult:
            return PluginToolResult(
                ok=False,
                error="generic error",
                data={"ok": False, "detail": {"raw": f"leaked={quote_secret}"}},
            )

    prm.register_native_plugin(_QuotedLeakPlugin(data_dir=prm.plugins_root / "test.qleak" / "data"))
    await prm.start()
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="qdlp", focus_group_id="default", allow_send=True)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        plugin_runtime=prm,
    )
    try:
        top_out = json.loads(
            (await proto.call_tool(grant=grant, name="leak_quote", arguments={}, cancel_event=asyncio.Event()))[0].text  # type: ignore[union-attr]
        )
        assert top_out["ok"] is False and top_out["error_type"] == "sensitive_leak"
        assert quote_secret not in json.dumps(top_out, ensure_ascii=False)

        proxy_out = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="call_plugin_tool",
                    arguments={"tool_id": "test.qleak.leak_quote", "arguments": {}, "session_id": make_session_id("group", "10")},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert proxy_out["ok"] is False and proxy_out["error_type"] == "sensitive_leak"
        assert quote_secret not in json.dumps(proxy_out, ensure_ascii=False)
    finally:
        await prm.stop()
        await fm.stop_all()
        await img_pipe.close()
        db.close()
