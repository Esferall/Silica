"""Local synthetic chats. Capture the exact search and final agent prompt."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from mcp import types

from maibot_mcp.bridge.agy_process import AgyTurnResult
from maibot_mcp.bridge.mcp_client import merge_wait_event_pages, _parse_call_tool_result
from maibot_mcp.bridge.prompts import format_turn_message
from maibot_mcp.bridge.runner import BridgeConfig, ChannelWorker
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import MessageRecord
from maibot_mcp.focus.group_manager import FocusBatch, FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.models import InboundEvent

GROUP = "qq:group:501"
PRIVATE = "qq:private:101"


class Chats:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cm = ConfigManager(root)
        config = self.cm.config.memory
        config.person_profile_enabled = config.image_memory_enabled = False
        config.pre_inject_limit = 1
        self.db = DatabaseManager(self.cm.data_dir / "events.sqlite3")
        self.fm = FocusManager(self.cm, self.db)
        self.images = ImagePipeline(self.cm, self.cm.data_dir / "images")
        self.memory = MemoryService(
            config_manager=self.cm,
            db=self.db,
            llm_client=Mock(),
            focus_manager=self.fm,
            image_pipeline=self.images,
        )
        self.memory._state = "ready"
        self.memory._kernel = Mock()
        self.queries: list[tuple[str, str]] = []
        monkeypatch.setattr(self.memory, "search_memory", self.search)

    async def search(self, query: str, *, session_id: str, **options: Any) -> dict[str, Any]:
        assert options["heuristic_mode"] and options["limit"] == 4
        self.queries.append((session_id, query))
        # Two overlapping discussions. Only use the words in the actual search request.
        options_by_topic = [
            (("咖啡", "烘焙", "浓缩", "奶泡"), "咖啡机需要除垢"),
            (("显卡", "散热", "风扇"), "显卡需要更换硅脂"),
        ]
        _, text = max(options_by_topic, key=lambda item: sum(term in query for term in item[0]))
        return {
            "hits": [
                {"text": "别人的私人信息", "source": "chat_summary:qq:private:911", "score": 1.0},
                {"text": text, "source": "chat_summary:" + session_id, "score": 0.91},
            ]
        }

    def history(self, sender: str, msg: str, text: str, *, sid: str = GROUP, **options: Any) -> None:
        with self.db.session() as rows:
            rows.add(MessageRecord(session_id=sid, sender_id=sender, platform_msg_id=msg, plain_text=text, **options))

    async def user(self, sender: str, msg: str, text: str, *, sid: str = GROUP, reply: str = "") -> InboundEvent:
        platform, kind, target = sid.split(":")
        event = InboundEvent(
            session_id=sid,
            platform=platform,
            chat_type=kind,
            target_id=target,
            sender_id=sender,
            platform_msg_id=msg,
            reply_to_msg_id=reply,
            plain_text=text,
            pure_text=text,
            sender_name=sender,
        )
        await self.fm.ingest_event(event)
        return event

    async def inject(self, *events: InboundEvent) -> dict[str, Any]:
        sid = events[-1].session_id
        batch = FocusBatch(
            batch_id="b",
            group_id="default",
            created_at=time.time(),
            expires_at=time.time() + 30,
            events=list(events),
            session_watermarks={sid: 5},
            session_names={sid: "fixture"},
        )
        return await self.memory.build_pre_injections(batch)


@pytest.fixture
async def chats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Chats]:
    demo = Chats(tmp_path, monkeypatch)
    try:
        yield demo
    finally:
        await demo.fm.stop_all()
        await demo.images.close()
        demo.db.close()


async def test_parallel_conversations_and_final_prompt(chats: Chats) -> None:
    chats.history("101", "1", "显卡散热太差了")
    chats.history("202", "2", "咖啡豆的烘焙温度")
    chats.history("303", "3", "浓缩咖啡加奶泡")
    followup = await chats.user("101", "4", "那怎么解决？")
    injected = await chats.inject(followup)
    assert len(chats.queries) == 1
    query = chats.queries[0][1]
    assert "显卡散热" in query and "咖啡" not in query and query.count("那怎么解决？") == 1
    for codex in (False, True):
        for cold in (True, False):
            prompt = format_turn_message(
                session_id=GROUP,
                chat_type="group",
                batch_payload={"batch_id": "b", "pre_injections": injected},
                attached_image_files=[],
                is_first_turn=cold,
                codex=codex,
            )
            assert "显卡需要更换硅脂" in prompt and "咖啡机需要除垢" not in prompt
            assert "别人的私人信息" not in prompt


async def test_quote_wins_over_more_recent_topic_by_same_author(chats: Chats) -> None:
    chats.history("202", "1", "显卡散热方案")
    for i in range(2, 10):
        chats.history("101", str(i), "研究浓缩咖啡的烘焙和奶泡")
    followup = await chats.user("101", "10", "后来呢", reply="1")
    await chats.inject(followup)
    query = chats.queries[0][1]
    assert "显卡散热" in query and "咖啡" not in query


async def test_switch_and_return_in_cache_with_no_extra_search(chats: Chats) -> None:
    first = await chats.user("101", "1", "显卡散热怎么样")
    initial = await chats.inject(first)
    assert initial["memories"][0]["text"] == "显卡需要更换硅脂"
    second = await chats.user("101", "2", "那怎么办")
    assert await chats.inject(second) == initial
    unrelated = await chats.user("101", "3", "咖啡豆的烘焙温度")
    assert "memories" not in await chats.inject(unrelated)
    assert "memories" not in await chats.inject(await chats.user("101", "4", "然后呢"))
    assert "memories" not in await chats.inject(await chats.user("202", "5", "早安"))
    assert await chats.inject(await chats.user("101", "6", "显卡的散热器怎么换")) == initial
    assert len(chats.queries) == 1
    chats.memory.clear_delivered_profiles(GROUP)
    again = await chats.inject(await chats.user("101", "7", "换个话题，浓缩咖啡"))
    assert again["memories"][0]["text"] == "咖啡机需要除垢"
    assert len(chats.queries) == 2 and "显卡" not in chats.queries[-1][1]


async def test_scope_clear_recall_and_private_context(chats: Chats) -> None:
    chats.history("101", "1", "显卡清理前", sid=PRIVATE)
    chats.history("101", "2", "/clear", sid=PRIVATE, clear_context_marker=True, is_command=True)
    chats.history("101", "3", "显卡散热要检查风扇", sid=PRIVATE)
    chats.history("101", "4", "显卡撤回", sid=PRIVATE, recalled=True)
    chats.history("101", "5", "显卡命令", sid=PRIVATE, is_command=True)
    chats.history("101", "6", "显卡扮演", sid=PRIVATE, domain="example_rp")
    chats.history("101", "7", "显卡跨群", sid=GROUP)
    user = await chats.user("101", "8", "显卡现在还好吗", sid=PRIVATE)
    chats.history("101", "9", "显卡后到的消息", sid=PRIVATE)
    result = await chats.inject(user)
    assert result["memories"][0]["session_id"] == PRIVATE
    assert chats.queries == [(PRIVATE, "显卡散热要检查风扇 显卡现在还好吗")]


async def test_multi_message_turn_and_char_budget(chats: Chats) -> None:
    messages = [
        await chats.user("101", "1", "显卡风扇过热"),
        await chats.user("202", "2", "咖啡烘焙温度是多少"),
        await chats.user("101", "3", "能修吗"),
    ]
    await chats.inject(*messages)
    query = chats.queries[0][1]
    assert "显卡风扇" in query and query.endswith("能修吗") and "咖啡" not in query
    chats.memory.clear_delivered_profiles(GROUP)
    for i in range(4, 28):
        chats.history("101", str(i), f"显卡风扇{i}" + "描述" * 140)
    await chats.inject(await chats.user("101", "30", "显卡风扇有什么办法"))
    assert len(chats.queries) == 2 and len(chats.queries[-1][1]) <= 260
    assert chats.queries[-1][1].endswith("显卡风扇有什么办法")


async def test_question_template_alone_does_not_make_a_topic(chats: Chats) -> None:
    hot = await chats.user("101", "1", "你觉得显卡怎么样")
    await chats.inject(hot)
    switched = await chats.user("101", "2", "你觉得咖啡怎么样")
    assert "memories" not in await chats.inject(switched)
    assert len(chats.queries) == 1
    chats.memory.clear_delivered_profiles(GROUP)
    await chats.inject(switched)
    assert chats.queries[-1] == (GROUP, "你觉得咖啡怎么样")


async def test_short_reply_chain_and_no_unrelated_fallback(chats: Chats) -> None:
    chats.history("202", "10", "风扇转速会影响显卡散热")
    chats.history("303", "11", "然后呢", reply_to_msg_id="10")
    chats.history("101", "12", "研究浓缩咖啡的烘焙和奶泡")
    direct = await chats.user("101", "13", "解决了吗", reply="11")
    await chats.inject(direct)
    assert chats.queries == [(GROUP, "风扇转速会影响显卡散热 解决了吗")]
    chats.memory.clear_delivered_profiles(GROUP)
    stranger = await chats.user("404", "14", "然后呢")
    assert "memories" not in await chats.inject(stranger)
    assert len(chats.queries) == 1


async def test_focus_to_provider_keeps_only_topic_recall(chats: Chats, tmp_path: Path) -> None:
    cfg = chats.cm.config
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.reply_timing.group_dynamic_gate_enabled = False
    grant, _ = GrantManager(chats.db).create_grant_sync(name="test")
    protocol = McpProtocolService(
        config_manager=chats.cm,
        db=chats.db,
        focus_manager=chats.fm,
        onebot=OneBotClient(chats.cm, on_event=chats.fm.ingest_event),
        image_pipeline=chats.images,
    )
    protocol.register_pre_injection_hook(chats.memory.build_pre_injections)
    agent = Mock()
    agent.is_running = False
    agent.conversation_id = "fixture"
    agent.turns_completed = 0
    agent.close = AsyncMock()
    agent.send_turn = AsyncMock(return_value=AgyTurnResult(status="SUCCESS", settled_batch=True))
    worker = ChannelWorker(
        session_id=GROUP,
        config=BridgeConfig(mcp_url="local", mcp_token="test", data_dir=tmp_path, workspace_root=tmp_path / "ws"),
        agy_factory=lambda: agent,
    )
    try:
        chats.history("101", "1", "显卡散热出问题了")
        chats.history("202", "2", "最近在研究浓缩咖啡烘焙还有奶泡")
        await chats.user("101", "3", "然后呢")
        raw = await protocol.call_tool(
            grant=grant,
            name="wait_events",
            cancel_event=asyncio.Event(),
            arguments={"session_id": GROUP, "timeout_seconds": 3, "compact_wait_result": True},
        )
        page, images = _parse_call_tool_result(types.CallToolResult(content=[*raw]))
        payload = merge_wait_event_pages([page])
        assert payload["status"] == "events"
        await worker.handle_wait_result(AsyncMock(), payload, images)
        agent.send_turn.assert_awaited_once()
        prompt = agent.send_turn.await_args.args[0]
        assert "显卡需要更换硅脂" in prompt and "咖啡机需要除垢" not in prompt
        assert "别人的私人信息" not in prompt and "然后呢" in prompt
        assert len(chats.queries) == 1
    finally:
        await worker.stop()
        await protocol.close()


async def test_plan_confirmation_uses_same_author_across_turns(chats: Chats) -> None:
    chats.history("101", "1", "下周一起去检查显卡风扇吗")
    chats.history("202", "2", "我去买杯浓缩咖啡")
    confirmation = await chats.user("101", "3", "好耶，那就周六见！")
    injected = await chats.inject(confirmation)
    assert chats.queries == [(GROUP, "下周一起去检查显卡风扇吗 好耶，那就周六见！")]
    assert injected["memories"][0]["text"] == "显卡需要更换硅脂"
    hot = await chats.inject(await chats.user("101", "4", "那就这么定了"))
    assert hot == injected
    switched = await chats.inject(await chats.user("101", "5", "那就周六去买咖啡吧"))
    late = await chats.inject(await chats.user("101", "6", "那什么时候见？"))
    assert "memories" not in switched and "memories" not in late
    for i, payload in enumerate((injected, hot, switched, late)):
        prompt = format_turn_message(
            session_id=GROUP,
            chat_type="group",
            batch_payload={"batch_id": str(i), "pre_injections": payload},
            attached_image_files=[],
            is_first_turn=i == 0,
        )
        assert ("显卡需要更换硅脂" in prompt) == (i < 2)
        assert "别人的私人信息" not in prompt and "咖啡机需要除垢" not in prompt
    assert len(chats.queries) == 1


async def test_interleaved_topic_change_invalidates_previous_followup(chats: Chats) -> None:
    initial = await chats.inject(await chats.user("101", "1", "下周去修显卡吗"))
    assert initial["memories"][0]["text"] == "显卡需要更换硅脂"
    other_topic = await chats.user("101", "2", "咖啡店下午营业吗")
    other_author = await chats.user("202", "3", "显卡风扇修好了吗")
    assert "memories" not in await chats.inject(other_topic, other_author)
    assert "memories" not in await chats.inject(await chats.user("101", "4", "那怎么办"))
    assert len(chats.queries) == 1
