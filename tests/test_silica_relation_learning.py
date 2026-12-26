"""Single-pass summary relation extraction, with isolated host and memory databases."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import ChatSessionRecord, MessageRecord
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.a_memorix.core.embedding.api_adapter import EmbeddingAPIAdapter
from maibot_mcp.memory.a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from maibot_mcp.memory.a_memorix.core.storage import MetadataStore
from maibot_mcp.memory.service import MemoryService

GROUP = "qq:group:70001"
PRIVATE = "qq:private:10001"
SUMMARY = "阿澈介绍了星云号的归属。"
EDGE = {"subject": "星云号", "predicate": "属于", "object": "远航队", "source_line": 1}


@dataclass
class Harness:
    config: ConfigManager
    db: DatabaseManager
    learning: LearningService
    memory: MemoryService
    kernel: SDKMemoryKernel
    store: MetadataStore

    def seed(self, sid: str = GROUP, *, text: str = "星云号属于远航队。", domain: str = "real_chat") -> None:
        platform, kind, number = sid.split(":")
        with self.db.session() as session:
            session.add(ChatSessionRecord(session_id=sid, platform=platform, chat_type=kind, target_id=number))
            for i, sentence in enumerate([text, "蓝星号属于晨光队。", "我看到了。"], 1):
                session.add(MessageRecord(
                    session_id=sid, sender_id="10001" if i != 2 else "88888",
                    sender_name="阿澈", is_self=(i == 2), plain_text=sentence, domain=domain,
                    platform_msg_id=f"{sid}-m{i}",
                ))

    async def claim(self) -> tuple[dict[str, Any], str]:
        assert await self.learning.scan_and_enqueue_chat_windows() == 1
        bundle, _ = await self.learning.claim_tasks(grant_id="offline", task_types=["chat_learn"])
        [task] = bundle["tasks"]
        assert "line_meta" not in task["payload"]
        return task, bundle["submit_instructions"]

    async def submit(self, task: dict[str, Any], **item: Any) -> dict[str, Any]:
        result = await self.learning.submit_results(
            grant_id="offline", results=[{
                "task_id": task["task_id"], "lease_token": task["lease_token"], "summary": SUMMARY, **item,
            }]
        )
        return result["receipts"][0]

    def rows(self, sid: str = GROUP) -> list[dict[str, Any]]:
        return self.store.get_paragraphs_by_source("chat_summary:" + sid)


@pytest.fixture
async def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    async def detect(self: Any) -> int:
        await asyncio.Event().wait()
        return 32

    async def encode(self: Any, texts: str | list[str], **kwargs: Any) -> np.ndarray:
        shape = (32,) if isinstance(texts, str) else (len(texts), 32)
        return np.ones(shape, dtype=np.float32)

    monkeypatch.setattr(EmbeddingAPIAdapter, "_detect_dimension", detect)
    monkeypatch.setattr(EmbeddingAPIAdapter, "encode", encode)
    cfg = ConfigManager(tmp_path)
    await cfg.update({
        "learning": {"enabled": True, "llm_executor": "hybrid", "chat_learn_message_threshold": 3},
        "memory": {"enabled": True, "ingest_message_threshold": 3},
    })
    db = DatabaseManager(cfg.data_dir / "app.sqlite3")
    images = ImagePipeline(cfg, cfg.data_dir / "images")
    focus = FocusManager(cfg, db)
    llm = OpenAICompatClient(cfg)
    memory = MemoryService(config_manager=cfg, db=db, focus_manager=focus, image_pipeline=images, llm_client=llm)
    learning = LearningService(
        config_manager=cfg, db=db, focus_manager=focus, image_pipeline=images,
        emoji_manager=EmojiManager(config_manager=cfg, db=db, llm_client=llm), llm_client=llm, memory_service=memory,
    )
    kernel = SDKMemoryKernel(plugin_root=tmp_path, config={
        "storage": {"data_dir": str(memory.data_dir)}, "embedding": {"dimension": 32},
        "image_memory": {"enabled": False}, "episode": {"generation_enabled": False},
        "retrieval": {"sparse": {"enabled": False}, "relation_vectorization": {"enabled": False}},
    })
    await kernel.initialize()
    try:
        memory._kernel, memory._state = kernel, "ready"
        memory.codex_pool = learning.codex_pool
        assert kernel.metadata_store is not None
        yield Harness(cfg, db, learning, memory, kernel, kernel.metadata_store)
    finally:
        await kernel.shutdown()
        db.close()


async def test_agent_requires_real_evidence_and_duplicate_is_idempotent(host: Harness) -> None:
    host.seed()
    task, instructions = await host.claim()
    injected = {**EDGE, "metadata": {"chat_id": PRIVATE}, "confidence": 88}
    out = await host.submit(task, relations=[
        injected, EDGE, {**EDGE, "object": "伪造"}, {**EDGE, "source_line": 9},
        {**EDGE, "subject": "蓝星号", "object": "晨光队", "source_line": 2}, {"predicate": "缺字段"},
    ])
    assert out["ok"], out
    [row] = host.rows()
    [rel] = host.store.get_paragraph_relations(row["hash"])
    assert (rel["subject"], rel["predicate"], rel["object"]) == ("星云号", "属于", "远航队")
    assert host.store.count_relations() == 1
    assert rel["confidence"] <= 1 and PRIVATE not in str(rel)
    [proof] = row["metadata"]["relation_evidence"]
    assert proof["source_line"] == 1 and proof["message_db_id"] == 1
    assert "relations" in instructions and "source_line" in instructions
    replay = await host.submit(task, relations=[EDGE])
    assert not replay["ok"] or replay.get("already_completed")
    assert host.store.count_relations() == 1 and len(host.rows()) == 1
    assert await host.learning.scan_and_enqueue_chat_windows() == 0


async def test_pool_single_request_and_delete_by_source(host: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    host.seed()
    assert await host.learning.scan_and_enqueue_chat_windows() == 1
    prompts: list[str] = []

    async def answer(name: str, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        prompts.append(str(messages))
        return json.dumps({"summary": SUMMARY, "relations": [EDGE]}, ensure_ascii=False)

    host.learning.codex_pool.state.mode = "only"
    monkeypatch.setattr(host.learning.codex_pool, "chat_completion", answer)
    stats = await host.learning.run_api_worker_once(limit=2)
    assert stats["completed"] == 1, stats
    assert len(prompts) == 1
    [row] = host.rows()
    [rel] = host.store.get_paragraph_relations(row["hash"])
    assert "relations" in prompts[0] and "[#1]" in prompts[0]
    assert host.store.get_relation(rel["hash"], include_inactive=False)
    deleted = await host.kernel.memory_delete_admin(
        action="execute", mode="paragraph", selector={"hash": row["hash"]}, reason="testing"
    )
    assert deleted["success"], deleted
    assert not host.store.get_relation(rel["hash"], include_inactive=False)
    [archived] = host.rows()
    assert archived["is_deleted"] == 1
    hits = host.kernel._get_search_hit_service()
    assert row["hash"] not in hits._resolve_retrieval_scope(GROUP).paragraph_ids
    restored = await host.kernel.memory_delete_admin(action="restore", operation_id=deleted["operation_id"])
    assert restored["success"], restored
    assert host.store.get_relation(rel["hash"], include_inactive=False)
    assert row["hash"] in hits._resolve_retrieval_scope(GROUP).paragraph_ids


@pytest.mark.parametrize("variant", ["legacy", "empty", "rp", "recalled", "negative", "guess", "bad_payload"])
async def test_no_unsupported_edges(host: Harness, variant: str) -> None:
    body = {"negative": "星云号不属于远航队。", "guess": "星云号属于远航队吗？"}.get(variant, "星云号属于远航队。")
    host.seed(text=body, domain="sample_rp" if variant == "rp" else "real_chat")
    task, _ = await host.claim()
    if variant == "recalled":
        with host.db.session() as session:
            row = session.get(MessageRecord, 1)
            assert row is not None
            row.recalled = True
    options = {"legacy": {}, "empty": {"relations": []}, "bad_payload": {"relations": "wrong"}}
    receipt = await host.submit(task, **options.get(variant, {"relations": [EDGE]}))
    assert receipt["ok"], receipt
    assert host.rows()[0]["content"] == SUMMARY
    assert host.store.count_relations() == 0


async def test_same_summary_different_sessions_preserve_ownership(host: Harness) -> None:
    host.seed()
    task, _ = await host.claim()
    assert (await host.submit(task, relations=[EDGE]))["ok"]
    host.seed(PRIVATE, text="星云号属于远征队。")
    other, _ = await host.claim()
    assert (await host.submit(other, relations=[{**EDGE, "object": "远征队"}]))["ok"]
    [group] = host.rows()
    [private] = host.rows(PRIVATE)
    assert group["hash"] != private["hash"]
    assert group["metadata"]["chat_id"] == GROUP
    assert private["metadata"]["chat_id"] == PRIVATE
    for row, expected in [(group, "远航队"), (private, "远征队")]:
        [relation] = host.store.get_paragraph_relations(row["hash"])
        assert relation["object"] == expected
        assert relation["source_paragraph"] == row["hash"]


@pytest.mark.parametrize("json_reply", [False, True])
async def test_direct_summary_worker_legacy_and_structured(
    host: Harness, monkeypatch: pytest.MonkeyPatch, json_reply: bool
) -> None:
    host.seed()
    prompts: list[str] = []

    async def answer(*, prompt: str, **kwargs: Any) -> str:
        prompts.append(prompt)
        if not json_reply:
            return SUMMARY
        return json.dumps({"summary": SUMMARY, "relations": [EDGE]}, ensure_ascii=False)

    host.learning.codex_pool.state.mode = "only"
    monkeypatch.setattr(host.learning.codex_pool, "try_memory_call", answer)
    assert await host.memory.run_summary_pass_once() == 1
    assert await host.memory.run_summary_pass_once() == 0
    assert len(prompts) == 1
    [row] = host.rows()
    assert row["content"] == SUMMARY
    assert len(host.store.get_paragraph_relations(row["hash"])) == int(json_reply)
    if json_reply:
        assert "relations" in prompts[0] and "[#1]" in prompts[0]


async def test_correction_unlinks_old_evidence_and_rollback(host: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from maibot_mcp.memory.host_ports import LLMServiceClient, bind_host_ports, unbind_host_ports

    host.seed()
    task, _ = await host.claim()
    assert (await host.submit(task, relations=[EDGE]))["ok"]
    [row] = host.rows()
    [edge] = host.store.get_paragraph_relations(row["hash"])
    await host.config.update({"memory": {"fuzzy_modify_enabled": True}})

    async def plan(self: Any, prompt: str) -> Any:
        assert row["hash"] in prompt
        return SimpleNamespace(response=json.dumps({
            "confidence": 1,
            "operations": [
                {"action": "mark_superseded", "hash": row["hash"]},
                {"action": "ingest_text", "source_type": "chat_summary", "chat_id": GROUP,
                 "text": "星云号改为属于远征队。", "relations": [{**EDGE, "object": "远征队"}]},
            ],
        }, ensure_ascii=False))

    monkeypatch.setattr(LLMServiceClient, "generate_response", plan)
    bind_host_ports(config_manager=host.config, db=host.db, llm_client=OpenAICompatClient(host.config))
    try:
        preview = await host.kernel.memory_correction_admin(
            action="preview", scope="memory", request_text="更正星云号的归属",
            targets=[{"type": "paragraph", "id": row["hash"]}],
        )
        assert preview["success"] and preview["requires_confirmation"], preview
        assert host.store.get_relation(edge["hash"], include_inactive=False)
        applied = await host.kernel.memory_correction_admin(
            action="execute", plan_id=preview["plan_id"], confirmed=True
        )
        assert applied["success"], applied
        new_id = host.store.compute_relation_hash("星云号", "属于", "远征队")
        assert host.store.get_relation(new_id, include_inactive=False)
        assert not host.store.get_relation(edge["hash"], include_inactive=False)
        rolled = await host.kernel.memory_correction_admin(action="rollback", plan_id=preview["plan_id"])
        assert rolled["success"], rolled
        assert host.store.get_relation(edge["hash"], include_inactive=False)
        assert not host.store.get_relation(new_id, include_inactive=False)
    finally:
        unbind_host_ports()


async def test_shared_triple_only_visible_with_local_support(host: Harness) -> None:
    for sid in [GROUP, PRIVATE]:
        host.seed(sid)
        task, _ = await host.claim()
        assert (await host.submit(task, relations=[EDGE]))["ok"]
    [group] = host.rows()
    [private] = host.rows(PRIVATE)
    [shared] = host.store.get_paragraph_relations(group["hash"])
    [also] = host.store.get_paragraph_relations(private["hash"])
    assert shared["hash"] == also["hash"]
    assert host.store.count_relations() == 1
    removed = await host.kernel.memory_delete_admin(
        action="execute", mode="paragraph", selector={"hash": group["hash"]}, reason="remove local evidence"
    )
    assert removed["success"], removed
    assert host.store.get_relation(shared["hash"], include_inactive=False)
    hits = host.kernel._get_search_hit_service()
    assert shared["hash"] not in hits._resolve_retrieval_scope(GROUP).relation_ids
    assert shared["hash"] in hits._resolve_retrieval_scope(PRIVATE).relation_ids


async def test_bundle_preserves_old_and_scoped_paragraphs(host: Harness, tmp_path: Path) -> None:
    import shutil

    legacy = host.store.add_paragraph("手动摘要", source=f"chat_summary:{GROUP}")
    host.seed()
    task, _ = await host.claim()
    assert (await host.submit(task, relations=[EDGE]))["ok"]
    source = host.kernel
    keys = {row["hash"] for row in host.rows()}
    assert len(keys) == 2 and legacy in keys
    for index in (1, 2):
        bundle = await source.memory_bundle_admin(
            action="export", content_level="full", include_images=False, include_vectors=False
        )
        assert bundle["success"]
        root = tmp_path / f"import-{index}"
        target = SDKMemoryKernel(plugin_root=root, config={
            "storage": {"data_dir": str(root / "memory")}, "embedding": {"dimension": 32},
            "image_memory": {"enabled": False}, "episode": {"generation_enabled": False},
            "retrieval": {"sparse": {"enabled": False}, "relation_vectorization": {"enabled": False}},
        })
        await target.initialize()
        try:
            copied = target.data_dir / "imports" / Path(bundle["path"]).name
            copied.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(bundle["path"], copied)
            options = dict(path=str(copied), scope_type="chat", chat_id=f"qq:group:7000{index + 1}")
            imported = await target.memory_bundle_admin(action="import", **options)
            assert imported["success"], imported
            assert (await target.memory_bundle_admin(action="import", **options))["already_installed"]
            assert target.metadata_store is not None
            assert set(target.metadata_store.get_paragraphs_by_hashes(list(keys))) == keys
            assert target.metadata_store.count_relations() == 1
        finally:
            await target.shutdown()
        source = target


async def test_bad_summary_does_not_advance_its_cursor_or_starve_another_session(
    host: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host.seed(text="不完整的第一批摘要")
    host.seed(PRIVATE, text="另一个会话应正常完成")
    bad = True
    calls: list[str] = []

    async def answer(*, prompt: str, **kwargs: Any) -> str:
        calls.append(prompt)
        if "第一批摘要" in prompt:
            if bad:
                return '{"candidates":[{"title":"与摘要无关的结构"}]}'
            return '{"summary":"重新生成了正确摘要","relations":[]}'
        return '{"summary":"另一个会话已完成","relations":[]}'

    host.learning.codex_pool.state.mode = "only"
    monkeypatch.setattr(host.learning.codex_pool, "try_memory_call", answer)
    with pytest.raises(ValueError, match="摘要"):
        await host.memory.run_summary_pass_once()
    assert not host.rows()
    assert [r["content"] for r in host.rows(PRIVATE)] == ["另一个会话已完成"]
    bad = False
    assert await host.memory.run_summary_pass_once() == 1
    assert await host.memory.run_summary_pass_once() == 0
    assert len(calls) == 3 and "第一批摘要" in calls[-1]
    assert [r["content"] for r in host.rows()] == ["重新生成了正确摘要"]
    assert len(host.rows(PRIVATE)) == 1
