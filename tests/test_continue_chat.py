"""Exercise the bridge's real wait/send path with a local database and no QQ connection."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import types

from maibot_mcp.bridge.agy_process import AgyTurnResult
from maibot_mcp.bridge.mcp_client import McpBridgeClient
from maibot_mcp.bridge.runner import BridgeConfig, ChannelWorker
from maibot_mcp.media.tts import TtsSynthesisResult, VoiceTtsService

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent

SID = "qq:private:101"
GROUP = "qq:group:102"


class Chat:
    def __init__(self, root: Path, patch: pytest.MonkeyPatch) -> None:
        self.cfg = ConfigManager(root)
        self.db = DatabaseManager(self.cfg.data_dir / "app.sqlite3")
        self.focus = FocusManager(self.cfg, self.db)
        self.sent: list[str] = []
        self.grant, _ = GrantManager(self.db).create_grant_sync(name="test")
        self.snow = OneBotClient(self.cfg, on_event=self.focus.ingest_event)
        self.hold = asyncio.Event()
        self.flush = asyncio.Event()
        self.fail = ""

        async def send(**kw: Any) -> dict[str, Any]:
            text = str(kw.get("text") or kw.get("transcript"))
            if text == "等我":
                self.hold.set()
                await self.flush.wait()
            if text == self.fail:
                raise RuntimeError("delivery failed")
            self.sent.append(text)
            return {"message_id": f"out{len(self.sent)}", "segments": []}

        patch.setattr(self.snow, "send_message", send)
        patch.setattr(self.snow, "send_voice", send)
        self.tts = VoiceTtsService(config_manager=self.cfg, data_dir=self.cfg.data_dir)
        self.proto = self.service()

    def service(self) -> McpProtocolService:
        return McpProtocolService(config_manager=self.cfg, db=self.db, focus_manager=self.focus,
                                  onebot=self.snow, voice_tts=self.tts, image_pipeline=ImagePipeline(self.cfg, self.cfg.data_dir / "media"))

    async def user(self, text: str = "选哪个", sid: str = SID) -> None:
        platform, kind, target = sid.split(":")
        await self.focus.ingest_event(InboundEvent(
            event_kind="message", session_id=sid, platform=platform, chat_type=kind, target_id=target,
            display_name="测试", account_id="123", platform_msg_id=str(time.time_ns()), sender_id="101",
            sender_name="友", sender_card="", is_self=False, is_at_bot=False, reply_to_msg_id="",
            plain_text=text, pure_text=text, segments=[{"type": "text", "data": {"text": text}}],
            timestamp=time.time(), received_at=time.time(),
        ))

    async def call(self, name: str, **args: Any) -> dict[str, Any]:
        out = await self.proto.call_tool(grant=self.grant, name=name, arguments=args, cancel_event=asyncio.Event())
        assert isinstance(out[0], types.TextContent)
        return json.loads(out[0].text)

    async def poll(self, sid: str = SID, epoch: int = 11) -> dict[str, Any]:
        return await self.call("wait_events", session_id=sid, session_epoch=epoch,
                               timeout_seconds=1, compact_wait_result=True)

    async def reply(self, batch: dict[str, Any], *texts: str, **kwargs: Any) -> dict[str, Any]:
        return await self.call("execute_reply", batch_id=batch["batch_id"], session_id=batch["sessions"][0]["session_id"],
                               bubbles=list(texts), a_reply_style="正常回复", **kwargs)


@pytest.fixture
async def chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c = Chat(tmp_path, monkeypatch)
    await c.cfg.update({
        "reply_timing": {"private_debounce_mode": "off", "group_debounce_mode": "off", "group_dynamic_gate_enabled": False},
        "post_process": {"typing_speed": 0, "splitter_enable": False},
    })
    try:
        yield c
    finally:
        c.flush.set()
        await c.proto.close()
        c.db.engine.dispose()


async def test_continue_has_own_turn_and_stops(chat: Chat) -> None:
    await chat.user()
    batch = await chat.poll()
    for depth in range(1, 4):
        assert (await chat.reply(batch, f"回复{depth}", continue_chat=True))["ok"]
        next_turn = await chat.poll()
        assert next_turn["status"] == "events"
        assert next_turn["batch_id"] != batch["batch_id"]
        assert next_turn["continue_chat"]["depth"] == depth
        assert next_turn["sessions"][0]["events"] == []
        batch = next_turn
    assert (await chat.reply(batch, "第四条", continue_chat=True))["ok"]
    assert (await chat.poll())["status"] == "idle"
    assert chat.sent == ["回复1", "回复2", "回复3", "第四条"]


async def test_interests_recall(chat: Chat) -> None:
    await chat.user()
    assert (await chat.reply(await chat.poll(), "选一", interest="想看浮岛的游戏画面"))["ok"]
    await chat.user("昨天下雨")
    unrelated = await chat.poll()
    assert "想看浮岛" not in str(unrelated)
    await chat.reply(unrelated, "嗯")
    await chat.user("浮岛做好了")
    active = await chat.poll()
    assert active["sessions"][0]["bot_interests"][0]["text"] == "想看浮岛的游戏画面"


@pytest.mark.parametrize("backend", ["agy", "codex"])
async def test_worker_reenters_without_user(chat: Chat, backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive the production listener to silence, replacing only RPC and provider I/O."""
    prompts: list[str] = []
    finished = asyncio.Event()
    live = False

    class LocalClient(McpBridgeClient):
        async def __aenter__(self):
            return self

        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None):
            return await chat.call(name, **(arguments or {})), []

    client = LocalClient(url="local", token="test")
    worker = ChannelWorker(
        session_id=SID,
        config=BridgeConfig(mcp_url="local", mcp_token="test", backend=backend, data_dir=chat.cfg.data_dir,
                            workspace_root=chat.cfg.data_dir / "workspaces"),
        client_factory=lambda: client,
    )

    async def turn(message: str, **kw: Any) -> AgyTurnResult:
        nonlocal live
        live = True
        prompts.append(message)
        batch_id = kw["expected_batch_id"]
        if len(prompts) < 3:
            out = await chat.call("execute_reply", batch_id=batch_id, session_id=SID, continue_chat=True,
                                  bubbles=["选一" if len(prompts) == 1 else "这游戏你做的？"])
        else:
            out = await chat.call("plan_reply", batch_id=batch_id, session_id=SID,
                                  action="silence", wait_after_action=False)
            finished.set()
        return AgyTurnResult(status="SUCCESS", settled_batch=out["ok"])

    monkeypatch.setattr(worker._agy, "send_turn", turn)
    monkeypatch.setattr(type(worker._agy), "is_running", property(lambda self: live))
    await chat.user()
    task = asyncio.create_task(worker.run_forever())
    try:
        await asyncio.wait_for(finished.wait(), 5)
        assert len(prompts) == 3
        assert "我也有自己想聊的东西" in prompts[0] and "continue_chat:true" in prompts[0]
        assert "interest_id" in prompts[0]
        assert "选哪个" in prompts[0]
        for text in prompts[1:]:
            assert "没有新用户消息" in text and "选哪个" not in text and "我也有自己想聊的东西" not in text
        assert chat.sent == ["选一", "这游戏你做的？"]
        assert (await chat.poll(epoch=worker.session_epoch))["status"] == "idle"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("fail", [False, True])
