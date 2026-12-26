"""Regression tests for Stage 1 hardening (observability, memory protection, contract, keep-alive, rotation, sync)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

import asyncio
import json
import time

import pytest

from maibot_mcp.bridge.agy_process import AgyTurnResult, build_scoped_settings
from maibot_mcp.bridge.runner import BridgeConfig, ChannelWorker
from maibot_mcp.core.config import ConfigManager, OneBotConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.event_loop_watchdog import EventLoopLagWatchdog
from maibot_mcp.core.models import MessageRecord
from maibot_mcp.focus.group_manager import FocusBatch
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.memory.a_memorix.core.image.asset_store import ImageAssetStore
from maibot_mcp.memory.a_memorix.core.image.fingerprints import build_image_embedding_fingerprint, fingerprint_hash
from maibot_mcp.memory.a_memorix.core.image.runtime import ImageMemoryRuntime
from maibot_mcp.memory.a_memorix.core.storage.metadata_store import MetadataStore
from maibot_mcp.memory.a_memorix.core.utils.person_profile_service import PersonProfileService
from maibot_mcp.memory.host_ports import LLMServiceResult
from maibot_mcp.memory.injection import MemoryInjectionMixin
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent


def _make_inbound_event(
    *,
    session_id: str = "qq:private:1000000001",
    sender_id: str = "1000000001",
    plain_text: str = "测试消息",
) -> InboundEvent:
    return InboundEvent(
        session_id=session_id,
        event_kind="message",
        platform="qq",
        chat_type="private",
        target_id="1000000001",
        display_name="小舟",
        account_id="99999",
        platform_msg_id="m_1",
        sender_id=sender_id,
        sender_name="小舟",
        sender_card="",
        plain_text=plain_text,
        pure_text=plain_text,
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
    )


class _FakeAgy:
    def __init__(self, results: List[AgyTurnResult]) -> None:
        self._results = list(results)
        self.is_running = False
        self.turns_completed = 0
        self.last_context_tokens = 0
        self.last_turn_mono = time.monotonic()
        self.conversation_id = "conv_stage1"
        self.prompts_received: List[str] = []
        self.close_count = 0

    async def send_turn(self, prompt: str, *, expected_batch_id: str = "", timeout_seconds: float = 300.0) -> AgyTurnResult:
        del expected_batch_id, timeout_seconds
        self.is_running = True
        self.prompts_received.append(prompt)
        res = self._results.pop(0) if self._results else AgyTurnResult(status="SUCCESS", settled_batch=True)
        self.last_turn_mono = time.monotonic()
        if res.last_context_tokens > 0:
            self.last_context_tokens = res.last_context_tokens
        if res.status == "SUCCESS":
            self.turns_completed += 1
        return res

    async def close(self, *, grace_seconds: float = 4.0) -> None:
        del grace_seconds
        self.close_count += 1
        self.is_running = False


class _FakeMcp:
    def __init__(self) -> None:
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    async def call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append((name, dict(args)))
        return {"ok": True}


@pytest.mark.asyncio
async def test_watchdog_captures_blocking_stack_sample() -> None:
    wd = EventLoopLagWatchdog(loop_name="test_main", interval_seconds=0.1, warn_threshold_seconds=0.15)
    task = asyncio.create_task(wd.run())
    try:
        await asyncio.sleep(0.05)
        time.sleep(0.45)  # Intentionally block loop to trigger watchdog + stack sampler
        await asyncio.sleep(0.15)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    st = wd.status()
    assert st["lag_count"] >= 1
    assert st["max_lag_seconds"] >= 0.15
    assert "test_stage1_hardening.py" in st["last_lag_stack"]
    assert st["recent_lags"][-1].get("stack_sample")


def test_llm_service_result_completion_contract_and_episode_requeue(tmp_path: Path) -> None:
    res = LLMServiceResult(success=True, response='{"episodes": []}', model_name="test-model")
    assert res.completion is res
    assert res.completion.response == '{"episodes": []}'

    store = MetadataStore(data_dir=tmp_path / "metadata")
    store.connect()
    try:
        with store.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO episode_rebuild_sources (
                    source, status, retry_count, last_error, reason,
                    requested_at, updated_at, desired_revision, built_revision
                ) VALUES (?, 'failed', 3, ?, 'ingest', 100.0, 100.0, 1, 0)
                """,
                ("chat_summary:qq:private:1000000001", "'LLMServiceResult' object has no attribute 'completion'"),
            )
            conn.execute(
                """
                INSERT INTO episode_rebuild_sources (
                    source, status, retry_count, last_error, reason,
                    requested_at, updated_at, desired_revision, built_revision
                ) VALUES (?, 'failed', 3, ?, 'ingest', 100.0, 100.0, 1, 0)
                """,
                ("chat_summary:qq:group:999", "unrelated_llm_parse_error"),
            )
        recovered = store.requeue_completion_bug_failed_episode_rebuilds()
        assert recovered == 1
        with store.transaction(immediate=False) as conn:
            rows = dict(
                conn.execute("SELECT source, status || ':' || retry_count FROM episode_rebuild_sources").fetchall()
            )
        assert rows["chat_summary:qq:private:1000000001"] == "pending:0"
        assert rows["chat_summary:qq:group:999"] == "failed:3"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_profile_snapshot_retention_and_foreground_readonly(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path / "metadata")
    store.connect()
    try:
        for i in range(8):
            store.upsert_person_profile_snapshot(
                person_id="qq:10001",
                profile_text=f"version {i + 1}",
                evidence_fingerprint=f"fp_{i + 1}",
                expires_at=time.time() - 10.0,  # expired to test stale read
            )
        with store.transaction(immediate=False) as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM person_profile_snapshots WHERE person_id = 'qq:10001'"
            ).fetchone()[0]
        assert cnt == 5

        svc = PersonProfileService(metadata_store=store)
        svc.get_person_aliases = lambda pid: (["小舟", "10001"], "小舟", [])  # type: ignore[method-assign]

        async def _should_not_run(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("foreground allow_refresh=False must never rebuild profile")

        svc._collect_vector_evidence = _should_not_run  # type: ignore[method-assign]
        svc._classify_profile_evidence = _should_not_run  # type: ignore[method-assign]

        out = await svc.query_person_profile(person_id="qq:10001", allow_refresh=False)
        assert out["success"] is True
        assert out["from_cache"] is True
        assert out["stale"] is True
        assert out["profile_text"] == "version 8"
        req = store.get_person_profile_refresh_request("qq:10001")
        assert req is not None and req["status"] == "pending"

        # Numeric aliases must be filtered out and capped at 3 when retriever is called
        queried: List[str] = []

        class _MockRetriever:
            async def retrieve(self, q: str, top_k: int = 4) -> List[Any]:
                del top_k
                queried.append(q)
                return []

        svc_vec = PersonProfileService(metadata_store=store, retriever=_MockRetriever())  # type: ignore[arg-type]
        await svc_vec._collect_vector_evidence(["1000000001", "小舟", "小小帆", "测试三", "多余四"], top_k=8, person_id="qq:10001")
        assert queried == ["小舟", "小小帆", "测试三"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_injection_filters_self_and_isolates_timeouts(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "app.sqlite3")
    with db.session() as session:
        session.add(
            MessageRecord(
                session_id="qq:private:1000000001",
                platform="qq",
                chat_type="private",
                target_id="1000000001",
                sender_id="1000000001",
                sender_name="用户",
                plain_text="用户说的话",
                is_self=False,
            )
        )
        session.add(
            MessageRecord(
                session_id="qq:private:1000000001",
                platform="qq",
                chat_type="private",
                target_id="1000000001",
                sender_id="bot",
                sender_name="echo",
                plain_text="机器人audio独白不应该进启发式窗口",
                is_self=True,
            )
        )
    cfg_mgr = ConfigManager(tmp_path / "config.toml")
    cfg = cfg_mgr.config
    cfg.memory.enabled = True
    cfg.memory.auto_pre_inject = True
    cfg.memory.person_profile_enabled = True
    cfg.memory.person_profile_injection_enabled = True

    class _Harness(MemoryInjectionMixin):
        def __init__(self) -> None:
            self._config_manager = cfg_mgr
            self._db = db
            self._kernel = object()  # type: ignore[assignment]
            self._state = "ready"
            self._bot_qq_getter = lambda: "99999"
            self._session_msg_counter: Dict[str, int] = {}
            self._recall_cache: Dict[str, Tuple[float, int, List[Dict[str, Any]]]] = {}
            self._delivered_profile_hashes: Dict[Tuple[str, str], str] = {}
            self.profile_allow_refresh_calls: List[bool] = []
            self.profile_contexts: List[str] = []

        def is_chat_allowed_for_memory(self, session_id: str) -> bool:
            del session_id
            return True

        def _resolve_allowed_memory_chat_ids(self, session_id: str) -> List[str]:
            return [session_id]

        async def search_memory(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
            del args, kwargs
            await asyncio.sleep(2.5)  # Exceeds 1.5s memory budget; must NOT drop profiles
            return {"hits": []}

        async def get_person_profile(
            self, person_query: str, *, session_id: str = "", allow_refresh: bool = True, context_text: str = "",
        ) -> Dict[str, Any]:
            del session_id
            self.profile_allow_refresh_calls.append(allow_refresh)
            self.profile_contexts.append(context_text)
            return {"ok": True, "person_id": person_query, "nickname": "小舟", "summary": "稳定画像内容"}

        async def _build_image_memory_injections(self, by_session: Dict[str, List[InboundEvent]]) -> List[Dict[str, Any]]:
            del by_session
            return []

    h = _Harness()
    rows = h._fetch_heuristic_window_sync("qq:private:1000000001", 10)
    assert len(rows) == 1
    assert rows[0].is_self is False
    assert rows[0].plain_text == "用户说的话"

    batch = FocusBatch(
        batch_id="b_inj_1",
        group_id="default",
        created_at=time.time(),
        expires_at=time.time() + 60.0,
        events=[_make_inbound_event(plain_text="今天怎么样")],
        session_watermarks={"qq:private:1000000001": 1},
        session_names={"qq:private:1000000001": "小舟"},
    )
    injected = await h.build_pre_injections(batch)
    assert "person_profiles" in injected
    assert injected["person_profiles"][0]["summary"] == "稳定画像内容"
    assert h.profile_allow_refresh_calls == [False]
    assert h.profile_contexts == ["今天怎么样"]
    assert "memories" not in injected


@pytest.mark.asyncio
async def test_onebot_client_uses_force_close_connector(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path / "config.toml")
    cfg_mgr.config.onebot = OneBotConfig(enabled=False, http_url="http://127.0.0.1:3000")

    async def _noop(_ev: InboundEvent) -> None:
        return None

    client = OneBotClient(cfg_mgr, on_event=_noop)
    await client.start()
    try:
        assert client._http_session is not None
        assert client._http_session.connector is not None
        assert client._http_session.connector.force_close is True
    finally:
        await client.stop()


def test_agy_scoped_settings_denies_colab_and_gimp(tmp_path: Path) -> None:
    settings = build_scoped_settings(tmp_path / "data", workspace_dir=tmp_path / "ws")
    deny = settings["permissions"]["deny"]
    assert "mcp(colab-mcp/*)" in deny
    assert "mcp(gimp/*)" in deny




@pytest.mark.asyncio
async def test_bridge_runner_hard_idle_ttl_soft_deferred_prompt_and_safety_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    cfg = BridgeConfig(
        mcp_url="http://127.0.0.1:18781/mcp",
        mcp_token="tok",
        data_dir=tmp_path / "data",
        workspace_root=tmp_path / "ws",
        soft_rotate_context_tokens=220_000,
        soft_rotate_idle_seconds=1200.0,
        ttl_soft_rotate_context_tokens=100_000,
        ttl_soft_rotate_idle_seconds=600.0,
        high_soft_rotate_context_tokens=180_000,
        high_soft_rotate_idle_seconds=180.0,
        max_context_tokens=350_000,
        max_idle_rotate_seconds=3600.0,
    )
    # Pre-seed disk prompt cache with prompt_version to test prompt_deferred double-persona fix
    cache_dir = cfg.bridge_dir / "prompt_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "qq_private_1000000001.json").write_text(
        json.dumps({"prompt_version": "ver_cached_1", "chat_prompt": {"personality": "测试人格"}}, ensure_ascii=False),
        encoding="utf-8",
    )

    scripted = [
        # Turn 1: prompt_deferred=True -> uses disk cache; on SUCCESS sets known_prompt_version=ver_cached_1
        AgyTurnResult(status="SUCCESS", settled_batch=True, last_context_tokens=120_000),
        # Turn 2 attempt 0: upstream safety block -> MUST keep warm agy (no close!)
        AgyTurnResult(status="ERROR", error="A response attempt was blocked", settled_batch=False, last_context_tokens=125_000),
        # Turn 2 attempt 1: recovers in-session on same warm agy
        AgyTurnResult(status="SUCCESS", settled_batch=True, last_context_tokens=126_000),
        # Turn 3 attempt 0: genuine crash -> closes agy
        AgyTurnResult(status="ERROR", error="agy 进程意外结束 (exit=1)", settled_batch=False, last_context_tokens=130_000),
        # Turn 3 attempt 1: fresh agy receives restored person_profiles & recent_timeline
        AgyTurnResult(status="SUCCESS", settled_batch=True, last_context_tokens=25_000),
    ]
    fake_agy = _FakeAgy(scripted)
    fake_mcp = _FakeMcp()
    deferred = {"active": True}
    rotations: List[Tuple[str, str]] = []
    worker = ChannelWorker(
        session_id="qq:private:1000000001",
        config=cfg,
        agy_factory=lambda: fake_agy,  # type: ignore[arg-type]
        is_rotation_deferred=lambda _sid: deferred["active"],
        on_session_rotated=lambda sid, reason: rotations.append((sid, reason)),
    )

    # 1. prompt_deferred Turn 1 sets known_prompt_version to cached version
    await worker.handle_wait_result(
        fake_mcp,
        {
            "status": "events",
            "batch_id": "b1",
            "prompt_deferred": True,
            "pre_injections": {"person_profiles": [{"person_id": "qq:1000000001", "summary": "主人画像"}]},
            "sessions": [{"session_id": "qq:private:1000000001", "recent_timeline": ["12月12日聊了架构"], "events": [{"msg_id": "m1", "text": "嗨"}]}],
        },
        [],
    )
    assert worker.known_prompt_version == "ver_cached_1"

    # 2. Safety block does NOT close warm agy
    closes_before = fake_agy.close_count
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b2", "sessions": [{"session_id": "qq:private:1000000001", "events": [{"msg_id": "m2", "text": "敏感词"}]}]},
        [],
    )
    assert fake_agy.close_count == closes_before
    assert fake_agy.is_running is True

    # 3. Real crash closes agy AND attempt=1 restores cached person_profiles & recent_timeline into hot payload
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b3", "sessions": [{"session_id": "qq:private:1000000001", "events": [{"msg_id": "m3", "text": "继续"}]}]},
        [],
    )
    assert fake_agy.close_count == closes_before + 1
    assert "主人画像" in fake_agy.prompts_received[-1]
    assert "12月12日聊了架构" in fake_agy.prompts_received[-1]

    # 4. TTL-aligned soft rotation (100k + 10m) fires when not deferred
    fake_agy.last_context_tokens = 120_000
    fake_agy.last_turn_mono = time.monotonic() - 650.0
    deferred["active"] = False
    await worker._maybe_rotate_idle_session()
    assert rotations[-1][1] == "soft_ttl_ctx_120000"

    # 5. max_idle_rotate_seconds MUST NOT be bypassed even when is_rotation_deferred is True
    fake_agy.is_running = True
    fake_agy.turns_completed = 2
    fake_agy.last_context_tokens = 80_000
    fake_agy.last_turn_mono = time.monotonic() - 4000.0
    deferred["active"] = True
    await worker._maybe_rotate_idle_session()
    assert fake_agy.is_running is False
    assert rotations[-1][1].startswith("idle_age_")


