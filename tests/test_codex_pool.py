"""Isolated Codex OAuth profiles, background worker and WebUI contract."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from maibot_mcp.bridge import codex_process as cp
from maibot_mcp.core.models import ChatSessionRecord, MessageRecord
from maibot_mcp.main import AppRuntime
from maibot_mcp.memory import host_ports as ports
from maibot_mcp.onebot.models import InboundEvent, InboundImage


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "desktop"))
    script = tmp_path / "fake.py"
    script.write_text(
        r"""
from pathlib import Path
import sys,os,json
home=Path.cwd()
assert home == Path(os.environ["CODEX_HOME"]) and home.name.startswith("learning-")
def output(**kw):print(json.dumps(kw),flush=True)
if sys.argv[1]=="login":
    if Path("hold-login").exists():
        import time
        Path("waiting").touch()
        time.sleep(60)
    Path("login").write_text(home.name)
    sys.exit()
for line in sys.stdin:
    msg=json.loads(line)
    m=msg["method"]
    if m=="initialized":continue
    p=msg["params"]
    ret={}
    if m=="account/read" and (Path("offline").exists() or Path("routing").exists()):
        output(id=msg["id"],error=dict(code=-32000,message="workspace routing discovery timed out"))
        continue
    if m=="account/rateLimits/read":
        if Path("pause").exists():
            Path("checking").touch()
            continue
        if Path("offline").exists():
            output(id=msg["id"],error=dict(code=-32000,message="request timed out after 401 ms"))
            continue
        if Path("routing").exists() or Path("revoked").exists():
            message="codex account authentication required to read rate limits" if Path("routing").exists() else "token_revoked"
            output(id=msg["id"],error=dict(code=-32000,message=message+" private@example.org"))
            continue
    if m=="account/read":
        who=Path("login").read_text() if Path("login").exists() else ""
        ret={"account":dict(type="chatgpt",email=who+"@test.invalid",planType="team") if who else None}
    elif m=="account/logout":
        Path("login").unlink(missing_ok=True)
    elif m=="model/list":
        ret={"data":[dict(model="test-model",displayName="Model",isDefault=True,inputModalities=["text","image"])]}
    elif m=="account/rateLimits/read":
        ret={"rateLimits":{"primary":{"usedPercent":100 if Path("empty").exists() else 27,"windowDurationMins":300,"resetsAt":2100000000}}}
    elif m=="thread/start":
        Path("rules").write_text(p["baseInstructions"],encoding="utf8")
        assert p["ephemeral"] and p["model"]=="test-model" and p["environments"]==[]
        assert p["config"]["mcp_servers"]=={} and not p.get("dynamicTools")
        assert not p["config"]["features"]["shell_tool"] and p["config"]["web_search"]=="disabled"
        ret={"thread":{"id":"private"}}
    elif m=="turn/start":
        with open("turns","a") as f:f.write(json.dumps(p)+"\n")
        output(id=msg["id"],result={"turn":{"id":"one"}})
        if Path("hang").exists(): continue
        if Path("revoked").exists():
            output(method="turn/completed",params=dict(threadId="private",turn=dict(id="one",status="failed",
                error=dict(codexErrorInfo="unauthorized",message="Your refresh token was revoked"))))
            continue
        if Path("limit").exists():
            output(method="turn/completed",params=dict(threadId="private",turn=dict(id="one",status="failed",error=dict(codexErrorInfo="usageLimitExceeded"))))
            continue
        if Path("blocked").exists():
            output(method="turn/completed",params=dict(threadId="private",turn=dict(id="one",status="failed",error=dict(codexErrorInfo="cyberPolicy"))))
            continue
        text=json.dumps(dict(candidates=[dict(title="原话",description="小雨",evidence="小雨")]))
        if any("长期记忆摘要" in v.get("text","") for v in p["input"]):
            assert any('"summary"' in v.get("text","") and '"relations"' in v.get("text","") for v in p["input"])
            text=json.dumps(dict(summary="小雨连续提交了三条测试摘要，最后一条是测试摘要2。",relations=[]))
        if any(v["type"]=="image" for v in p["input"]):
            assert any(v.get("url","").startswith("data:image/") for v in p["input"])
            text="一颗蓝色星星"
        output(method="item/completed",params=dict(threadId="private",turnId="one",item=dict(type="agentMessage",phase="final_answer",text=text)))
        output(method="turn/completed",params=dict(threadId="private",turn=dict(id="one",status="completed")))
        continue
    output(id=msg["id"],result=ret)