async def test_paced_delivery(chat: Chat, fail: bool) -> None:
    await chat.cfg.update({"post_process": {"typing_speed": 0.05, "async_bubble_pacer_enabled": True}})
    await chat.user()
    if fail:
        chat.fail = "等我"
    out = await chat.reply(await chat.poll(), "第一条", "等我", continue_chat=True, interest="想看浮岛游戏")
    assert out["send_receipt"]["queued_remaining"] == 1
    await asyncio.wait_for(chat.hold.wait(), 3)
    pending = asyncio.create_task(chat.poll())
    await asyncio.sleep(0.1)
    assert not pending.done() and chat.sent == ["第一条"]
    chat.flush.set()
    result = await pending
    if fail:
        assert result["status"] == "idle"
        await chat.user("浮岛游戏")
        assert "bot_interests" not in str(await chat.poll())
    else:
        assert result["continue_chat"]["depth"] == 1
        assert chat.sent == ["第一条", "等我"]


async def test_interrupt_during_pacing(chat: Chat) -> None:
    await chat.cfg.update({"post_process": {"typing_speed": 3, "async_bubble_pacer_enabled": True}})
    await chat.user()
    await chat.reply(await chat.poll(), "第一条", "第二条", continue_chat=True)
    await chat.user("等一下")
    newer = await chat.poll()
    assert "等一下" in str(newer) and "continue_chat" not in newer
    await chat.reply(newer, "好")
    assert (await chat.poll())["status"] == "idle"
    assert chat.sent == ["第一条", "好"]


