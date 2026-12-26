"""Compare two staged memory trees offline. Only aggregate counters and equality checks leave scratch."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
import gc
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from typing import Any
from unittest.mock import AsyncMock, patch

PROBES = ("vector", "text", "fts", "person", "alias", "deleted", "image", "multi_scope_image", "denied_image")
CATEGORIES = ("app", "metadata", "assets", "vector_files", "fingerprints", "graph", "other", "retrieval")
MAX_SAMPLES = 6
APP_TABLES = {
    "messages": ("id", "session_id", "sender_id", "plain_text", "recalled", "domain"),
    "chat_sessions": ("session_id", "display_name"),
    "persons": (
        "person_id", "platform", "user_id", "nickname", "cardname", "aliases_json", "profile_summary",
        "person_name", "user_nickname", "group_cardname",
    ),
}
MEMORY_COUNTS = (
    "paragraphs", "relations", "episodes", "entities", "person_identities", "person_identity_aliases",
    "image_assets", "image_occurrences", "image_observations", "image_memory_links", "fact_claims",
    "fact_evidence", "graph_edge_relation_map", "paragraph_vector_backfill", "episode_paragraphs",
)


class InvalidSnapshot(Exception):
    """Only explicit, nonpersonal error codes may be reported."""


@dataclass
class Audit:
    signatures: dict[str, list[bytes]] = field(default_factory=lambda: {key: [] for key in CATEGORIES})
    issues: Counter[str] = field(default_factory=Counter)
    probes: Counter[str] = field(default_factory=lambda: Counter(dict.fromkeys(PROBES, 0)))
    result: dict[str, Any] = field(default_factory=dict)

    def compare(self, kind: str, value: Any) -> None:
        # Ephemeral digests are never included in output, even for filenames or opaque identifiers.
        self.signatures[kind].append(hashlib.sha256(repr(value).encode("utf-8")).digest())

    def probe(self, kind: str, value: Any) -> None:
        self.probes[kind] += 1
        self.compare("retrieval", (kind, value))


def _check_path(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise InvalidSnapshot("link_in_snapshot")


def _stage(root: Path, work: Path, audit: Audit) -> None:
    data = root / "data"
    origin = data / "a-memorix"
    for node in (root, data, origin):
        _check_path(node)
        if not node.is_dir():
            raise InvalidSnapshot("missing_source")
    if not (data / "app.sqlite3").is_file():
        raise InvalidSnapshot("missing_app_database")

    def copy(path: Path, category: str) -> None:
        _check_path(path)
        relative = path.relative_to(data)
        target = work / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            for sub in sorted(path.iterdir()):
                if sub.name.endswith("-shm"):
                    continue
                copy(sub, category)
            return
        if not path.is_file():
            raise InvalidSnapshot("invalid_snapshot_file")
        meta_sidecar = relative.as_posix() in {
            "a-memorix/metadata/metadata.db", "a-memorix/metadata/metadata.db-wal",
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with path.open("rb") as src, target.open("xb") as dst:
            while chunk := src.read(1024 * 1024):
                dst.write(chunk)
                if not meta_sidecar and category != "app":
                    digest.update(chunk)
        if not meta_sidecar and category != "app":
            audit.compare(category, (relative.as_posix(), digest.digest()))

    # Never copy project configuration, account stores, prompt history, imports or unrelated user content.
    for name in ("app.sqlite3", "app.sqlite3-wal"):
        path = data / name
        _check_path(path)
        if path.exists():
            copy(path, "app")
    audit.result["app_wal"] = (work / "app.sqlite3-wal").is_file()
    for name, category in {
        "metadata": "other", "vectors": "vector_files", "graph": "graph",
        "images/assets": "assets", "images/vectors": "vector_files", "summary_cursors.json": "other",
        "sparse": "other", "indexes": "other",
    }.items():
        if name.startswith("images/"):
            _check_path(origin / "images")
        path = origin / name
        _check_path(path)
        if path.exists():
            copy(path, category)


def _sqlite_snapshot(path: Path, audit: Audit, *, app: bool = False) -> None:
    kind = "app" if app else "metadata"
    if not path.is_file():
        raise InvalidSnapshot("missing_metadata_database")
    counts: dict[str, int] = {}
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise InvalidSnapshot("sqlite_integrity_failed")
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if app:
            names.intersection_update(APP_TABLES)
            if "messages" not in names:
                raise InvalidSnapshot("missing_messages")
        elif "paragraphs" not in names:
            raise InvalidSnapshot("missing_paragraphs")
        for table in sorted(names):
            if table.startswith("sqlite_"):
                continue
            quoted = '"' + table.replace('"', '""') + '"'
            fields = "*"
            if app:
                available = {row[1] for row in conn.execute(f"PRAGMA table_info({quoted})")}
                fields = ",".join(col for col in APP_TABLES[table] if col in available)
                if not fields:
                    raise InvalidSnapshot("unknown_app_schema")
            cursor = conn.execute(f"SELECT {fields} FROM {quoted}")
            # WAL checkpointing, page layout and row order may all differ between the two inputs.
            row_hashes = [hashlib.sha256(repr(row).encode("utf-8")).digest() for row in cursor]
            digest = hashlib.sha256()
            for value in sorted(row_hashes):
                digest.update(value)
            audit.compare(kind, (table, tuple(c[0] for c in cursor.description), len(row_hashes), digest.digest()))
            if app or table in MEMORY_COUNTS:
                counts[table] = len(row_hashes)
        if not app:
            counts["deleted_paragraphs"] = conn.execute("SELECT COUNT(*) FROM paragraphs WHERE is_deleted=1").fetchone()[0]
            checked = 0
            assets = path.parents[1] / "images" / "assets"
            for key, expected, size in conn.execute(
                "SELECT storage_key,content_hash,byte_size FROM image_assets WHERE status='active'"
            ):
                if Path(key).name != key or key in {"", ".", ".."} or ":" in key or "\\" in key or "/" in key:
                    raise InvalidSnapshot("invalid_asset_path")
                file = assets / key
                checked += 1
                if not file.is_file():
                    audit.issues["missing_original"] += 1
                    continue
                with file.open("rb") as src:
                    actual = hashlib.file_digest(src, "sha256").hexdigest()
                if file.stat().st_size != size or actual != expected:
                    audit.issues["bad_original"] += 1
            audit.result["assets_checked"] = checked
    audit.result["app_counts" if app else "memory_counts"] = counts


def _read_json(path: Path) -> dict[str, Any]:
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise InvalidSnapshot("invalid_manifest")
    return obj


def _vector_checks(memory: Path, audit: Audit) -> int:
    from maibot_mcp.memory.a_memorix.core.storage import VectorStore

    active = memory / "vectors"
    registered_hash = ""
    if (active / "active.json").exists():
        name = str(_read_json(active / "active.json").get("space_id") or "")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", name):
            raise InvalidSnapshot("invalid_vector_space")
        active = active / "spaces" / name
        if not active.is_dir():
            raise InvalidSnapshot("missing_vector_space")
        registry = active / "space.json"
        if registry.exists():
            entry = _read_json(registry)
            registered_hash = (entry.get("embedding_fingerprint") or {}).get("hash") or ""
            if entry.get("space_id") != name or hashlib.sha256(registered_hash.encode()).hexdigest() != name:
                audit.issues["space_fingerprint_mismatch"] += 1
        else:
            audit.issues["missing_space_manifest"] += 1
    ready = active / "dual_ready.json"
    manifest = _read_json(ready) if ready.is_file() else {}
    if ready.is_file() and (
        manifest.get("status") != "ready"
        or manifest.get("mode", "dual") != "dual"
        or int(manifest.get("paragraph_vectors") or 0) < 0
        or int(manifest.get("graph_vectors") or 0) < 0
    ):
        audit.issues["invalid_manifest_state"] += 1
    audit.result["dual_manifest"] = bool(manifest)
    audit.result["active_space"] = active != memory / "vectors"
    audit.result["vectors"] = []
    dimension = int(manifest.get("dimension") or 0)
    paths = [("paragraph", active / "paragraph"), ("graph", active / "graph"), ("single", active)]
    paths += [("image", path.parent) for path in sorted((memory / "images" / "vectors").rglob("vectors_metadata.json"))]
    for pool, directory in paths:
        meta_path = directory / "vectors_metadata.json"
        declared = int(manifest.get(pool + "_vectors") or 0)
        if not meta_path.exists():
            if declared or (directory / "vectors.bin").exists():
                audit.issues["missing_vector_metadata"] += 1
            continue
        meta = _read_json(meta_path)
        dim = int(meta.get("dimension") or 0)
        if not 0 < dim <= 65536:
            raise InvalidSnapshot("invalid_vector_dimension")
        fp = meta.get("embedding_fingerprint") or {}
        audit.compare("fingerprints", (pool, dim, fp))
        if pool != "image" and registered_hash and registered_hash != fp.get("hash"):
            audit.issues["space_fingerprint_mismatch"] += 1
        if pool != "image" and not dimension:
            dimension = dim
        if pool in {"paragraph", "graph"} and manifest:
            if dim != dimension or (manifest.get("embedding_fingerprint") or {}).get("hash") != fp.get("hash"):
                audit.issues["manifest_mismatch"] += 1
        # Metadata retains string keys for soft-deleted records, but tombstones hold integer vector IDs.
        known = set(meta.get("known_hashes", meta.get("ids", [])))
        tombstones = set(meta.get("deleted_ids", []))
        ids = sorted(k for k in known if not tombstones or VectorStore._generate_id(k) not in tombstones)
        if len(known) - len(ids) != len(tombstones):
            audit.issues["orphan_vector_tombstone"] += 1
        item = {"pool": pool, "dimension": dim, "count": len(ids), "deleted": len(tombstones),
                "fingerprinted": bool(fp.get("hash")),
                "manifest_count": declared if manifest and pool in {"paragraph", "graph"} else None}
        audit.result["vectors"].append(item)
        if len(known) < declared:
            audit.issues["fewer_vectors_than_manifest"] += 1
        if ids and not item["fingerprinted"]:
            audit.issues["missing_fingerprint"] += 1
        if not known:
            continue
        try:
            store = VectorStore(dimension=dim, data_dir=directory)
            store.load(expected_embedding_fingerprint=fp or None)
            if not store.warmup_index(force_train=False)["ok"]:
                audit.issues["vector_warmup_failed"] += 1
            if store.num_vectors != len(ids):
                audit.issues["vector_count_mismatch"] += 1
            samples = store.get_vectors(ids[:MAX_SAMPLES])
            if set(samples) != set(ids[:MAX_SAMPLES]):
                audit.issues["missing_vector_sample"] += 1
            for key, vector in samples.items():
                matches, _ = store.search(vector, k=3)
                if not matches:
                    audit.issues["vector_search_empty"] += 1
                else:
                    audit.probe("vector", (pool, key, tuple(matches)))
        except (OSError, ValueError, RuntimeError, KeyError):
            audit.issues["unreadable_vectors"] += 1
    return dimension or 1024


async def _probe_kernel(memory: Path, audit: Audit, dimension: int) -> None:
    from maibot_mcp.memory.a_memorix.core.image.embedder import HostImageEmbedder
    from maibot_mcp.memory.a_memorix.core.runtime import sdk_memory_kernel
    from maibot_mcp.memory.a_memorix.core.runtime.models import KernelSearchRequest

    kernel = sdk_memory_kernel.SDKMemoryKernel(plugin_root=memory.parent, config={
        "storage": {"data_dir": str(memory)}, "embedding": {"dimension": dimension},
        "retrieval": {"sparse": {"enabled": True}}, "episode": {"generation_enabled": False},
    })
    # Start the actual local search services without scheduling imports, generation or background workers.
    with (
        patch.object(kernel, "_start_background_tasks", new=AsyncMock()),
        patch.object(kernel, "_persist", return_value=False),
        patch.object(sdk_memory_kernel, "create_embedding_api_adapter", side_effect=ConnectionError("offline")),
        patch.object(HostImageEmbedder, "probe", new=AsyncMock(return_value={"available": False})),
    ):
        await kernel.initialize()
        try:
            store = kernel.metadata_store
            if store is None:
                raise InvalidSnapshot("no_metadata_store")
            rows = store.query(
                """SELECT hash,content,source,metadata FROM paragraphs
                   WHERE COALESCE(is_deleted,0)=0 AND source LIKE 'chat_summary:%'
                   ORDER BY hash LIMIT 128"""
            )
            for index, row in enumerate(rows):
                if index >= MAX_SAMPLES and audit.probes["person"] >= MAX_SAMPLES:
                    break
                chat = str(row["source"]).removeprefix("chat_summary:")
                if not chat:
                    continue
                if index < MAX_SAMPLES:
                    text = str(row["content"] or "")[:64].strip()
                    if text:
                        result = await kernel.search_memory(KernelSearchRequest(query=text, chat_id=chat, limit=6))
                        hits = [(hit.get("hash"), hit.get("content")) for hit in result.get("hits", [])]
                        if hits:
                            audit.probe("text", hits)
                        tokens = [t for t in store._tokenize_paragraph_for_fts(text).split() if t.isalnum()]
                        if tokens:
                            scope = kernel._get_search_hit_service()._resolve_retrieval_scope(chat)
                            ft = store.fts_search_tokenized_paragraphs_bm25(
                                '"' + max(tokens, key=len) + '"', limit=6, allowed_hashes=scope.paragraph_ids
                            )
                            if ft:
                                audit.probe("fts", [(h.get("hash"), h.get("content")) for h in ft])
                paragraph = store.get_paragraph(row["hash"]) or {}
                ids = (paragraph.get("metadata") or {}).get("person_ids") or []
                if not isinstance(ids, list) or not ids or audit.probes["person"] >= MAX_SAMPLES:
                    continue
                person = str(ids[0])
                found = await kernel.search_memory(KernelSearchRequest(mode="episode", person_id=person, chat_id=chat))
                matches = [(hit.get("episode_id"), hit.get("content")) for hit in found.get("hits", [])]
                if matches:
                    audit.probe("person", (person, matches))
            if rows and not audit.probes["text"]:
                audit.issues["no_text_hits"] += 1
            for row in store.query("SELECT DISTINCT alias FROM person_identity_aliases ORDER BY alias LIMIT 6"):
                found_alias = store.find_person_identities(row["alias"])
                if found_alias:
                    audit.probe("alias", sorted(i["person_id"] for i in found_alias))
            for row in store.query(
                "SELECT hash,source FROM paragraphs WHERE is_deleted=1 AND source LIKE 'chat_summary:%' ORDER BY hash LIMIT 6"
            ):
                chat = str(row["source"]).removeprefix("chat_summary:")
                scope = kernel._get_search_hit_service()._resolve_retrieval_scope(chat)
                if scope is not None and row["hash"] not in scope.paragraph_ids:
                    audit.probe("deleted", row["hash"])
                else:
                    audit.issues["deleted_visible"] += 1
            image = kernel.image_memory_runtime
            if image is None:
                raise InvalidSnapshot("no_image_runtime")
            samples = store.query(
                """SELECT a.asset_id,a.content_hash,a.storage_key,COUNT(DISTINCT o.chat_id) AS scopes
                   FROM image_assets a JOIN image_occurrences o ON a.asset_id=o.asset_id
                   WHERE a.status='active' AND o.status='active' AND o.scope_type='chat' AND o.chat_id!=''
                   GROUP BY a.asset_id ORDER BY scopes DESC,a.asset_id LIMIT 6"""
            )
            for sample in samples:
                asset = sample["asset_id"]
                scopes = store.query(
                    """SELECT DISTINCT chat_id FROM image_occurrences
                       WHERE asset_id=? AND status='active' AND scope_type='chat' AND chat_id!=''
                       ORDER BY chat_id LIMIT 3""", (asset,),
                )
                try:
                    original = image.asset_store.read_bytes(sample["storage_key"])
                except (OSError, ValueError):
                    audit.issues["original_unreadable"] += 1
                    continue
                multi = 0
                for scope_row in scopes:
                    chat = scope_row["chat_id"]
                    recalled = await kernel.image_memory(action="search", content_hash=sample["content_hash"], chat_ids=[chat])
                    visible = await kernel.image_memory(action="get", asset_id=asset, chat_ids=[chat])
                    found_image = next((h for h in recalled.get("hits", []) if h["asset_id"] == asset), None)
                    if not found_image or not visible.get("success") or sha256_bytes(original) != sample["content_hash"]:
                        audit.issues["original_recall_failed"] += 1
                        continue
                    occurrences = found_image["occurrences"]
                    if any(o["chat_id"] != chat and o["scope_type"] == "chat" for o in occurrences):
                        audit.issues["cross_scope_image"] += 1
                    audit.probe("image", (asset, chat, sorted(o["occurrence_id"] for o in occurrences),
                                          sorted(o["text"] for o in found_image["observations"])))
                    multi += 1
                if multi > 1:
                    audit.probe("multi_scope_image", asset)
                denied = await kernel.image_memory(action="get", asset_id=asset, chat_ids=["audit:outside"])
                if not denied.get("success"):
                    audit.probe("denied_image", asset)
                elif any(o["scope_type"] == "chat" for o in denied["occurrences"]):
                    audit.issues["cross_scope_image"] += 1
        finally:
            await kernel.shutdown()


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _forbid_network(event: str, args: tuple[Any, ...]) -> None:
    if event in {"socket.connect", "socket.sendto", "socket.getaddrinfo", "socket.bind", "socket.gethostbyname"}:
        raise PermissionError("offline")


async def _run(before: Path, after: Path, work: Path) -> dict[str, Any]:
    sys.addaudithook(_forbid_network)
    results: list[Audit] = []
    for root in (before, after):
        audit = Audit()
        with tempfile.TemporaryDirectory(dir=work) as name:
            staged = Path(name)
            _stage(root, staged, audit)
            memory = staged / "a-memorix"
            _sqlite_snapshot(staged / "app.sqlite3", audit, app=True)
            _sqlite_snapshot(memory / "metadata" / "metadata.db", audit)
            dimension = _vector_checks(memory, audit)
            await _probe_kernel(memory, audit, dimension)
            gc.collect()
        audit.result["probes"] = dict(audit.probes)
        audit.result["issues"] = dict(audit.issues)
        results.append(audit)
    first, second = results
    checks = {kind: first.signatures[kind] == second.signatures[kind] for kind in CATEGORIES}
    checks["issues"] = first.issues == second.issues
    return {
        "ok": all(checks.values()), "healthy": not first.issues and not second.issues,
        "offline": True, "checks": checks, "before": first.result, "after": second.result,
        "not_sampled": [key for key in PROBES if not first.probes[key] or not second.probes[key]],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("before", "after", "output"):
        parser.add_argument("--" + option, required=True, type=Path)
    options = parser.parse_args()
    for path in (options.before, options.after, options.output):
        for component in (path, *path.parents):
            _check_path(component)
    roots = [options.before.resolve(), options.after.resolve()]
    output = options.output.resolve()
    if roots[0].is_relative_to(roots[1]) or roots[1].is_relative_to(roots[0]):
        return 2
    if any(output.is_relative_to(r) for r in roots) or any(part.casefold() == "data" for part in output.parts):
        return 2
    # Accept detached copies only. Never use a working checkout as a source or a report directory.
    for folder in [*roots, output.parent]:
        if any((folder / marker).exists() for marker in ("src/maibot_mcp", ".git", ".venv", "pyproject.toml")):
            return 2
    output.parent.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    os.environ["OMP_NUM_THREADS"] = "1"
    logging.disable(logging.CRITICAL)
    report: dict[str, Any]
    with tempfile.TemporaryDirectory(prefix="audit-", dir=output.parent) as scratch:
        start = Path.cwd()
        os.chdir(scratch)
        for key in ("TEMP", "TMP", "TMPDIR", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"):
            os.environ[key] = scratch
        tempfile.tempdir = scratch
        try:
            with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stderr(sink), redirect_stdout(sink):
                report = asyncio.run(_run(roots[0], roots[1], Path(scratch)))
        except InvalidSnapshot as exc:
            report = {"ok": False, "error": str(exc)}
        except Exception as exc:
            report = {"ok": False, "error": "audit_failed", "kind": type(exc).__name__}
        finally:
            os.chdir(start)
        temporary = Path(scratch) / "result.json"
        temporary.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(output)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(2) from None