""",
        encoding="utf8",
    )
    monkeypatch.setattr(cp, "codex_command", lambda: [sys.executable, "-X", "utf8", "-u", str(script)])
    front = Path(cp.codex_env()["CODEX_HOME"])
    (front / "login").write_text("foreground")
    return front


URL = "/api/bridge/codex-pool"


@pytest.mark.parametrize("reason", ["routing", "revoked", "turn"])
async def test_revoked_pool_slot_persists_disabled(tmp_path: Path, cli: Path, reason: str) -> None:
    from maibot_mcp.learning.codex_pool import CodexPool, PoolUnavailable

    rt = AppRuntime(tmp_path / "bot")
    pool = rt.learning_service.codex_pool
    try:
        slot = (await pool.manage("add"))["accounts"][0]["id"]
        await pool.manage("configure", slot=slot, enabled=True)
        await pool.manage("mode", mode="only")
        home = cli.parent / ("learning-" + slot)
        assert pool.snapshot()["accounts"][0]["windows"][0]["remaining"] == 73
        (home / "offline").touch()
        temp = (await pool.manage("refresh", slot=slot))["accounts"][0]
        assert temp["enabled"] and temp["windows"] and temp["message"]
        (home / "offline").unlink()
        flag = home / ("revoked" if reason == "turn" else reason)
        flag.touch()
        if reason == "turn":
            with pytest.raises(PoolUnavailable):
                await pool.chat_completion("memory", [{"role": "user", "content": "one"}])
        else:
            await pool.manage("refresh", slot=slot)
        for snapshot in (pool.snapshot(), CodexPool(rt.config_manager).snapshot()):
            rec = snapshot["accounts"][0]
            assert rec["state"] == "signed_out" and rec["auth_invalid"] and not rec["enabled"]
            assert not rec["busy"] and not rec["checked"] and not rec["windows"] and not rec["cooldown_until"]
            assert "授权" in rec["message"] and "private@example.org" not in str(snapshot)
        with pytest.raises(ValueError):
            await pool.manage("configure", slot=slot, enabled=True)
        flag.unlink()
        recovered = (await pool.manage("login", slot=slot))["accounts"][0]
        assert recovered["state"] == "signed_in" and not recovered["auth_invalid"] and not recovered["enabled"]
        await pool.manage("configure", slot=slot, enabled=True)
        assert await pool.chat_completion("memory", [{"role": "user", "content": "next"}])
    finally:
        rt.db.close()


async def test_idle_pool_checks_expiry_and_stops_cleanly(tmp_path: Path, cli: Path) -> None:
    rt = AppRuntime(tmp_path / "bot")
    worker = rt.learning_service
    pool = worker.codex_pool
    try:
        slot = (await pool.manage("add"))["accounts"][0]["id"]
        home = cli.parent / ("learning-" + slot)
        await pool.manage("mode", mode="prefer")
        await pool.manage("configure", slot=slot, enabled=True)
        (home / "revoked").touch()
        pool.state.accounts[0].checked = 1
        await worker.start()
        async with asyncio.timeout(5):
            while pool.state.accounts[0].enabled:
                await asyncio.sleep(0.03)
        await worker.stop()
        assert pool.state.accounts[0].state == "signed_out" and not (home / "turns").exists()
        (home / "revoked").unlink()
        await pool.manage("login", slot=slot)
        await pool.manage("configure", slot=slot, enabled=True)
        pool.state.accounts[0].checked = 1
        (home / "pause").touch()
        await worker.start()
        async with asyncio.timeout(5):
            while not (home / "checking").exists():
                await asyncio.sleep(0.03)
        await asyncio.wait_for(worker.stop(), 4)
        assert not pool.snapshot()["accounts"][0]["busy"] and pool.state.accounts[0].enabled
    finally:
        await worker.stop()
        rt.db.close()


async def test_pool_activity_independent_controls(tmp_path: Path, cli: Path) -> None:
    rt = AppRuntime(tmp_path / "bot")
    pool = rt.learning_service.codex_pool
    worker = rt.learning_service
    tasks: list[asyncio.Task] = []
    try:
        await rt.config_manager.update({"learning": {"enabled": True, "llm_executor": "api"}})
        first, second = [(await pool.manage("add"))["accounts"][-1]["id"] for _ in range(2)]
        await pool.manage("mode", mode="only")
        await pool.manage("configure", slot=first, enabled=True)
        home = cli.parent / ("learning-" + first)
        (home / "hang").touch()
        await worker.submit_text_learning_job(kind="expression", text="这是私密内容", mode="queue")
        task = asyncio.create_task(worker.run_api_worker_once(limit=1))
        tasks.append(task)
        async with asyncio.timeout(10):
            while not (home / "turns").exists():
                await asyncio.sleep(0.03)
        busy = pool.snapshot()["accounts"][0]
        assert busy["activity"] == "text_learn" and busy["busy_since"] > 0 and "私密" not in str(busy)
        await pool.manage("configure", slot=first, enabled=False)
        assert not task.done() and not pool.snapshot()["accounts"][0]["enabled"]
        with pytest.raises(ValueError):
            await pool.manage("remove", slot=first)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not pool.snapshot()["accounts"][0]["busy"]
        (home / "hang").unlink()
        (home / "pause").touch()
        refresh = asyncio.create_task(pool.manage("refresh", slot=first))
        tasks.append(refresh)
        async with asyncio.timeout(10):
            while not (home / "checking").exists():
                await asyncio.sleep(0.03)
        assert pool.snapshot()["accounts"][0]["activity"] == "refresh"
        await pool.manage("mode", mode="prefer")
        await pool.manage("configure", slot=second, enabled=True)
        await pool.manage("cancel", slot=first)
        await asyncio.wait_for(refresh, 5)
        snapshot = pool.snapshot()
        assert snapshot["mode"] == "prefer" and snapshot["accounts"][1]["enabled"]
        assert not snapshot["accounts"][0]["busy"] and not snapshot["accounts"][0]["enabled"]
        assert not (cli / "turns").exists()
    finally:
        for item in tasks:
            item.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        rt.db.close()


async def test_memory_direct_pool_routing(tmp_path: Path, cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = AppRuntime(tmp_path / "bot")
    pool = rt.learning_service.codex_pool
    api = AsyncMock(return_value="API")
    agy = AsyncMock(return_value="AGY")
    monkeypatch.setattr(rt.llm_client, "chat_completion", api)
    monkeypatch.setattr(rt.quota_fallback, "run_text_turn", agy)
    model = {"provider": "local", "model": "test"}
    try:
        await rt.config_manager.update({
            "models": {
                "providers": [{"name": "local", "base_url": "http://127.0.0.1:1/v1"}],
                "memory": model, "fast_model": model,
            },
            "learning": {"enabled": False, "api_quota_fallback_to_agy": True},
        })
        await rt.memory_service.start()
        slot = (await pool.manage("add"))["accounts"][0]["id"]
        home = cli.parent / ("learning-" + slot)
        await pool.manage("configure", slot=slot, enabled=True, model="test-model")
        await pool.manage("mode", mode="prefer")
        client = ports.LLMServiceClient(task_name="memory")
        options = ports.LLMGenerationOptions(response_format={"type": "json_object"})
        result = await client.generate_response(prompt="历史记忆", options=options)
        assert result.success and result.model_name == "codex-pool"
        assert json.loads(result.response)["candidates"][0]["title"] == "原话"
        assert json.loads((home / "turns").read_text())["input"][0]["text"] == "历史记忆"
        assert "json_object" in (home / "rules").read_text(encoding="utf8")
        api.assert_not_awaited()
        (home / "blocked").touch()
        assert not (await client.generate_response(prompt="拒绝")).success
        (home / "blocked").unlink()
        (home / "hang").touch()
        pending = asyncio.create_task(client.generate_response(prompt="中断"))
        async with asyncio.timeout(12):
            while len((home / "turns").read_text().splitlines()) < 3:
                await asyncio.sleep(0.03)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        (home / "hang").unlink()
        assert (await client.generate_response(prompt="恢复")).success
        api.assert_not_awaited()
        await pool.manage("configure", slot=slot, enabled=False)
        await pool.manage("mode", mode="only")
        assert not (await client.generate_response(prompt="无可用账号")).success
        api.assert_not_awaited()
        agy.assert_not_awaited()
        await pool.manage("mode", mode="prefer")
        assert (await client.generate_response(prompt="回退", options=options)).response == "API"
        assert api.await_args and api.await_args.kwargs["response_format"] == options.response_format
        await pool.manage("configure", slot=slot, enabled=True)
        fast = await ports.llm_service.generate(ports.LLMServiceRequest(task_name="utils", prompt="快速"))
        assert fast.response == "API" and api.await_args.args[0] == "fast_model"
        await pool.manage("mode", mode="off")
        assert (await client.generate_response(prompt="关闭")).response == "API"
        assert api.await_count == 3 and not (cli / "turns").exists()
        agy.assert_not_awaited()
    finally:
        await rt.memory_service.stop()
        ports.unbind_host_ports()
        await rt.llm_client.close()
        rt.db.close()


def _image_event(img: Path, mid: str) -> InboundEvent:
    return InboundEvent(
        event_kind="message", session_id="qq:private:123", platform="qq", chat_type="private", target_id="123",
        display_name="小雨", account_id="4", platform_msg_id=mid, sender_id="123", sender_name="小雨",
        sender_card="", is_self=False, is_at_bot=False, reply_to_msg_id="", plain_text="",
        images=[InboundImage(index=0, local_path=str(img))],
    )


async def test_memory_vlm_pool_before_cooldown(tmp_path: Path, cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = AppRuntime(tmp_path / "bot")
    memory = rt.memory_service
    pool = rt.learning_service.codex_pool
    vlm = AsyncMock(return_value="原有识图")
    monkeypatch.setattr(rt.llm_client, "describe_image", vlm)

    async def caption(color: str) -> str:
        img = tmp_path / f"{color}.png"
        Image.new("RGB", (40, 40), color).save(img)
        event = _image_event(img, color)
        await memory.on_inbound_event(event)
        await asyncio.wait_for(memory._image_queue.join(), 15)
        assert event.images[0].sha256
        return memory.get_cached_image_caption(event.images[0].sha256, session_id=event.session_id)

    try:
        await rt.config_manager.update({
            "models": {
                "providers": [{"name": "local", "base_url": "http://127.0.0.1:1/v1"}],
                "vlm": {"provider": "local", "model": "test"},
            },
            "memory": {"llm_executor": "api"},
            "learning": {"enabled": True, "llm_executor": "api", "api_quota_fallback_to_agy": True},
        })
        await memory.start()
        slot = (await pool.manage("add"))["accounts"][0]["id"]
        await pool.manage("configure", slot=slot, enabled=True, model="test-model")
        await pool.manage("mode", mode="prefer")
        key = rt.quota_fallback.resolve_provider_key("vlm", rt.llm_client)
        rt.quota_fallback.arm_cooldown(key, RuntimeError("429"))
        assert await caption("blue") == "一颗蓝色星星"
        assert rt.quota_fallback.is_task_in_cooldown("vlm", rt.llm_client)
        rt.quota_fallback.reset()
        await pool.manage("mode", mode="only")
        await pool.manage("configure", slot=slot, enabled=False)
        assert await caption("red") == ""
        vlm.assert_not_awaited()
        await pool.manage("mode", mode="prefer")
        assert await caption("green") == "原有识图"
        vlm.assert_awaited_once()
        await pool.manage("configure", slot=slot, enabled=True)
        await pool.manage("mode", mode="off")
        assert await caption("purple") == "原有识图"
        assert vlm.await_count == 2
        assert not (cli / "turns").exists()
    finally:
        await memory.stop()
        ports.unbind_host_ports()
        await rt.image_pipeline.close()
        await rt.llm_client.close()
        rt.db.close()


@pytest.mark.parametrize("executor", ["api", "hybrid"])
async def test_memory_pool_without_proxy(
    tmp_path: Path, cli: Path, monkeypatch: pytest.MonkeyPatch, executor: str
) -> None:
    rt = AppRuntime(tmp_path / "bot")
    memory = rt.memory_service
    pool = rt.learning_service.codex_pool
    api, vlm, agy = AsyncMock(return_value="API"), AsyncMock(return_value="VLM"), AsyncMock(return_value="AGY")
    monkeypatch.setattr(rt.llm_client, "chat_completion", api)
    monkeypatch.setattr(rt.llm_client, "describe_image", vlm)
    monkeypatch.setattr(rt.quota_fallback, "run_text_turn", agy)
    sid = "qq:private:123"
    try:
        await rt.config_manager.update({
            "memory": {"llm_executor": executor, "ingest_message_threshold": 3},
            "learning": {"enabled": True, "llm_executor": "api", "api_quota_fallback_to_agy": False},
        })
        await memory.start()
        assert memory.status()["state"] == "ready"
        assert "memory" not in ports.llm_service.get_available_models()
        slot = (await pool.manage("add"))["accounts"][0]["id"]
        home = cli.parent / ("learning-" + slot)
        await pool.manage("configure", slot=slot, enabled=True, model="test-model")
        await pool.manage("mode", mode="only")
        assert ports.llm_service.get_available_models()["memory"].model_list == ["codex-pool"]
        assert (await ports.llm_service.generate(ports.LLMServiceRequest(task_name="utils", prompt="记忆"))).success
        img = tmp_path / "blue.png"
        Image.new("RGB", (40, 40), "blue").save(img)
        event = _image_event(img, "321")
        await asyncio.gather(memory.on_inbound_event(event), rt.learning_service.on_inbound_event(event))
        await asyncio.wait_for(memory._image_queue.join(), 15)
        await rt.learning_service.run_api_worker_once(limit=1)
        assert memory.get_cached_image_caption(event.images[0].sha256, session_id=sid) == "一颗蓝色星星"
        assert not memory.get_cached_image_caption(event.images[0].sha256, session_id="qq:private:999")
        with rt.db.session() as session:
            session.add(ChatSessionRecord(session_id=sid, target_id="123", chat_type="private"))
            for i in range(3):
                session.add(MessageRecord(session_id=sid, sender_name="小雨", plain_text=f"测试摘要{i}"))
        assert await memory.run_summary_pass_once() == 1
        assert await memory.run_summary_pass_once() == 0
        summaries = memory.get_recent_session_summaries_sync(sid)
        assert len(summaries) == 1 and "小雨连续提交了三条测试摘要，最后一条是测试摘要2。" in summaries[0]
        assert "candidates" not in summaries[0] and '"relations"' not in summaries[0]
        turns = [json.loads(line)["input"] for line in (home / "turns").read_text().splitlines()]
        assert len(turns) == 3 and "测试摘要2" in turns[-1][0]["text"]
        assert any(part["type"] == "image" for part in turns[1])
        api.assert_not_awaited()
        vlm.assert_not_awaited()
        agy.assert_not_awaited()
        await pool.manage("mode", mode="off")
        assert "memory" not in ports.llm_service.get_available_models()
    finally:
        await memory.stop()
        ports.unbind_host_ports()
        await rt.image_pipeline.close()
        await rt.llm_client.close()
        rt.db.close()


async def test_cancel_pool_login_from_webui(tmp_path: Path, cli: Path) -> None:
    rt = AppRuntime(tmp_path / "bot")
    pool = rt.learning_service.codex_pool
    try:
        slot = (await pool.manage("add"))["accounts"][0]["id"]
        home = cli.parent / ("learning-" + slot)
        await pool.manage("configure", slot=slot, enabled=True)
        (home / "hold-login").touch()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rt.webui_app), base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + rt.webui_app.state.webui_auth.token},
        ) as web:
            login = asyncio.create_task(web.post(URL, json={"action": "login", "slot": slot}))
            try:
                async with asyncio.timeout(8):
                    while not (home / "waiting").exists():
                        await asyncio.sleep(0.03)
                r = (await web.get(URL)).json()["accounts"][0]
                assert r["activity"] == "login" and r["can_cancel"] and not r["enabled"]
                assert (await web.post(URL, json={"action": "add"})).status_code == 400
                assert (await web.post(URL, json={"action": "mode", "mode": "only"})).status_code == 200
                stopped = await web.post(URL, json={"action": "cancel", "slot": slot})
                assert stopped.status_code == 200 and not stopped.json()["accounts"][0]["busy"]
                assert (await asyncio.wait_for(login, 4)).status_code == 200
                final = (await web.get(URL)).json()["accounts"][0]
                assert final["state"] == "signed_out" and not final["enabled"] and "取消" in final["message"]
                assert (cli / "login").read_text() == "foreground"
                (home / "hold-login").unlink()
                assert (await web.post(URL, json={"action": "login", "slot": slot})).json()["accounts"][0]["state"] == "signed_in"
            finally:
                login.cancel()
                await asyncio.gather(login, return_exceptions=True)
    finally:
        rt.db.close()


async def test_pool_routes_and_worker(tmp_path: Path, cli: Path) -> None:
    rt = AppRuntime(tmp_path / "bot")
    service = rt.learning_service
    try:
        await rt.config_manager.update(
            {"learning": {"llm_executor": "api", "enabled": True, "api_quota_fallback_to_agy": True}}
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rt.webui_app), base_url="http://127.0.0.1"
        ) as web:
            assert (await web.get(URL)).status_code == 401
            assert (await web.post(URL, json={"action": "add"})).status_code == 401
            web.headers.update({"Authorization": "Bearer " + rt.webui_app.state.webui_auth.token})

            async def post(action: str, **data: object) -> dict:
                res = await web.post(URL, json=dict(action=action, **data))
                assert res.status_code == 200, res.text
                assert "@test.invalid" not in res.text and str(tmp_path) not in res.text
                return res.json()

            assert (await web.get(URL)).json()["mode"] == "off"
            assert (await web.post(URL, json=dict(action="login", slot="../profile"))).status_code in (400, 422)
            ids = []
            for _ in range(2):
                added = (await post("add"))["accounts"][-1]
                assert (
                    not added["enabled"]
                    and added["state"] == "signed_in"
                    and added["windows"][0]["remaining"] == 73
                )
                ids.append(added["id"])
                await post("configure", slot=ids[-1], model="test-model", enabled=True)
            await post("mode", mode="only")
            homes = [cli.parent / ("learning-" + sid) for sid in ids]
            for i in range(2):
                job = await service.submit_text_learning_job(kind="expression", text=f"小雨{i}", mode="queue")
                stats = await service.run_api_worker_once(limit=1)
                assert stats["completed"] == 1
                record = service.get_text_learning_job_sync(job["job_id"])
                assert (
                    record and record["status"] == "READY" and record["candidates"][0]["description"] == "小雨"
                )
            assert all(len((h / "turns").read_text().splitlines()) == 1 for h in homes)
            (homes[0] / "limit").touch()
            await service.submit_text_learning_job(kind="expression", text="小雨3", mode="queue")
            assert (await service.run_api_worker_once(limit=1))["completed"] == 1
            status = (await web.get(URL)).json()
            assert status["accounts"][0]["cooldown_until"] > 0 and status["accounts"][1]["completed"] == 2
            assert (cli / "login").read_text() == "foreground" and not (cli / "turns").exists()
            assert not rt.bridge_manager.is_running and rt.config_manager.config.bridge.backend == "agy"
            rt2 = AppRuntime(tmp_path / "bot")
            try:
                saved = rt2.learning_service.codex_pool.snapshot()
                assert saved["mode"] == "only" and saved["accounts"][0]["cooldown_until"] > 0
            finally:
                rt2.db.close()
            (homes[1] / "login").unlink()
            await service.submit_text_learning_job(kind="expression", text="小雨4", mode="queue")
            stats = await service.run_api_worker_once(limit=1)
            assert stats["transient_errors"] == 1 and not stats["failed"]
            assert (await web.get(URL)).json()["accounts"][1]["state"] == "signed_out"
            await post("login", slot=ids[1])
            await post("configure", slot=ids[1], enabled=True, model="test-model")
            assert (await service.run_api_worker_once(limit=1))["completed"] == 1
            await post("remove", slot=ids[0])
            assert not (homes[0] / "login").exists() and (homes[1] / "login").exists()
            assert (await post("mode", mode="off"))["mode"] == "off"
    finally:
        rt.db.close()


async def test_pool_image_cancel_fallback(tmp_path: Path, cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = AppRuntime(tmp_path / "bot")
    worker = rt.learning_service
    try:
        await rt.config_manager.update({"learning": {"llm_executor": "api", "enabled": True}})
        commit = AsyncMock(return_value={"ok": True})
        monkeypatch.setattr(rt.memory_service, "commit_image_caption", commit)
        pool = worker.codex_pool
        slot = (await pool.manage("add"))["accounts"][0]["id"]
        home = cli.parent / ("learning-" + slot)
        await pool.manage("configure", slot=slot, enabled=True, model="test-model")
        await pool.manage("mode", mode="prefer")
        img = tmp_path / "blue.png"
        Image.new("RGB", (40, 40), "blue").save(img)
        await worker.enqueue_image_caption_fallback(
            {"local_path": str(img), "image_sha256": "one", "session_id": "qq:private:1"}
        )
        assert (await worker.run_api_worker_once(limit=1))["completed"] == 1
        assert commit.await_args and commit.await_args.kwargs["description"] == "一颗蓝色星星"
        sent = (home / "turns").read_text()
        assert "data:image/" in sent and "blue.png" not in sent
        (home / "hang").touch()
        await worker.submit_text_learning_job(kind="expression", text="等一下", mode="queue")
        task = asyncio.create_task(worker.run_api_worker_once(limit=1))
        async with asyncio.timeout(12):
            while len((home / "turns").read_text().splitlines()) < 2:
                await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not pool.snapshot()["accounts"][0]["busy"]
        (home / "hang").unlink()
        (home / "limit").touch()
        monkeypatch.setattr(worker._llm, "is_task_configured", lambda name: True)
        api = AsyncMock(return_value='{"candidates":[]}')
        monkeypatch.setattr(worker._llm, "chat_completion", api)
        assert (await worker.run_api_worker_once(limit=1))["completed"] == 1
        assert api.await_count == 1
    finally:
        rt.db.close()


async def test_limits_duplicate_and_denial(tmp_path: Path, cli: Path) -> None:
    from maibot_mcp.learning.codex_pool import PoolUnavailable

    rt = AppRuntime(tmp_path / "bot")
    pool = rt.learning_service.codex_pool
    try:
        ids = []
        for _ in range(2):
            slot = (await pool.manage("add"))["accounts"][-1]["id"]
            ids.append(slot)
            await pool.manage("configure", slot=slot, enabled=True)
        first, second = [cli.parent / ("learning-" + sid) for sid in ids]
        await pool.manage("mode", mode="prefer")
        (second / "login").write_text((first / "login").read_text())
        duplicate = (await pool.manage("refresh", slot=ids[1]))["accounts"][1]
        assert duplicate["state"] == "duplicate" and not duplicate["enabled"]
        (first / "empty").touch()
        limited = (await pool.manage("refresh", slot=ids[0]))["accounts"][0]
        assert limited["cooldown_until"] == 2100000000
        with pytest.raises(PoolUnavailable):
            await pool.chat_completion("learner", [{"role": "user", "content": "data"}])
        assert not (first / "turns").exists()
        await pool.manage("login", slot=ids[1])
        await pool.manage("configure", slot=ids[1], enabled=True)
        (first / "empty").unlink()
        assert (await pool.manage("refresh", slot=ids[0]))["accounts"][0]["cooldown_until"] == 0
        (first / "blocked").touch()
        with pytest.raises(ValueError, match="未跨账号"):
            await pool.chat_completion("learner", [{"role": "user", "content": "data"}])
        assert not (second / "turns").exists()
        assert "@test.invalid" not in pool.path.read_text(encoding="utf8")
        assert (cli / "login").read_text() == "foreground"
    finally:
        rt.db.close()