@pytest.mark.parametrize("thinking", [False, True])
async def test_user_takes_priority(chat: Chat, thinking: bool) -> None:
    await chat.user()
    await chat.reply(await chat.poll(), "选一", continue_chat=True)
    active = await chat.poll() if thinking else None
    await chat.user("改主意了")
    if active:
        out = await chat.reply(active, "别发出去", continue_chat=True)
        assert out["already_settled"] and not out["ok"]
    current = await chat.poll()
    assert "改主意了" in str(current) and "continue_chat" not in current
    assert chat.sent == ["选一"]


async def test_rotation_and_clear(chat: Chat) -> None:
    await chat.user()
    batch = await chat.poll()
    await chat.reply(batch, "行", continue_chat=True, interest="想看浮岛游戏")
    assert (await chat.poll(epoch=22))["status"] == "idle"
    await chat.user("换个话题")
    await chat.reply(await chat.poll(epoch=22), "好", continue_chat=True)
    await chat.focus.insert_clear_context_marker(SID)
    assert (await chat.poll(epoch=22))["clear_context_triggered"]
    await chat.user("浮岛游戏")
    latest = await chat.poll(epoch=23)
    assert latest["status"] == "events" and "bot_interests" not in str(latest)
    assert "continue_chat" not in latest


async def test_group_opt_in_only(chat: Chat) -> None:
    await chat.user(sid=GROUP)
    batch = await chat.poll(GROUP)
    assert "group_continue_chat" not in str(batch)
    await chat.reply(batch, "选一", continue_chat=True, interest="别记住")
    assert (await chat.poll(GROUP))["status"] == "idle"
    await chat.cfg.update({"reply_timing": {"group_continue_chat": True}})
    await chat.user(sid=GROUP)
    batch = await chat.poll(GROUP)
    assert batch["sessions"][0]["group_continue_chat"]
    await chat.reply(batch, "选二", continue_chat=True)
    assert (await chat.poll(GROUP))["continue_chat"]["depth"] == 1


