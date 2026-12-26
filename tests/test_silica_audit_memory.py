"""The audit reads throwaway snapshots only, including a live WAL copy, never an account."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from typing import Any

import numpy as np
import pytest

from maibot_mcp.memory.a_memorix.core.image.embedder import HostImageEmbedder, _probe_png
from maibot_mcp.memory.a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel

SCRIPT = Path(__file__).parents[1] / "scripts" / "audit_memory_snapshot.py"
SECRET = "SamplePrivateCanary7600"
PID = "qq:39265519"
CHAT = "qq:group:87287492"


def _manifest(root: Path) -> dict[Path, str]:
    return {p.relative_to(root): sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}


def _audit(before: Path, after: Path, output: Path, *, ok: bool) -> dict[str, Any]:
    before_files, after_files = _manifest(before), _manifest(after)
    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--before", str(before), "--after", str(after), "--output", str(output)],
        capture_output=True, timeout=90, check=False, cwd=output.parent,
    )
    assert _manifest(before) == before_files and _manifest(after) == after_files
    report = output.read_text(encoding="utf-8") if output.exists() else ""
    for secret in (SECRET, CHAT, PID, "39265519", "87287492", str(before), str(after)):
        assert secret not in report and secret.encode() not in result.stdout + result.stderr
    assert report, result.returncode
    payload = json.loads(report)
    assert (result.returncode == 0) == ok, payload
    assert payload["ok"] == ok
    return payload


async def _make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    from maibot_mcp.memory.a_memorix.core.embedding.api_adapter import EmbeddingAPIAdapter

    async def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("offline")

    monkeypatch.setattr(HostImageEmbedder, "_request", unavailable)
    monkeypatch.setattr(EmbeddingAPIAdapter, "_detect_dimension", unavailable)
    monkeypatch.setattr(EmbeddingAPIAdapter, "get_embedding_fingerprint",
                        lambda *args, **kwargs: {"hash": SECRET, "source": "observed", "dimension": 32})
    before, after = tmp_path / "old-copy", tmp_path / "next-copy"
    memory = before / "data" / "a-memorix"
    kernel = SDKMemoryKernel(plugin_root=before, config={
        "storage": {"data_dir": str(memory)}, "embedding": {"dimension": 32},
        "episode": {"generation_enabled": False}, "retrieval": {"sparse": {"enabled": False}},
    })
    await kernel.initialize()
    try:
        store = kernel.metadata_store
        assert store is not None
        source = "chat_summary:" + CHAT
        meta = {"person_ids": [PID], "chat_id": CHAT}
        key = store.add_paragraph("天文台观星记录" + SECRET, metadata=meta, source=source)
        deleted = store.add_paragraph("曾经删除" + SECRET, metadata=meta, source=source)
        store.mark_as_deleted([deleted], "paragraph", reason="fixture")
        store.observe_person_identity(platform="qq", user_id=PID[3:], person_id=PID, aliases=[SECRET])
        store.upsert_episode({
            "episode_id": SECRET, "source": source, "title": "天文台", "summary": SECRET, "evidence_ids": [key],
        })
        store.bind_episode_paragraphs(SECRET, [key])
        vectors = kernel._paragraph_store()
        assert vectors is not None
        vectors.add(vectors=np.ones((1, 32), dtype=np.float32), ids=[key])
        for index, chat in enumerate([CHAT, "qq:private:39265519"]):
            added = await kernel.image_memory(
                action="ingest", image_bytes=_probe_png((17, 40, 80)), chat_id=chat, external_ref=f"r{index}",
                user_statement=SECRET + chat,
            )
            assert added["success"]
    finally:
        await kernel.shutdown()
    # The --before side is a cold, byte-for-byte snapshot taken while its WAL contained the only message.
    source_db = tmp_path / "simulated-app.sqlite3"
    conn = sqlite3.connect(source_db)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, plain_text TEXT)")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO messages VALUES (1, ?, ?)", (CHAT, SECRET))
        conn.commit()
        for suffix in ["", "-wal"]:
            shutil.copyfile(str(source_db) + suffix, before / "data" / ("app.sqlite3" + suffix))
    finally:
        conn.close()
    shutil.copytree(before, after)
    (after / "data" / "app.sqlite3-wal").unlink()
    shutil.copyfile(source_db, after / "data" / "app.sqlite3")
    return before, after


async def test_snapshot_offline_equivalence_and_tamper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before, after = await _make(tmp_path, monkeypatch)
    report = _audit(before, after, tmp_path / "audit.json", ok=True)
    assert report["before"]["app_counts"]["messages"] == 1
    assert report["before"]["app_wal"]
    assert not report["after"]["app_wal"]
    for probe in ("person", "text", "alias", "deleted", "image", "multi_scope_image", "denied_image", "vector"):
        assert report["after"]["probes"][probe] > 0, report
    assert report["after"]["vectors"][0]["dimension"] == 32
    assert report["after"]["vectors"][0]["fingerprinted"]
    assert report["after"]["assets_checked"] == 1
    assert report["healthy"], report

    root = after / "data" / "a-memorix"
    next((root / "images" / "assets").glob("*.png")).write_bytes(b"changed")
    meta = next((root / "vectors").rglob("vectors_metadata.json"))
    document = json.loads(meta.read_text(encoding="utf-8"))
    document["embedding_fingerprint"]["hash"] = "changed"
    meta.write_text(json.dumps(document), encoding="utf-8")
    with sqlite3.connect(root / "metadata" / "metadata.db") as db:
        db.execute("DELETE FROM person_identity_aliases")
        db.execute("UPDATE paragraphs SET is_deleted=0")
    db.close()
    damaged = _audit(before, after, tmp_path / "changed.json", ok=False)
    assert not damaged["checks"]["assets"]
    assert not damaged["checks"]["vector_files"]
    assert not damaged["checks"]["metadata"]
    assert not damaged["checks"]["retrieval"]


async def test_snapshot_does_not_write_to_input_or_log_personal_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before, after = await _make(tmp_path, monkeypatch)
    before_files = _manifest(before)
    unsafe = before / "report.json"
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--before", str(before), "--after", str(after), "--output", str(unsafe)],
        capture_output=True, check=False, cwd=tmp_path, timeout=30,
    )
    assert proc.returncode != 0 and not unsafe.exists()
    assert _manifest(before) == before_files
    (after / "data" / "a-memorix" / "vectors" / "active.json").write_text(
        json.dumps({"space_id": "../" + SECRET}), encoding="utf-8"
    )
    failed = _audit(before, after, tmp_path / "invalid.json", ok=False)
    assert failed["error"] == "invalid_vector_space"



async def test_dual_manifest_inventory_and_active_fingerprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.memory.a_memorix.core.storage import VectorStore
    from scripts import audit_memory_snapshot as audit

    before, _ = await _make(tmp_path, monkeypatch)
    original = _manifest(before)
    scratch = tmp_path / "scratch"
    staged = audit.Audit()
    audit._stage(before, scratch, staged)
    audit._sqlite_snapshot(scratch / "app.sqlite3", staged, app=True)
    memory = scratch / "a-memorix"
    audit._sqlite_snapshot(memory / "metadata" / "metadata.db", staged)
    assert staged.result["app_counts"]["messages"] == 1
    assert staged.result["assets_checked"] == 1 and not staged.issues
    fp = {"hash": SECRET, "source": "observed", "dimension": 32}
    name = sha256(SECRET.encode()).hexdigest()
    active = memory / "vectors" / "spaces" / name
    active.mkdir(parents=True, exist_ok=True)
    (memory / "vectors" / "active.json").write_text(json.dumps({"space_id": name}), encoding="utf-8")
    registry = active / "space.json"
    registry.write_text(json.dumps({"space_id": name, "embedding_fingerprint": fp}), encoding="utf-8")
    ready = active / "dual_ready.json"
    manifest: dict[str, Any] = {
        "status": "ready", "version": 1, "mode": "dual", "dimension": 32,
        "paragraph_vectors": 1, "graph_vectors": 1, "embedding_fingerprint": fp,
    }
    ready.write_text(json.dumps(manifest), encoding="utf-8")
    for pool in ("paragraph", "graph"):
        index = VectorStore(dimension=32, data_dir=active / pool)
        keys = [SECRET + pool]
        assert index.add(vectors=np.ones((1, 32), dtype=np.float32), ids=keys) == 1
        index.save(embedding_fingerprint=fp)
        assert (active / pool / "vectors_metadata.json").is_file()
    assert audit._vector_checks(memory, staged) == 32
    assert not staged.issues and staged.probes["vector"] == 2
    assert staged.result["dual_manifest"] and staged.result["active_space"]
    assert len(staged.result["vectors"]) == 2

    corrupt = audit.Audit()
    manifest.update(status="incomplete", dimension=64, graph_vectors=2)
    ready.write_text(json.dumps(manifest), encoding="utf-8")
    registry.write_text(json.dumps({"space_id": name, "embedding_fingerprint": {"hash": "wrong"}}), encoding="utf-8")
    audit._vector_checks(memory, corrupt)
    assert corrupt.issues["manifest_mismatch"] == 2
    assert corrupt.issues["fewer_vectors_than_manifest"] == 1
    assert corrupt.issues["invalid_manifest_state"] == 1
    assert corrupt.issues["space_fingerprint_mismatch"] > 0
    assert _manifest(before) == original



def test_reject_runtime_roots_and_nested_inputs(tmp_path: Path) -> None:
    before, after = tmp_path / "working-project", tmp_path / "isolated"
    (before / "src" / "maibot_mcp").mkdir(parents=True)
    after.mkdir()
    for left, right in ((before, after), (after, before), (after, after / "nested")):
        out = tmp_path / "forbidden-report.json"
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--before", str(left), "--after", str(right), "--output", str(out)],
            capture_output=True, check=False, cwd=tmp_path, timeout=30,
        )
        assert proc.returncode == 2 and not out.exists()
        assert not proc.stderr and not proc.stdout



def test_image_vector_inventory_respects_integer_tombstones(tmp_path: Path) -> None:
    from maibot_mcp.memory.a_memorix.core.image.fingerprints import build_image_embedding_fingerprint
    from maibot_mcp.memory.a_memorix.core.storage import VectorStore
    from scripts import audit_memory_snapshot as audit

    fp = build_image_embedding_fingerprint(model="offline", provider="fixture", dimension=32, preprocess_version="v1")
    path = tmp_path / "images" / "vectors" / fp["hash"].removeprefix("sha256:")[:24]
    vectors = VectorStore(dimension=32, data_dir=path)
    ids = [SECRET + "first", SECRET + "second"]
    assert vectors.add(vectors=np.eye(2, 32, dtype=np.float32), ids=ids) == 2
    assert vectors.delete(ids[:1]) == 1
    vectors.save(embedding_fingerprint=fp)
    obs = audit.Audit()
    audit._vector_checks(tmp_path, obs)
    assert not obs.issues
    assert obs.probes["vector"] == 1
    item, = obs.result["vectors"]
    assert item["pool"] == "image" and item["count"] == 1 and item["deleted"] == 1


def test_snapshot_detects_current_person_profile_change(tmp_path: Path) -> None:
    from scripts import audit_memory_snapshot as audit

    db = tmp_path / "profile.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE persons (person_id TEXT PRIMARY KEY, nickname TEXT, cardname TEXT, profile_summary TEXT)")
        conn.execute("INSERT INTO persons VALUES ('qq:111111', '旅人', '夜行', '观察星空')")
    conn.close()
    baseline = audit.Audit()
    audit._sqlite_snapshot(db, baseline, app=True)
    previous = baseline.signatures["app"]
    for field in ("nickname", "cardname", "profile_summary"):
        with sqlite3.connect(db) as conn:
            conn.execute(f"UPDATE persons SET {field} = ?", (SECRET,))
        conn.close()
        current = audit.Audit()
        audit._sqlite_snapshot(db, current, app=True)
        assert current.signatures["app"] != previous, field
        assert SECRET not in repr(current.result)
        previous = current.signatures["app"]