def test_protocol_commits_handoff_and_profiles_across_continuation_pages() -> None:
    svc = object.__new__(McpProtocolService)
    svc._delivered_profiles = {}
    svc._handed_off_sids = {}
    svc._pending_continuation_commits = {}

    scope_key = ("gr_1", "qq:private:1000000001")
    pending_profiles = [("qq:private:1000000001", "qq:1000000001", "sig_abc", 1)]
    handoff_sids = {"qq:private:1000000001"}

    # Page 1 has only events, neither person_profiles nor recent_dialogue landed yet
    page1 = {
        "status": "events",
        "batch_id": "bat_cont_1",
        "sessions": [{"session_id": "qq:private:1000000001", "events": [{"text": "很长的消息"}]}],
        "continuation": {"batch_id": "bat_cont_1", "offset": 0, "next_offset": 1, "total_pages": 2, "has_more": True},
    }
    rem_p, rem_h = svc._commit_delivered_profiles_and_handoffs(
        page1,
        grant_id="gr_1",
        scope_key=scope_key,
        pending_profiles=pending_profiles,
        handoff_sids=handoff_sids,
        batch_id="bat_cont_1",
    )
    assert len(rem_p) == 1 and rem_h == {"qq:private:1000000001"}
    assert ("gr_1", "bat_cont_1") in svc._pending_continuation_commits
    assert scope_key not in svc._handed_off_sids

    # Page 2 carries recent_dialogue + person_profiles -> both now commit cleanly
    page2 = {
        "status": "events",
        "batch_id": "bat_cont_1",
        "pre_injections": {"person_profiles": [{"person_id": "qq:1000000001", "summary": "画像"}]},
        "sessions": [{"session_id": "qq:private:1000000001", "recent_dialogue": ["[01-01] 嗨"]}],
        "continuation": {"batch_id": "bat_cont_1", "offset": 1, "next_offset": 2, "total_pages": 2, "has_more": False},
    }
    rem_p2, rem_h2 = svc._commit_delivered_profiles_and_handoffs(
        page2,
        grant_id="gr_1",
        scope_key=scope_key,
        pending_profiles=rem_p,
        handoff_sids=rem_h,
    )
    assert rem_p2 == [] and rem_h2 == set()
    assert "qq:private:1000000001" in svc._handed_off_sids[scope_key]
    assert ("gr_1", "qq:private:1000000001", "qq:private:1000000001", "qq:1000000001") in svc._delivered_profiles


