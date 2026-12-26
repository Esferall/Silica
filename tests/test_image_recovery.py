"""Startup and concurrent use of image memory, with a deliberately slow disk read."""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from maibot_mcp.memory.a_memorix.core.image.asset_store import ImageAssetStore
from maibot_mcp.memory.a_memorix.core.image.embedder import HostImageEmbedder, _probe_png
from maibot_mcp.memory.a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel


def _kernel(root: Path) -> SDKMemoryKernel:
    return SDKMemoryKernel(plugin_root=root, config={"storage": {"data_dir": str(root / "memory")}})


@pytest.fixture(autouse=True)
def offline_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise ConnectionError("offline test")

    monkeypatch.setattr(HostImageEmbedder, "_request", unavailable)


async def _add(kernel: SDKMemoryKernel, index: int) -> dict[str, Any]:
    result = await kernel.image_memory(
        action="ingest", image_bytes=_probe_png((index, 30, 60)), chat_id="chat-1",
        external_ref=f"msg:{index}", user_statement=f"image {index}",
    )
    assert result["success"]
    return result


async def _seed(root: Path, count: int) -> list[dict[str, Any]]:
    kernel = _kernel(root)
    await kernel.initialize()
    try:
        return [await _add(kernel, i) for i in range(count)]
    finally:
        await kernel.shutdown()


class SlowRead:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.seen: list[str] = []
        original = ImageAssetStore._hash_file

        def read(path: Path) -> str:
            self.seen.append(path.name)
            if len(self.seen) == 1:
                self.entered.set()
                if not self.release.wait(15):
                    raise AssertionError("test never released the checksum read")
            return original(path)

        monkeypatch.setattr(ImageAssetStore, "_hash_file", staticmethod(read))


async def test_startup_allows_image_use_while_verifying(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old, other = await _seed(tmp_path, 2)
    folder = tmp_path / "memory/images/assets"
    orphan = folder / ("f" * 64 + ".png")
    orphan.write_bytes(b"orphan")
    slow = SlowRead(monkeypatch)
    kernel = _kernel(tmp_path)
    startup = asyncio.create_task(kernel.initialize())
    try:
        assert await asyncio.to_thread(slow.entered.wait, 5)
        done, _ = await asyncio.wait([startup], timeout=1)
        assert startup in done, "image checksum read blocked startup"
        await startup
        assert not orphan.exists()
        status = await kernel.image_memory(action="status")
        assert status["recovery"]["removed_files"] == 1
        assert status["recovery"]["verification"] == "running"
        await kernel.initialize()
        new = await asyncio.wait_for(_add(kernel, 3), 2)
        for item in (old, other, new):
            result = await kernel.image_memory(action="search", content_hash=item["content_hash"], chat_ids=["chat-1"])
            assert result["success"] and result["hits"][0]["asset_id"] == item["asset_id"]
            assert result["hits"][0]["match_kind"] == "exact_hash"
            assert result["hits"][0]["observations"]
        assert not (await kernel.image_memory(action="get", asset_id=new["asset_id"], chat_ids=["chat-2"]))["success"]
        slow.release.set()
        await asyncio.wait_for(kernel._background_tasks["image_verification"], 5)
        await kernel.initialize()
        await asyncio.sleep(0)
        assert sorted(slow.seen) == sorted(item["content_hash"] + ".png" for item in (old, other))
        assert (folder / (new["content_hash"] + ".png")).is_file()
        report = (await kernel.image_memory(action="status"))["recovery"]
        assert report["verification"] == "completed" and report["issues"] == []
    finally:
        slow.release.set()
        await startup
        await kernel.shutdown()


async def test_verification_reports_missing_and_corrupt_without_removing_assets(tmp_path: Path) -> None:
    good, bad, missing = await _seed(tmp_path, 3)
    folder = tmp_path / "memory/images/assets"
    broken = folder / (bad["content_hash"] + ".png")
    absent = folder / (missing["content_hash"] + ".png")
    broken.write_bytes(b"broken")
    absent.unlink()
    note = folder / "not-an-asset.txt"
    note.write_text("keep", encoding="utf8")
    kernel = _kernel(tmp_path)
    await kernel.initialize()
    try:
        await asyncio.wait_for(kernel._background_tasks["image_verification"], 5)
        report = (await kernel.image_memory(action="status"))["recovery"]
        assert report["verification"] == "completed" and report["checked"] == report["total"] == 3
        errors = {issue["storage_key"]: issue["error"] for issue in report["issues"]}
        assert set(errors) == {broken.name, absent.name, note.name}
        assert "校验和" in errors[broken.name] and "不存在" in errors[absent.name]
        assert broken.read_bytes() == b"broken" and note.read_text(encoding="utf8") == "keep"
        assert (await kernel.image_memory(action="get", asset_id=good["asset_id"]))["success"]
    finally:
        await kernel.shutdown()


async def test_verification_handles_deletion_and_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    items = await _seed(tmp_path, 3)
    slow = SlowRead(monkeypatch)
    kernel = _kernel(tmp_path)
    await kernel.initialize()
    try:
        assert await asyncio.to_thread(slow.entered.wait, 5)
        current = next(item for item in items if item["content_hash"] == Path(slow.seen[0]).stem)
        queued = next(item for item in items if item != current)
        deleted = await kernel.image_memory(action="delete_occurrence", occurrence_id=queued["occurrence_id"])
        assert deleted["asset_released"]
        replace = asyncio.create_task(kernel.image_memory(
            action="ingest", image_bytes=_probe_png((255, 0, 90)), chat_id="chat-1",
            external_ref=f"msg:{items.index(current)}",
        ))
        await asyncio.sleep(0)
        assert not replace.done()
        slow.release.set()
        new = await asyncio.wait_for(replace, 3)
        await asyncio.wait_for(kernel._background_tasks["image_verification"], 5)
        assert new["success"] and new["asset_id"] != current["asset_id"]
        assert (await kernel.image_memory(action="status"))["recovery"]["issues"] == []
        folder = tmp_path / "memory/images/assets"
        for removed in (current, queued):
            assert not (folder / (removed["content_hash"] + ".png")).exists()
        assert (folder / (new["content_hash"] + ".png")).is_file()
    finally:
        slow.release.set()
        await kernel.shutdown()


async def test_shutdown_drains_one_read_then_restart_rescans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed(tmp_path, 3)
    slow = SlowRead(monkeypatch)
    kernel = _kernel(tmp_path)
    await kernel.initialize()
    try:
        assert await asyncio.to_thread(slow.entered.wait, 5)
        check = kernel._background_tasks["image_verification"]
        stop = asyncio.create_task(kernel.shutdown())
        async with asyncio.timeout(3):
            while not check.cancelling():
                await asyncio.sleep(0.01)
        assert not stop.done() and kernel._runtime_writer_lock.held
    finally:
        slow.release.set()
    await asyncio.wait_for(stop, 5)
    assert check.cancelled() and not kernel._runtime_writer_lock.held and len(slow.seen) == 1
    await kernel.initialize()
    try:
        await asyncio.wait_for(kernel._background_tasks["image_verification"], 5)
        assert len(slow.seen) == 4 and len(set(slow.seen)) == 3
        report = (await kernel.image_memory(action="status"))["recovery"]
        assert report["verification"] == "completed" and report["checked"] == 3
    finally:
        await kernel.shutdown()
