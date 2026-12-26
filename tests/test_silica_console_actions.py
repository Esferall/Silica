"""Authenticated console actions use the real service and a local model stub. No gateway is started."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import json

import httpx
import pytest
from sqlmodel import select

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.models import ChatSessionRecord, MessageRecord
from maibot_mcp.main import AppRuntime


async def test_simulation_has_no_dispatch_or_write_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sid, other = "qq:private:10002", "qq:group:10003"
    await ConfigManager(tmp_path).update({
        "personality": {
            "nickname": "麦叶", "chat_prompts": {sid: "记得带伞", other: "隔壁群的提示"},
            "private_chat_prompt": "私聊方式", "group_chat_prompt": "群聊方式",
        },
        "chat_overrides": {sid: {"custom_prompt": "沿用当前会话"}},
        "models": {
            "providers": [{"name": "preview", "base_url": "http://127.0.0.1:1/v1", "api_key": "test-model-key-000"}],
            "memory": {"provider": "preview", "model": "local-demo"},
        },
        "server": {"webui_auth_enabled": False},
    })
    runtime = AppRuntime(tmp_path)
    with runtime.db.session() as session:
        for item in (sid, other):
            session.add(ChatSessionRecord(session_id=item, target_id=item.split(":")[-1], chat_type=item.split(":")[1]))
        for text, options in [
            ("已清理", {}), ("/clear", {"clear_context_marker": True}),
            ("已撤回", {"recalled": True}), ("指令", {"is_command": True}),
            ("跨域", {"domain": "example_game"}), ("旁白", {"is_notify": True}),
            ("下雨了", {}), ("伞在门口", {"is_self": True}),
        ]:
            session.add(MessageRecord(session_id=sid, plain_text=text, **options))
        session.add(MessageRecord(session_id=other, plain_text="群聊私密内容"))
    prompts: list[list[dict[str, Any]]] = []

    async def respond(task_name: str, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        assert task_name == "memory"
        prompts.append(messages)
        return "拿好啦"

    async def never(**kwargs: Any) -> None:
        pytest.fail("simulation cannot send")

    monkeypatch.setattr(runtime.llm_client, "chat_completion", respond)
    monkeypatch.setattr(runtime.onebot, "send_message", never)
    url = "/api/monitor/simulate"
    request = {"session_id": sid, "message": "出门了吗", "history": [{"role": "user", "content": "模拟前文"}]}
    try:
        with runtime.db.session(auto_commit=False) as session:
            before = list(session.exec(select(MessageRecord)).all())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=runtime.webui_app),
                                     base_url="http://127.0.0.1") as client:
            assert (await client.post(url, json=request)).status_code == 401
            client.headers.update({"Authorization": "Bearer " + runtime.webui_app.state.webui_auth.token})
            assert (await client.post(url, json={**request, "session_id": "unknown"})).status_code == 404
            assert (await client.post(url, json={**request, "mode": "send"})).status_code == 422
            assert (await client.post(url, json={**request, "history": [{"role": "system", "content": "x"}]})).status_code == 422
            preview = (await client.post(url, json=request)).json()
            assert preview["ok"] and preview["context_count"] == 2 and prompts == []
            generated = (await client.post(url, json={**request, "mode": "generate"})).json()
            assert generated["reply"] == "拿好啦" and generated["model"] == "local-demo"
            assert len(prompts) == 1 and json.loads(preview["reply"]) == prompts[0]
            sent = json.dumps(prompts[0], ensure_ascii=False)
            for phrase in ("麦叶", "记得带伞", "沿用当前会话", "私聊方式", "下雨了", "伞在门口", "模拟前文", "出门了吗"):
                assert phrase in sent
            for private in ("已清理", "已撤回", "指令", "跨域", "旁白", "隔壁群的提示", "群聊私密内容", "群聊方式", "test-model-key-000"):
                assert private not in sent
            switched = (await client.post(url, json={"session_id": other, "message": "新问题"})).json()
            assert "群聊私密内容" in switched["reply"] and "伞在门口" not in switched["reply"]
            assert "模拟前文" not in switched["reply"] and "私聊方式" not in switched["reply"]
            again = (await client.post(url, json=request)).json()
            assert again == preview
            cancel = await client.post("/api/bridge/cancel", json={"session_id": sid, "attempt": 1, "batch_id": "expired"})
            assert cancel.status_code == 409
        with runtime.db.session(auto_commit=False) as session:
            assert list(session.exec(select(MessageRecord)).all()) == before
        assert not (tmp_path / "data/a-memorix/metadata/metadata.db").exists()
        assert not runtime.onebot.status()["ws_connected"]
    finally:
        await runtime.protocol.close()
        await runtime.image_pipeline.close()
        await runtime.llm_client.close()
        runtime.db.close()


async def test_adapter_endpoint_change_requires_explicit_token(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update({"onebot": {"http_token": "sample-token1", "ws_token": "sample-token2"}})
    old = cm.config.onebot
    masked = cm.to_public_dict()["onebot"]
    await cm.update({"onebot": {**masked, "http_url": "http://127.0.0.1:3000/v1"}})
    assert cm.config.onebot.http_token == old.http_token
    for key, url in (("http_url", "https://127.0.0.1:3000/"), ("ws_url", "ws://localhost:3001/")):
        for body in ({key: url}, {**masked, key: url}):
            with pytest.raises(ValueError, match="令牌"):
                await cm.update({"onebot": body})
    assert cm.config.onebot.http_token == old.http_token
    await cm.update({"onebot": {"http_url": "http://localhost:9001/", "http_token": ""}})
    assert cm.config.onebot.http_token == "" and cm.config.onebot.ws_token == old.ws_token


async def test_invalid_summary_is_reported_without_exposing_the_raw_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from maibot_mcp.memory.prompts.summary_relations import SummaryBatchError

    runtime = AppRuntime(tmp_path)
    sid = "qq:private:10402"
    try:
        await runtime.config_manager.update({"memory": {"ingest_message_threshold": 3}})
        with runtime.db.session() as session:
            session.add(ChatSessionRecord(session_id=sid, chat_type="private", target_id="10402"))
            for i in range(3):
                session.add(MessageRecord(session_id=sid, sender_name="同行人", plain_text=f"调试消息{i}"))

        async def malformed(**kwargs: Any) -> str:
            return '{"candidates":["private-response-only"]}'

        memory = runtime.memory_service
        await memory.start()
        assert memory.status()["state"] == "ready"
        pool = runtime.learning_service.codex_pool
        pool.state.mode = "only"
        monkeypatch.setattr(pool, "try_memory_call", malformed)
        with pytest.raises(SummaryBatchError):
            await memory.run_summary_pass_once()
        transport = httpx.ASGITransport(app=runtime.webui_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18780") as client:
            url = "/api/memory/summarize-now"
            assert (await client.post(url)).status_code == 401
            client.headers.update({"Authorization": "Bearer " + runtime.webui_app.state.webui_auth.token})
            response = await client.post(url)
            assert response.status_code == 502
            assert "摘要格式异常" in response.json()["detail"]
            assert "private-response-only" not in response.text and sid not in response.text
        assert not memory._load_cursors_sync()
    finally:
        await runtime.memory_service.stop()
        from maibot_mcp.memory import host_ports
        host_ports.unbind_host_ports()
        await runtime.protocol.close()
        await runtime.image_pipeline.close()
        await runtime.llm_client.close()
        runtime.db.close()
