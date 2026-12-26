"""Tests for visual model catalog config, provider fetch/direct-test APIs, and multi-vendor image embedding protocols."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

import httpx
import json
import pytest

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import ChatSessionRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.webui.app import STATIC_DIR, create_webui_app


def test_webui_react_spa_build_assets_and_fallback(tmp_path: Path) -> None:
    """Built React SPA must serve index.html on client routes while keeping /api/* 404s intact."""
    index_html = STATIC_DIR / "index.html"
    assert index_html.is_file()
    html = index_html.read_text(encoding="utf-8")
    assert "Silica" in html
    assert (STATIC_DIR / "assets").is_dir()

    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
    )
    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})
        for route in ("/", "/config/model", "/config/bot", "/chat-management", "/resource/learning", "/logs"):
            r = client.get(route)
            assert r.status_code == 200
            assert "Silica" in r.text
        r_api_missing = client.get("/api/nonexistent-endpoint")
        assert r_api_missing.status_code == 404
    finally:
        db.close()


def test_phase1_session_overrides_sharing_groups_profiles_and_provider_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    with db.session() as session:
        session.add(
            ChatSessionRecord(
                session_id="qq:group:888001",
                platform="qq",
                chat_type="group",
                target_id="888001",
                display_name="技术闲聊群",
            )
        )
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    llm_client = OpenAICompatClient(cm)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        llm_client=llm_client,
    )
    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})

        # Save personality profile + sharing group (one enabled, one disabled)
        r_cfg = client.put(
            "/api/config",
            json={
                "personality": {
                    "active_profile_id": "prof_casual",
                    "profiles": [
                        {
                            "id": "prof_casual",
                            "name": "轻松群友",
                            "personality": "活泼口语",
                            "behavior_style": "自然接话",
                            "reply_style": "简短",
                            "group_chat_prompt": "群里轻松一点",
                            "private_chat_prompt": "私聊温和一点",
                        }
                    ],
                },
                "sharing_groups": [
                    {
                        "id": "sg_tech",
                        "name": "技术相通组",
                        "enabled": True,
                        "color": "#10b981",
                        "notes": "共享技术黑话",
                        "targets": [{"platform": "qq", "chat_type": "group", "item_id": "888001"}],
                        "share_memory": True,
                        "share_expression": True,
                        "share_jargon": True,
                    },
                    {
                        "id": "sg_off",
                        "name": "已停用组",
                        "enabled": False,
                        "targets": [{"platform": "qq", "chat_type": "group", "item_id": "888001"}],
                        "share_memory": True,
                        "share_expression": True,
                        "share_jargon": True,
                    },
                ],
            },
        )
        assert r_cfg.status_code == 200
        # Disabled sharing group must not resolve into scopes
        scopes = fm.sharing.resolve_scopes("qq:group:888001", "jargon")
        assert "share:sg_tech" in scopes
        assert "share:sg_off" not in scopes

        # Per-chat settings update -> persists override & mirrors custom_prompt into chat_prompts
        r_set = client.put(
            "/api/sessions/qq:group:888001/settings",
            json={
                "paused": "on",
                "learn_expression": "off",
                "use_expression": "inherit",
                "learn_jargon": "on",
                "use_jargon": "on",
                "custom_prompt": "本群多聊代码少闲扯",
            },
        )
        assert r_set.status_code == 200
        assert cm.config.chat_overrides["qq:group:888001"].paused == "on"
        assert cm.config.personality.chat_prompts["qq:group:888001"] == "本群多聊代码少闲扯"

        r_detail = client.get("/api/sessions/qq:group:888001")
        assert r_detail.status_code == 200
        assert r_detail.json()["session"]["display_name"] == "技术闲聊群"
        assert r_detail.json()["session"]["override"]["paused"] == "on"

        # Resetting back to all inherit + empty prompt removes override key cleanly
        r_reset = client.put(
            "/api/sessions/qq:group:888001/settings",
            json={
                "paused": "inherit",
                "learn_expression": "inherit",
                "use_expression": "inherit",
                "learn_jargon": "inherit",
                "use_jargon": "inherit",
                "custom_prompt": "",
            },
        )
        assert r_reset.status_code == 200
        assert "qq:group:888001" not in cm.config.chat_overrides
        assert "qq:group:888001" not in cm.config.personality.chat_prompts

        # Reload TOML from disk cleanly (ensures no None TOML conversion error)
        reloaded = ConfigManager(tmp_path)
        assert len(reloaded.config.personality.profiles) == 1
        assert reloaded.config.sharing_groups[0].color == "#10b981"

        # Provider connection test endpoint & tasks listing endpoint
        monkeypatch.setattr(
            llm_client,
            "test_provider_connection",
            AsyncMock(return_value={"ok": True, "network_ok": True, "api_key_valid": True, "latency_ms": 42.5, "model_count": 12}),
        )
        r_pt = client.post("/api/models/test-provider", json={"provider_name": "SiliconFlow"})
        assert r_pt.status_code == 200
        assert r_pt.json()["model_count"] == 12

        r_tasks = client.get("/api/learning/tasks")
        assert r_tasks.status_code == 200
        assert "tasks" in r_tasks.json()
    finally:
        db.close()


def test_effective_talk_value_and_cross_midnight_rules() -> None:
    from datetime import datetime

    from maibot_mcp.core.config import ReplyTimingConfig, TalkRuleGroup, TalkRuleGroups, TalkRuleItem
    from maibot_mcp.focus.sharing import resolve_effective_talk_value

    timing = ReplyTimingConfig(
        talk_value=0.8,
        talk_rule_groups=TalkRuleGroups(
            active_group="默认",
            groups=[
                TalkRuleGroup(
                    name="默认",
                    rules=[
                        TalkRuleItem(enabled=True, platform="qq", chat_type="group", item_id="*", time="23:00-02:00", value=0.1),
                        TalkRuleItem(enabled=True, platform="qq", chat_type="group", item_id="9001", time="23:00-02:00", value=0.0),
                        TalkRuleItem(enabled=False, platform="qq", chat_type="group", item_id="9001", time="*", value=0.99),
                    ],
                )
            ],
        ),
    )
    # Daytime falls back to default talk_value
    val_day, src_day = resolve_effective_talk_value(timing, "qq:group:9001", datetime(2026, 11, 22, 14, 0))
    assert val_day == 0.8 and src_day == "default"
    # Cross-midnight at 01:15 matches specific group 9001 over wildcard
    val_night_9001, _ = resolve_effective_talk_value(timing, "qq:group:9001", datetime(2026, 11, 23, 1, 15))
    assert val_night_9001 == 0.0
    # Other group at 23:30 matches wildcard night rule
    val_night_other, _ = resolve_effective_talk_value(timing, "qq:group:7777", datetime(2026, 11, 22, 23, 30))
    assert val_night_other == 0.1
    # Private chat always returns 1.0
    val_priv, src_priv = resolve_effective_talk_value(timing, "qq:private:1000000001", datetime(2026, 11, 22, 23, 30))
    assert val_priv == 1.0 and src_priv == "private"


def test_models_catalog_and_provider_secret_masking(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
    )

    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})

        # Save provider + catalog + task assignments
        r_put = client.put(
            "/api/config",
            json={
                "models": {
                    "providers": [
                        {
                            "name": "SiliconFlow",
                            "base_url": "https://api.siliconflow.cn/v1",
                            "api_key": "sk-real-secret-key-9999",
                            "timeout_seconds": 90,
                        }
                    ],
                    "catalog": [
                        {
                            "name": "BAAI/bge-m3",
                            "model_identifier": "BAAI/bge-m3",
                            "provider": "SiliconFlow",
                            "model_type": "text_embedding",
                            "dimension": 1024,
                        },
                        {
                            "name": "Qwen/Qwen3-VL-Embedding-2B",
                            "model_identifier": "Qwen/Qwen3-VL-Embedding-2B",
                            "provider": "SiliconFlow",
                            "model_type": "image_embedding",
                            "dimension": 0,
                        },
                    ],
                    "embedding": {"provider": "SiliconFlow", "model": "BAAI/bge-m3", "dimension": 1024},
                    "image_embedding": {
                        "provider": "SiliconFlow",
                        "model": "Qwen/Qwen3-VL-Embedding-2B",
                        "dimension": 0,
                    },
                }
            },
        )
        assert r_put.status_code == 200
        pub_models = r_put.json()["config"]["models"]
        assert len(pub_models["providers"]) == 1
        assert pub_models["providers"][0]["api_key_set"] is True
        assert "sk-real-secret-key-9999" not in pub_models["providers"][0]["api_key"]
        assert "***" in pub_models["providers"][0]["api_key"]
        assert len(pub_models["catalog"]) == 2

        # Update provider timeout sending masked key back -> real key must be preserved
        masked_key = pub_models["providers"][0]["api_key"]
        r_put2 = client.put(
            "/api/config",
            json={
                "models": {
                    "providers": [
                        {
                            "name": "SiliconFlow",
                            "base_url": "https://api.siliconflow.cn/v1",
                            "api_key": masked_key,
                            "timeout_seconds": 150,
                        }
                    ]
                }
            },
        )
        assert r_put2.status_code == 200
        assert cm.config.models.providers[0].api_key == "sk-real-secret-key-9999"
        assert cm.config.models.providers[0].timeout_seconds == 150

        # Reload from config.toml on disk
        reloaded = ConfigManager(tmp_path)
        assert reloaded.config.models.providers[0].api_key == "sk-real-secret-key-9999"
        assert len(reloaded.config.models.catalog) == 2
        assert reloaded.config.models.embedding.provider == "SiliconFlow"
        assert reloaded.config.models.embedding.model == "BAAI/bge-m3"
        assert reloaded.config.models.image_embedding.model == "Qwen/Qwen3-VL-Embedding-2B"
    finally:
        db.close()


def test_models_fetch_and_direct_test_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    llm_client = OpenAICompatClient(cm)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        llm_client=llm_client,
    )

    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})
        client.put(
            "/api/config",
            json={
                "models": {
                    "providers": [
                        {
                            "name": "SiliconFlow",
                            "base_url": "https://api.siliconflow.cn/v1",
                            "api_key": "sk-sf-live-1234",
                            "timeout_seconds": 60,
                        }
                    ]
                }
            },
        )

        captured_fetch: Dict[str, Any] = {}

        async def _fake_fetch(*, base_url: str, api_key: str = "", timeout_seconds: float = 20.0) -> List[str]:
            captured_fetch["base_url"] = base_url
            captured_fetch["api_key"] = api_key
            return ["BAAI/bge-m3", "Qwen/Qwen3-VL-Embedding-2B"]

        monkeypatch.setattr(llm_client, "fetch_provider_models", _fake_fetch)

        r_fetch = client.post("/api/models/fetch", json={"provider_name": "SiliconFlow"})
        assert r_fetch.status_code == 200
        assert r_fetch.json() == {"ok": True, "models": ["BAAI/bge-m3", "Qwen/Qwen3-VL-Embedding-2B"], "count": 2}
        assert captured_fetch == {
            "base_url": "https://api.siliconflow.cn/v1",
            "api_key": "sk-sf-live-1234",
        }

        # Unknown provider returns 404; overriding base_url alongside provider_name or probing link-local metadata returns 400;
        # local/LAN model gateway (e.g. 127.0.0.1) is permitted for authenticated WebUI admin.
        r_bad = client.post("/api/models/fetch", json={"provider_name": "Unknown"})
        assert r_bad.status_code == 404
        r_exfil = client.post(
            "/api/models/fetch",
            json={"provider_name": "SiliconFlow", "base_url": "https://evil.example/v1"},
        )
        assert r_exfil.status_code == 400
        r_local_ok = client.post(
            "/api/models/fetch",
            json={"base_url": "http://127.0.0.1:8080/v1", "api_key": "sk-temp-123"},
        )
        assert r_local_ok.status_code == 200
        r_ssrf = client.post(
            "/api/models/fetch",
            json={"base_url": "http://169.254.169.254/latest/meta-data", "api_key": "sk-temp-123"},
        )
        assert r_ssrf.status_code == 400

        # Direct test endpoint delegates to test_model_direct and adds latency_ms
        mock_direct = AsyncMock(return_value={"ok": True, "model_type": "image_embedding", "dimension": 1024})
        monkeypatch.setattr(llm_client, "test_model_direct", mock_direct)
        r_test = client.post(
            "/api/models/test-direct",
            json={
                "provider": "SiliconFlow",
                "model_identifier": "Qwen/Qwen3-VL-Embedding-2B",
                "model_type": "image_embedding",
                "dimension": 1024,
            },
        )
        assert r_test.status_code == 200
        body = r_test.json()
        assert body["ok"] is True
        assert body["dimension"] == 1024
        assert isinstance(body["latency_ms"], float)
    finally:
        db.close()


@pytest.mark.parametrize(
    ("base_url", "dimension", "expected_url", "expected_input_check", "response_body", "expected_vec"),
    [
        (
            "https://api.siliconflow.cn/v1",
            0,
            "https://api.siliconflow.cn/v1/embeddings",
            "siliconflow",
            {"data": [{"embedding": [0.1, 0.2, 0.3]}]},
            [0.1, 0.2, 0.3],
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            512,
            "https://dashscope.aliyuncs.com/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding",
            "dashscope",
            {"output": {"embeddings": [{"embedding": [0.5, 0.6]}]}},
            [0.5, 0.6],
        ),
        (
            "https://ark.cn-beijing.volces.com/api/coding/v3",
            1024,
            "https://ark.cn-beijing.volces.com/api/coding/v3/embeddings/multimodal",
            "ark",
            {"data": {"embedding": [0.7, 0.8, 0.9]}},
            [0.7, 0.8, 0.9],
        ),
        (
            "http://127.0.0.1:3000/v1",
            256,
            "http://127.0.0.1:3000/v1/embeddings",
            "openai",
            {"data": [{"embedding": [1.0, 2.0]}]},
            [1.0, 2.0],
        ),
    ],
)
async def test_image_embedding_multivendor_protocols(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    dimension: int,
    expected_url: str,
    expected_input_check: str,
    response_body: Dict[str, Any],
    expected_vec: List[float],
) -> None:
    cm = ConfigManager(tmp_path)
    llm_client = OpenAICompatClient(cm)
    seen: Dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json=response_body)

    transport = httpx.MockTransport(_handler)
    real_async_client = httpx.AsyncClient

    def _patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _patched_client)

    vec = await llm_client.create_image_embedding_direct(
        base_url=base_url,
        api_key="sk-test-key",
        model="demo-image-embed",
        image_bytes=b"\xff\xd8\xff\xd9",
        mime_type="image/jpeg",
        dimension=dimension,
    )
    assert vec == expected_vec
    assert seen["url"] == expected_url
    assert seen["auth"] == "Bearer sk-test-key"

    payload = seen["payload"]
    assert payload["model"] == "demo-image-embed"
    if expected_input_check == "siliconflow":
        assert isinstance(payload["input"], list)
        assert list(payload["input"][0].keys()) == ["image"]
        assert payload["input"][0]["image"].startswith("data:image/jpeg;base64,")
        assert "dimensions" not in payload
    elif expected_input_check == "dashscope":
        assert payload["input"]["contents"][0]["image"].startswith("data:image/jpeg;base64,")
        assert payload["parameters"] == {"dimension": 512}
    elif expected_input_check == "ark":
        assert payload["encoding_format"] == "float"
        assert payload["input"][0]["type"] == "image_url"
        assert payload["input"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        assert payload["dimensions"] == 1024
    else:
        assert payload["input"][0]["type"] == "image_url"
        assert payload["dimensions"] == 256
