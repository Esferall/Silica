"""Real A_Memorix lifecycle and SQLite queue, with an offline external encoder."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from maibot_mcp.memory.a_memorix.core.runtime import sdk_memory_kernel
from maibot_mcp.memory.a_memorix.core.runtime.models import KernelSearchRequest
from maibot_mcp.memory.a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel


class OfflineEncoder:
    default_dimension = 32

    def __init__(self) -> None:
        self.batch_calls: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.search_entered = asyncio.Event()
        self.search_release = asyncio.Event()
        self.fingerprint = "test-vector-1"

    async def _detect_dimension(self) -> int:
        # Keep the optional external startup probe in flight until shutdown.
        await asyncio.Event().wait()
        return self.default_dimension

    def get_embedding_fingerprint(self, *, dimension: int) -> dict[str, Any]:
        return {"hash": self.fingerprint, "dimension": dimension, "source": "observed"}

    def get_embedding_configuration_key(self) -> str:
        return self.fingerprint

    async def encode(self, texts: str | list[str], **kwargs: Any) -> np.ndarray:
        if isinstance(texts, str):
            self.search_entered.set()
            await self.search_release.wait()
            return np.ones(self.default_dimension, dtype=np.float32)
        self.batch_calls.extend(texts)
        self.entered.set()
        await self.release.wait()
        return np.ones((len(texts), self.default_dimension), dtype=np.float32)


@pytest.fixture
def encoder(monkeypatch: pytest.MonkeyPatch) -> OfflineEncoder:
    instance = OfflineEncoder()
    monkeypatch.setattr(sdk_memory_kernel, "create_embedding_api_adapter", lambda **kwargs: instance)
    return instance


@asynccontextmanager
async def _runtime(root: Path, *, interval: int = 60) -> AsyncIterator[SDKMemoryKernel]:
    kernel = SDKMemoryKernel(
        plugin_root=root,
        config={
            "storage": {"data_dir": str(root / "memory")},
            "embedding": {"dimension": 32, "paragraph_vector_backfill": {"interval_seconds": interval}},
            "image_memory": {"enabled": False},
            "retrieval": {"sparse": {"enabled": False}},
        },
    )
    await kernel.initialize()
    try:
        assert kernel.metadata_store is not None
        assert kernel._paragraph_store() is not None
        yield kernel
    finally:
        await kernel.shutdown()


def _enqueue(kernel: SDKMemoryKernel, text: str = "待补向量") -> str:
    store = kernel.metadata_store
    assert store is not None
    key = store.add_paragraph(content=text, source="test")
    store.enqueue_paragraph_vector_backfill(key)
    return key


async def _run(kernel: SDKMemoryKernel) -> dict[str, Any]:
    return await kernel.memory_runtime_admin(action="paragraph_backfill_once")


def _assert_pending(kernel: SDKMemoryKernel, key: str) -> None:
    store = kernel.metadata_store
    assert store is not None
    rows = store.fetch_paragraph_vector_backfill_batch()
    assert [(row["paragraph_hash"], row["retry_count"]) for row in rows] == [(key, 0)]
    assert kernel._paragraph_vector_backfill_counts()["running"] == 0


async def test_save_failure_then_restart_no_duplicate(tmp_path: Path, encoder: OfflineEncoder) -> None:
    async with _runtime(tmp_path) as kernel:
        key = _enqueue(kernel)
        # Fail a real filesystem write after the vector has been added in memory.
        blocked = kernel._vectors_root() / "embedding_inputs.json.tmp"
        blocked.mkdir(parents=True)
        try:
            with pytest.raises(OSError):
                await _run(kernel)
            _assert_pending(kernel, key)
        finally:
            blocked.rmdir()

    async with _runtime(tmp_path) as restarted:
        _assert_pending(restarted, key)
        assert (await _run(restarted))["done"] == 1
        assert (await _run(restarted))["processed"] == 0
        assert encoder.batch_calls == ["待补向量"]
    async with _runtime(tmp_path) as reopened:
        vectors = reopened._paragraph_store()
        assert vectors is not None and key in vectors
        assert reopened._paragraph_vector_backfill_counts()["done"] == 1
        assert (await _run(reopened))["processed"] == 0


async def test_rebuild_skip_preserves_queue_and_generation(tmp_path: Path, encoder: OfflineEncoder) -> None:
    async with _runtime(tmp_path) as kernel:
        _enqueue(kernel, "已保存")
        assert (await _run(kernel))["done"] == 1
        key = _enqueue(kernel)
        encoder.fingerprint = "incompatible"
        try:
            assert kernel._vector_rebuild_status()["vector_rebuild_required"]
            outcome = await _run(kernel)
            assert not outcome["success"] and outcome["done"] == 0
            _assert_pending(kernel, key)
            assert encoder.batch_calls == ["已保存"]
        finally:
            encoder.fingerprint = "test-vector-1"
        assert (await _run(kernel))["done"] == 1


async def test_cancel_release_and_recover_interrupted_running(tmp_path: Path, encoder: OfflineEncoder) -> None:
    async with _runtime(tmp_path) as kernel:
        key = _enqueue(kernel)
        encoder.release.clear()
        attempt = asyncio.create_task(_run(kernel))
        await asyncio.wait_for(encoder.entered.wait(), 3)
        assert kernel._paragraph_vector_backfill_counts()["running"] == 1
        other = await asyncio.wait_for(_run(kernel), 1)
        assert not other["processed"]
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt
        _assert_pending(kernel, key)
        assert kernel.metadata_store is not None
        # A power loss between claim and save leaves only this committed marker.
        kernel.metadata_store.mark_paragraph_vector_backfill_running([key])
        assert kernel._paragraph_vector_backfill_counts()["running"] == 1

    encoder.release.set()
    async with _runtime(tmp_path) as restarted:
        _assert_pending(restarted, key)
        assert (await _run(restarted))["done"] == 1
        assert (await _run(restarted))["processed"] == 0


async def test_periodic_failure_continues_next_tick(tmp_path: Path, encoder: OfflineEncoder) -> None:
    async with _runtime(tmp_path, interval=10) as kernel:
        key = _enqueue(kernel)
        blocked = kernel._vectors_root() / "embedding_inputs.json.tmp"
        blocked.mkdir(parents=True)
        try:
            await asyncio.wait_for(encoder.entered.wait(), 15)
            async with asyncio.timeout(5):
                while kernel._paragraph_vector_backfill_counts()["running"]:
                    await asyncio.sleep(0.02)
            _assert_pending(kernel, key)
            assert not kernel._background_tasks["paragraph_vector_backfill"].done()
        finally:
            blocked.rmdir()
        async with asyncio.timeout(15):
            while not kernel._paragraph_vector_backfill_counts()["done"]:
                await asyncio.sleep(0.02)
        assert encoder.batch_calls == ["待补向量"]
        assert not kernel._background_tasks["paragraph_vector_backfill"].done()


@pytest.mark.parametrize("sustained", [False, True])
async def test_background_yields_to_search_with_deadline(
    tmp_path: Path, encoder: OfflineEncoder, sustained: bool
) -> None:
    async with _runtime(tmp_path) as kernel:
        key = _enqueue(kernel)
        search = asyncio.create_task(kernel.search_memory(KernelSearchRequest(query="前台查找")))
        try:
            await asyncio.wait_for(encoder.search_entered.wait(), 3)
            batch = asyncio.create_task(kernel._run_paragraph_backfill_once(trigger="loop"))
            await asyncio.sleep(0.05)
            assert not encoder.entered.is_set()
            _assert_pending(kernel, key)
            if not sustained:
                encoder.search_release.set()
                result = await asyncio.wait_for(search, 3)
                assert "error" not in result
            assert (await asyncio.wait_for(batch, 3 if sustained else 0.8))["done"] == 1
            assert search.done() is not sustained
        finally:
            encoder.search_release.set()
            await search


async def test_generation_changes_mid_batch_cannot_ack(tmp_path: Path, encoder: OfflineEncoder) -> None:
    async with _runtime(tmp_path) as kernel:
        _enqueue(kernel, "首条")
        assert (await _run(kernel))["done"] == 1
        key = _enqueue(kernel)
        # The on-disk dimension changed after preflight. The regular persistence gate must also be honored.
        encoder.entered.clear()
        encoder.release.clear()
        batch = asyncio.create_task(_run(kernel))
        await asyncio.wait_for(encoder.entered.wait(), 3)
        path = kernel._vectors_root() / "vectors_metadata.json"
        original = path.read_bytes()
        try:
            path.write_text('{"dimension": 64}', encoding="utf-8")
            encoder.release.set()
            result = await batch
            assert not result["success"] and result["detail"] == "vector_persist_skipped"
            _assert_pending(kernel, key)
        finally:
            path.write_bytes(original)
        assert (await _run(kernel))["done"] == 1
        assert encoder.batch_calls == ["首条", "待补向量"]


async def test_shutdown_cancels_actual_loop_and_restart_retries(tmp_path: Path, encoder: OfflineEncoder) -> None:
    async with _runtime(tmp_path, interval=10) as kernel:
        key = _enqueue(kernel)
        encoder.release.clear()
        await asyncio.wait_for(encoder.entered.wait(), 15)
        assert kernel._paragraph_vector_backfill_counts()["running"] == 1
        loop = kernel._background_tasks["paragraph_vector_backfill"]
    assert loop.cancelled()
    encoder.release.set()
    async with _runtime(tmp_path) as restarted:
        _assert_pending(restarted, key)
        assert (await _run(restarted))["done"] == 1
        assert (await _run(restarted))["processed"] == 0


async def test_tuning_artifacts_only_on_request_in_kernel_root(
    tmp_path: Path, encoder: OfflineEncoder, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "working"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    root = tmp_path / "instance"
    async with _runtime(root) as kernel:
        target = kernel.data_dir / "artifacts" / "retrieval_tuning"
        assert not (cwd / "data").exists()
        assert not target.exists()
        manager = kernel.retrieval_tuning_manager
        assert manager is not None
        task = await manager.create_task({"llm_enabled": False, "rounds": 1})
        async with asyncio.timeout(5):
            while not (target / task["task_id"]).is_dir():
                await asyncio.sleep(0.01)
        assert not (cwd / "data").exists()
