"""Resident and bounded index modes must share a durable store and identical rankings."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

from fastapi.testclient import TestClient
import numpy as np
import pytest

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.maibot_importer import parse_maibot_bot_config_toml
from maibot_mcp.memory.a_memorix.core.storage.vector_store import VectorStore


def test_independent_index_budgets_survive_restart(tmp_path: Path) -> None:
    from maibot_mcp.webui.console import create_offline_app

    app = create_offline_app(ConfigManager(tmp_path))
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {app.state.webui_auth.token}"
        before = client.get("/api/config").json()["config"]["memory"]
        assert before["paragraph_index_cache_mib"] == before["graph_index_cache_mib"] == 0
        for key, value in (("graph_index_cache_mib", 7), ("paragraph_index_cache_mib", 13),
                           ("graph_index_cache_mib", 0)):
            result = client.put("/api/config", json={"patch": {"memory": {key: value}}})
            assert result.status_code == 200 and result.json()["ok"]
            before[key] = value
            assert ConfigManager(tmp_path).config.memory.model_dump(mode="json") == before


def test_budget_import_only_when_explicit() -> None:
    section = "[a_memorix.embedding]\ndimension = 4096\n"
    original, _, _ = parse_maibot_bot_config_toml(section)
    assert "paragraph_index_cache_mib" not in original["memory"]
    assert "graph_index_cache_mib" not in original["memory"]
    updated, _, _ = parse_maibot_bot_config_toml(section + "paragraph_index_cache_mib=16\ngraph_index_cache_mib=0\n")
    assert updated["memory"]["paragraph_index_cache_mib"] == 16
    assert updated["memory"]["graph_index_cache_mib"] == 0


def _snapshot(directory: Path) -> dict[str, str]:
    return {path.name: sha256(path.read_bytes()).hexdigest() for path in directory.iterdir() if path.is_file()}


def test_legacy_no_digest_never_rewrites_and_bidirectional_reopen(tmp_path: Path) -> None:
    directory = tmp_path / "paragraph"
    keys = [sha256(str(i).encode()).hexdigest() for i in range(192)]
    vectors = np.random.default_rng(53).normal(size=(len(keys), 32)).astype(np.float32)
    store = VectorStore(32, data_dir=directory)
    store.add(vectors, keys)
    assert store.warmup_index(force_train=True)["trained"]
    store.save()
    meta_path = directory / "vectors_metadata.json"
    meta = json.loads(meta_path.read_text("utf8"))
    meta.pop("index_sha256", None)
    meta_path.write_text(json.dumps(meta), encoding="utf8")
    before = _snapshot(directory)
    queries = vectors[::21]
    expected = [store.search(v, k=9) for v in queries]
    for budget in (0, 1, 0, 4):
        other = VectorStore(32, data_dir=directory, index_cache_mib=budget)
        other.load()
        assert other.index_cache_bytes == budget * 1024**2
        assert (type(other._index).__name__ == "WindowedSQ8") == bool(budget)
        assert other.search_batch(queries, k=9) == expected
        assert other.search_batch(queries[::-1], k=9) == expected[::-1]
        assert _snapshot(directory) == before
    other.delete([keys[0]])
    other.add(vectors[:1], ["fresh"])
    other.save()
    restored = VectorStore(32, data_dir=directory)
    restored.load()
    assert restored.search(vectors[0], k=1)[0] == ["fresh"]
    assert keys[0] not in restored.search(vectors[0], k=10)[0]
    assert restored.num_vectors == len(keys)


def test_real_budget_overflow_and_scoped_batch(tmp_path: Path) -> None:
    # 1152 * 1024 SQ8 bytes exceed one MiB without modifying block-size constants.
    directory = tmp_path / "vectors"
    rng = np.random.default_rng(67)
    vectors = rng.standard_normal((1152, 1024), dtype=np.float32)
    keys = [sha256(str(i).encode()).hexdigest() for i in range(len(vectors))]
    native = VectorStore(1024, data_dir=directory)
    native.add(vectors, keys)
    assert native.warmup_index(force_train=True)["trained"]
    native.save()
    before = _snapshot(directory)
    bounded = VectorStore(1024, data_dir=directory, index_cache_mib=1)
    bounded.load()
    assert type(bounded._index).__name__ == "WindowedSQ8"
    queries = vectors[::170]
    for scope in (None, keys[::17], keys[1:], [], keys[:6], None):
        hits = bounded.search_batch(queries, k=8, allowed_ids=scope)
        assert hits == [native.search(q, k=8, allowed_ids=scope) for q in queries]
        if scope is not None:
            assert all(set(ids).issubset(scope) for ids, _ in hits)
    assert _snapshot(directory) == before


def test_negative_index_cache_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        VectorStore(32, data_dir=tmp_path, index_cache_mib=-1)


def test_failed_windowed_commit_keeps_native_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.memory.a_memorix.core.storage.windowed_sq8 import WindowedSQ8

    vectors = np.random.default_rng(78).standard_normal((128, 32), dtype=np.float32)
    bounded = VectorStore(32, data_dir=tmp_path, index_cache_mib=1)
    bounded.add(vectors, [f"k{i}" for i in range(len(vectors))])
    assert bounded.warmup_index(force_train=True)["trained"]
    bounded.save()
    before = _snapshot(tmp_path)
    bounded.add(-vectors[:1], ["new"])

    def fail_reopen(*args: object) -> None:
        raise OSError("temporary index unreadable")

    with monkeypatch.context() as patch:
        patch.setattr(WindowedSQ8, "open", fail_reopen)
        with pytest.raises(OSError, match="temporary index unreadable"):
            bounded.save()
    # The uncommitted delta is an open TemporaryFile, which is exclusive on Windows.
    # Check both published files and the pending update before retrying.
    for name in ("vectors.index", "vectors_metadata.json"):
        assert sha256((tmp_path / name).read_bytes()).hexdigest() == before[name]
    assert bounded.search(-vectors[0], k=1)[0] == ["new"]
    bounded.save()
    assert _snapshot(tmp_path).keys() == before.keys()
    native = VectorStore(32, data_dir=tmp_path)
    native.load()
    assert native.search(-vectors[0], k=1)[0] == ["new"]
    assert native.num_vectors == 129


def test_large_metadata_keeps_all_ids_and_filter_scope(tmp_path: Path) -> None:
    from maibot_mcp.memory.a_memorix.core.storage.packed_hashes import PackedHashSet

    # The actual 512 KiB boundary falls in the ID list. Include zero bytes at both ends.
    keys = [f"{i:064x}" for i in range(8192)]
    vectors = np.random.default_rng(49).standard_normal((len(keys), 32), dtype=np.float32)
    native = VectorStore(32, data_dir=tmp_path)
    native.add(vectors, keys)
    assert native.warmup_index(force_train=True)["trained"]
    native.save()
    before = _snapshot(tmp_path)
    bounded = VectorStore(32, data_dir=tmp_path, index_cache_mib=1)
    bounded.load()
    assert isinstance(bounded._known_hashes, PackedHashSet)
    assert set(bounded._known_hashes) == set(keys)
    scope = [keys[i] for i in (0, 255, 256, 4095, 4096, 8191)]
    for key, query in zip(scope, vectors[[0, 255, 256, 4095, 4096, 8191]], strict=True):
        result = bounded.search(query, k=3, allowed_ids=scope)
        assert result == native.search(query, k=3, allowed_ids=scope)
        assert result[0][0] == key
    assert _snapshot(tmp_path) == before