async def test_voice_continuation(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    await chat.cfg.update({"voice": {"tts": {"enabled": True, "cooldown_seconds": 0}}})

    async def synth(text: str, **kw: Any) -> TtsSynthesisResult:
        return TtsSynthesisResult(audio_bytes=b"test", mime_type="audio/wav", model="gpt-sovits-local",
                                  voice="sample_a", ref_id=kw["ref_id"], text=text, style="",
                                  duration_seconds=0.5, sample_rate=48000, latency_ms=3)

    monkeypatch.setattr(chat.tts, "synthesize", synth)
    tools = {t.name: t.inputSchema["properties"] for t in chat.proto.tool_definitions(chat.grant)}
    for name in ("execute_reply", "send_voice"):
        assert {"continue_chat", "interest", "interest_id"} <= tools[name].keys()
    await chat.user()
    batch = await chat.poll()
    out = await chat.call("send_voice", session_id=SID, batch_id=batch["batch_id"],
                          clips=[{"text": "我选一", "tone": "plain"}, {"text": "画面好看", "tone": "plain"}],
                          continue_chat=True)
    assert out["ok"] and out["batch_settled"]
    followup = await chat.poll()
    assert chat.sent == ["我选一", "画面好看"]
    assert followup["continue_chat"]["depth"] == 1
    await chat.reply(followup, "做完了吗")
    assert (await chat.poll())["status"] == "idle"


async def test_interest_lifecycle_is_private_and_durable(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.mcp_gateway import interests

    await chat.user()
    await chat.reply(await chat.poll(), "这张", interest="想看浮岛的游戏", continue_chat=True)
    followup = await chat.poll()
    ref = followup["sessions"][0]["bot_interests"][0]
    assert ref["text"] == "想看浮岛的游戏"
    await chat.reply(followup, "浮岛这作能玩了吗", interest_id=ref["id"], interest="想看浮岛实际试玩")
    await chat.proto.close()
    chat.proto = chat.service()
    await chat.user("浮岛能玩了")
    immediate = await chat.poll(epoch=42)
    assert "bot_interests" not in str(immediate)
    await chat.reply(immediate, "好耶")
    # Advance only the interest clock, never the host's batch lease or message time.
    now = time.time()
    monkeypatch.setattr(interests, "time", type("Clock", (), {"time": staticmethod(lambda: now + 4*86400)}))
    other = "qq:private:202"
    await chat.user("浮岛", sid=other)
    unrelated = await chat.poll(other)
    assert "bot_interests" not in str(unrelated)
    await chat.reply(unrelated, "好", interest_id=ref["id"], interest="")
    await chat.user("浮岛")
    active = await chat.poll(epoch=42)
    assert active["sessions"][0]["bot_interests"] == [{"id": ref["id"], "text": "想看浮岛实际试玩"}]
    await chat.reply(active, "看过了", interest_id=ref["id"], interest="")
    now += 4*86400
    await chat.user("浮岛")
    assert "bot_interests" not in str(await chat.poll(epoch=42))


async def test_idle_interest_and_expiry(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.mcp_gateway import interests

    await chat.user()
    await chat.reply(await chat.poll(), "我选一", interest="惦记浮岛")
    ok, _ = await chat.focus.enqueue_proactive_wakeup(
        session_id=SID, session_name="测试", trigger_id="idle1", text="过了一段时间", intent="闲聊"
    )
    assert ok
    idle = await chat.poll()
    assert idle["sessions"][0]["bot_interests"][0]["text"] == "惦记浮岛"
    await chat.reply(idle, "在吗", interest="想看看飞船")
    now = time.time()
    monkeypatch.setattr(interests, "time", type("Clock", (), {"time": staticmethod(lambda: now + 15*86400)}))
    await chat.user("飞船和浮岛")
    expired = await chat.poll()
    assert "bot_interests" not in str(expired)


async def test_failed_send_and_idempotent_retry(chat: Chat) -> None:
    await chat.user()
    batch = await chat.poll()
    chat.fail = "失败"
    assert not (await chat.reply(batch, "失败", continue_chat=True, interest="想看浮岛"))["ok"]
    # Existing transport retries keep the unacknowledged user input available.
    retry = await chat.poll()
    assert retry["status"] == "events" and "continue_chat" not in retry
    assert retry["sessions"][0]["events"] == batch["sessions"][0]["events"]
    await chat.call("plan_reply", action="silence", batch_id=retry["batch_id"], wait_after_action=False)
    assert (await chat.poll())["status"] == "idle"
    await chat.user("浮岛")
    batch = await chat.poll()
    assert "bot_interests" not in str(batch)
    await chat.reply(batch, "选一", continue_chat=True)
    again = await chat.reply(batch, "选一", continue_chat=True)
    assert again["send_receipt"]["replayed"]
    await chat.reply(await chat.poll(), "再说一句")
    assert chat.sent == ["选一", "再说一句"]
    assert (await chat.poll())["status"] == "idle"


async def test_lost_context_never_starts_a_new_session(chat: Chat) -> None:
    await chat.user()
    await chat.reply(await chat.poll(), "好", continue_chat=True)
    followup = await chat.poll()
    worker = ChannelWorker(session_id=SID, config=BridgeConfig(
        mcp_url="local", mcp_token="test", data_dir=chat.cfg.data_dir, workspace_root=chat.cfg.data_dir,
    ))

    class Client:
        async def call_tool(self, name: str, args: dict[str, Any]):
            assert name == "plan_reply" and args["action"] == "silence"
            assert (await chat.call(name, **args))["ok"]

    await worker.handle_wait_result(Client(), followup, [])
    rt = chat.focus.get_runtime(chat.grant.focus_group_id)
    assert rt and rt.is_batch_settled(followup["batch_id"])
    assert not worker._agy.is_running and worker.turns_total == 0
    assert chat.sent == ["好"]


async def test_session_and_grant_boundaries(chat: Chat) -> None:
    await chat.user("浮岛")
    await chat.reply(await chat.poll(), "好", continue_chat=True, interest="看看浮岛")
    other, _ = GrantManager(chat.db).create_grant_sync(name="other")
    original = chat.grant
    chat.grant = other
    assert (await chat.poll())["status"] == "idle"
    chat.grant = original
    assert (await chat.poll())["continue_chat"]["depth"] == 1
    chat.focus.register_session_domain_resolver(lambda _: "example_rp")
    await chat.user("浮岛")
    batch = await chat.poll()
    assert "bot_interests" not in str(batch)
    await chat.reply(batch, "好的", continue_chat=True, interest="看看浮岛")
    assert (await chat.poll())["status"] == "idle"


def _turn_server(chat: Chat):
    from maibot_mcp.mcp_gateway.server import McpHttpServer
    return McpHttpServer(config_manager=chat.cfg, grants=GrantManager(chat.db), protocol_service=chat.proto)


async def test_cancel_one_batch_retains_receipts_and_other_channels(chat: Chat) -> None:
    server = _turn_server(chat)
    await chat.cfg.update({"post_process": {"typing_speed": 0.2, "async_bubble_pacer_enabled": True}})
    await chat.user()
    first = await chat.poll()
    await chat.user("另一个话题", GROUP)
    other = await chat.poll(GROUP)
    sent = await chat.reply(first, "第一条", "第二条不会发", continue_chat=True)
    assert sent["send_receipt"]["queued_remaining"] == 1
    assert chat.sent == ["第一条"]
    assert not await server.cancel_bridge_turn(GROUP, first["batch_id"])
    assert await server.cancel_bridge_turn(SID, first["batch_id"])
    assert await server.cancel_bridge_turn(SID, first["batch_id"])
    assert (await chat.reply(other, "这里照常"))["ok"]
    repeated = await chat.reply(first, "再发一次")
    assert repeated["cancelled"] is True and not repeated["ok"]
    await chat.user("新一轮")
    new = await chat.poll()
    assert "新一轮" in str(new) and "continue_chat" not in new
    assert (await chat.reply(new, "继续"))["ok"]
    assert (await chat.poll())["status"] == "idle"
    assert chat.sent == ["第一条", "这里照常", "继续"]


async def test_cancel_while_voice_synthesizing_and_reject_stale_plan(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    server = _turn_server(chat)
    await chat.cfg.update({"voice": {"tts": {"enabled": True, "cooldown_seconds": 0}}})
    started = asyncio.Event()
    finish = asyncio.Event()

    async def synth(text: str, **kw: Any) -> TtsSynthesisResult:
        started.set()
        await finish.wait()
        return TtsSynthesisResult(audio_bytes=b"test", mime_type="audio/wav", model="gpt-sovits-local",
                                  voice="demo", ref_id=kw["ref_id"], text=text, style="",
                                  duration_seconds=0.5, sample_rate=48000, latency_ms=3)

    monkeypatch.setattr(chat.tts, "synthesize", synth)
    await chat.user()
    bid = (await chat.poll())["batch_id"]
    plan = await chat.call("plan_reply", session_id=SID, action="reply", batch_id=bid)
    pending = asyncio.create_task(chat.call(
        "send_voice", session_id=SID, batch_id=bid, clips=[{"text": "暂停", "tone": "plain"}]
    ))
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert await server.cancel_bridge_turn(SID, bid)
    finally:
        finish.set()
        result = await pending
    assert not result["ok"] and not chat.sent
    stale = await chat.call("send_and_wait", plan_id=plan["plan_id"], idempotency_key="try-old", bubbles=["旧计划"], wait_timeout_seconds=1)
    assert stale["cancelled"] and not chat.sent
    await chat.user("下一条")
    next_batch = await chat.poll()
    assert [e["text"] for e in next_batch["sessions"][0]["events"]] == ["下一条"]
    assert (await chat.reply(next_batch, "已恢复"))["ok"]
    assert chat.sent == ["已恢复"]


async def test_read_only_budget_is_local_to_batch_and_successes(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    await chat.user()
    first = await chat.poll()
    calls: list[tuple[str, int]] = []

    class Search:
        async def search_memory(self, query: str, **kw: Any) -> dict[str, Any]:
            calls.append((query.strip(), kw["limit"]))
            await asyncio.sleep(0)
            if len(calls) == 1:
                return {"ok": False, "error": "暂时不可用"}
            return {"ok": True, "hits": [{"text": "一次真实结果" * 100}]}

    with monkeypatch.context() as patch:
        patch.setattr(chat.proto, "_memory", Search())
        args = {"session_id": SID, "batch_id": first["batch_id"], "query": "  晚饭 ", "limit": 4}
        assert not (await chat.call("search_memory", **args))["ok"]
        results = await asyncio.gather(*[chat.call("search_memory", **args) for _ in range(4)])
        assert len(calls) == 3
        assert sum("hits" in r for r in results) == 2
        assert sum(r.get("reuse_previous") is True for r in results) == 2
        compact = await chat.call("search_memory", limit=4, query="晚饭", session_id=SID, batch_id=first["batch_id"])
        assert compact["reuse_previous"] and len(json.dumps(compact)) < len(json.dumps(results[0]))
        assert len(calls) == 3
        assert "hits" in await chat.call("search_memory", **{**args, "limit": 8})
        assert "hits" in await chat.call("search_memory", **{**args, "query": "午饭"})
        assert len(calls) == 5
        for _ in range(3):
            result = await chat.call("get_recent_messages", session_id=SID, batch_id=first["batch_id"])
            assert "reuse_previous" not in result
    assert (await chat.reply(first, "回第一轮"))["ok"]
    await chat.user("新一轮")
    args["batch_id"] = (await chat.poll())["batch_id"]
    monkeypatch.setattr(chat.proto, "_memory", Search())
    assert "hits" in await chat.call("search_memory", **args)
    assert len(calls) == 6