@pytest.mark.asyncio
async def test_image_runtime_batches_missing_embeddings_in_single_transaction(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path / "metadata.db")
    store.connect()
    try:
        fp = build_image_embedding_fingerprint(
            model="mock-img",
            provider="mock",
            dimension=4,
            preprocess_version="identity_v1",
        )
        fp_hash = fingerprint_hash(fp)
        now = time.time()
        with store.transaction(immediate=True) as conn:
            for idx in range(10):
                aid = f"asset_{idx}"
                conn.execute(
                    "INSERT INTO image_assets (asset_id, content_hash, storage_key, mime_type, width, height, byte_size, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'image/png', 16, 16, 100, 'active', ?, ?)",
                    (aid, f"ch_{idx}", f"k_{idx}.png", now, now),
                )
                conn.execute(
                    "INSERT INTO image_embeddings (asset_id, fingerprint_hash, vector_id, generation, dimension, status, updated_at) "
                    "VALUES (?, ?, ?, 1, 4, 'ready', ?)",
                    (aid, fp_hash, aid, now),
                )

        class _FakeEmbedder:
            async def probe(self) -> Dict[str, Any]:
                return {"available": True, "fingerprint": fp, "dimension": 4, "message": "ok"}

        tx_calls = 0
        orig_tx = store.transaction

        def _counting_tx(*args: Any, **kwargs: Any) -> Any:
            nonlocal tx_calls
            tx_calls += 1
            return orig_tx(*args, **kwargs)

        store.transaction = _counting_tx  # type: ignore[method-assign]
        runtime = ImageMemoryRuntime(
            metadata_store=store,
            asset_store=ImageAssetStore(tmp_path / "assets", max_bytes=1024 * 1024, max_pixels=1024 * 1024),
            embedder=_FakeEmbedder(),  # type: ignore[arg-type]
            vector_root=tmp_path / "vectors",
            config={},
            persist_vector_store=lambda *_a, **_kw: None,
        )
        status = await runtime.ensure_embedding_space()
        assert status["status"] == "ready"
        # 1 batched tx for all 10 missing assets + 1 tx for runtime state (not 10+ per-asset transactions)
        assert tx_calls == 2
        pending_count = store._conn.execute(
            "SELECT COUNT(*) FROM image_embeddings WHERE fingerprint_hash=? AND status='pending'",
            (fp_hash,),
        ).fetchone()[0]
        assert pending_count == 10
    finally:
        store.close()
