"""Immutable release staging, commit-pinned market fetch, and atomic activation for SDK v2 plugins."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Set, Tuple
from uuid import uuid4

import asyncio
import io
import json
import posixpath
import re
import shutil
import tarfile
import time

from maibot_mcp.core.logging import get_logger

from .contracts import InstalledPluginRecord, PluginHostPolicy
from .sdk_worker_client import SdkPluginWorker, WorkerHandshake, ensure_plugin_venv_sync

if TYPE_CHECKING:
    from .manager import PluginRuntimeManager

logger = get_logger("plugin_runtime.deployment")

_PLUGIN_ID_SAFE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_PUBLIC_SNAPSHOT_HIDDEN_KEYS = frozenset({"backup_dir", "install_dir", "venv_dir"})


def read_manifest_sync(src_dir: Path) -> Dict[str, Any]:
    """Read and parse a plugin's _manifest.json (or manifest.json)."""
    mf = src_dir / "_manifest.json"
    if not mf.is_file():
        mf = src_dir / "manifest.json"
    if not mf.is_file():
        raise FileNotFoundError(f"插件目录缺少 _manifest.json: {src_dir}")
    return json.loads(mf.read_text(encoding="utf-8"))


def safe_extract_tarball_sync(raw_bytes: bytes, dest_dir: Path) -> Path:
    """Safely extract a plugin tar.gz archive into dest_dir, stripping a single top-level dir and blocking traversal."""
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz") as tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        if not members:
            raise ValueError("压缩包内未找到任何文件")
        if len(members) > 1000:
            raise ValueError("压缩包文件数量超出安全上限 (1000)")
        norm_names = [posixpath.normpath(m.name).lstrip("/") for m in members]
        top_prefixes = {n.split("/", 1)[0] for n in norm_names if "/" in n}
        strip_prefix = (
            (next(iter(top_prefixes)) + "/")
            if (len(top_prefixes) == 1 and all("/" in n for n in norm_names))
            else ""
        )
        total_bytes = 0
        for member, norm in zip(members, norm_names, strict=True):
            rel = norm[len(strip_prefix) :] if strip_prefix and norm.startswith(strip_prefix) else norm
            rel_norm = posixpath.normpath(rel).lstrip("/")
            if not rel_norm or rel_norm.startswith("..") or "/../" in f"/{rel_norm}/":
                raise ValueError(f"压缩包包含非法路径: {member.name}")
            total_bytes += int(member.size)
            if total_bytes > 32 * 1024 * 1024:
                raise ValueError("压缩包解压总大小超出 32MB 上限")
            target = (dest_dir / rel_norm).resolve()
            if not str(target).startswith(str(dest_dir.resolve())):
                raise ValueError(f"路径越界: {member.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            fobj = tf.extractfile(member)
            if fobj is not None:
                target.write_bytes(fobj.read())
    return dest_dir


def extract_resolved_commit(detail: Dict[str, Any], target_ref: str) -> str:
    """Extract the immutable 40-char commit SHA corresponding to the chosen release, if declared."""
    releases = detail.get("releases")
    if not isinstance(releases, dict):
        return ""
    direct = str(releases.get("resolved_commit") or "").strip().lower()
    if _COMMIT_SHA_RE.match(direct):
        return direct
    versions = releases.get("versions")
    if not isinstance(versions, list):
        return ""
    rec_ver = str(releases.get("recommended_version") or "").strip()
    for item in versions:
        if not isinstance(item, dict):
            continue
        tag = str(item.get("tag") or "").strip()
        ver = str(item.get("version") or "").strip()
        commit = str(item.get("commit") or "").strip().lower()
        if commit and ((target_ref and tag == target_ref) or (rec_ver and ver == rec_ver)):
            return commit
    return ""


def make_release_id(version: str, *, resolved_commit: str = "", archive_sha256: str = "") -> str:
    """Create a unique, filesystem-safe immutable release identifier."""
    safe_ver = re.sub(r"[^a-zA-Z0-9._-]+", "_", version.strip() or "0.0.0")[:24]
    pin = (resolved_commit or archive_sha256).strip()[:8]
    tag = f"{safe_ver}_{pin}" if pin else safe_ver
    return f"rel_{int(time.time())}_{tag}_{uuid4().hex[:6]}"


def resolve_venv_dir(plugins_root: Path, rec: InstalledPluginRecord) -> Path:
    """Resolve the isolated venv directory bound to a specific plugin release."""
    if rec.venv_dir.strip():
        return Path(rec.venv_dir.strip())
    if rec.release_id.strip():
        return plugins_root / rec.plugin_id / "releases" / rec.release_id.strip() / ".venv"
    if rec.install_dir.strip():
        install_p = Path(rec.install_dir.strip())
        legacy_default_src = plugins_root / rec.plugin_id / "src"
        if install_p.resolve(strict=False) != legacy_default_src.resolve(strict=False):
            safe_tag = re.sub(r"[^a-zA-Z0-9._-]+", "_", install_p.name or "backup")[:40]
            return plugins_root / rec.plugin_id / "releases" / f"legacy_{safe_tag}" / ".venv"
    return plugins_root / rec.plugin_id / ".venv"


def snapshot_from_record(rec: InstalledPluginRecord, *, plugins_root: Path) -> Dict[str, Any]:
    """Capture an immutable release snapshot suitable for atomic rollback."""
    venv_path = resolve_venv_dir(plugins_root, rec)
    return {
        "release_id": rec.release_id,
        "install_dir": rec.install_dir,
        "venv_dir": str(venv_path),
        "backup_dir": rec.install_dir,
        "version": rec.version,
        "name": rec.name,
        "description": rec.description,
        "author": rec.author,
        "source": rec.source,
        "source_ref": rec.source_ref,
        "repository_url": rec.repository_url,
        "target_ref": rec.target_ref,
        "resolved_commit": rec.resolved_commit,
        "archive_url": rec.archive_url,
        "archive_sha256": rec.archive_sha256,
        "capabilities": list(rec.capabilities),
        "installed_at": rec.installed_at,
        "updated_at": rec.updated_at,
    }


def sanitize_public_snapshot(prev_snap: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(prev_snap, dict):
        return None
    return {k: v for k, v in prev_snap.items() if k not in _PUBLIC_SNAPSHOT_HIDDEN_KEYS}


def make_history_entry(
    *,
    action: str,
    version: str,
    from_version: str = "",
    source: str = "",
    repository_url: str = "",
    target_ref: str = "",
    resolved_commit: str = "",
    archive_sha256: str = "",
    timestamp: float,
) -> Dict[str, Any]:
    return {
        "action": action,
        "version": version,
        "from_version": from_version,
        "source": source,
        "repository_url": repository_url,
        "target_ref": target_ref,
        "resolved_commit": resolved_commit,
        "archive_sha256": archive_sha256,
        "timestamp": timestamp,
    }


def snapshot_src_dir(snap: Dict[str, Any]) -> str:
    return str(snap.get("install_dir") or snap.get("backup_dir") or "").strip()


def can_rollback_record(rec: InstalledPluginRecord) -> bool:
    if rec.kind != "sdk_v2" or not isinstance(rec.previous_snapshot, dict):
        return False
    sdir = snapshot_src_dir(rec.previous_snapshot)
    return bool(sdir and Path(sdir).is_dir())


def stage_release_from_dir_sync(
    plugins_root: Path,
    plugin_id: str,
    source_dir: Path,
    release_id: str,
) -> Tuple[Path, Path, Path]:
    """Copy plugin source into an immutable releases/<release_id>/src directory."""
    release_dir = plugins_root / plugin_id / "releases" / release_id
    src_dir = release_dir / "src"
    venv_dir = release_dir / ".venv"
    release_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source_dir,
        src_dir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv", "*.pyc"),
    )
    return release_dir, src_dir, venv_dir


def prune_obsolete_releases_sync(
    plugins_root: Path,
    plugin_id: str,
    *,
    keep_release_ids: Set[str],
    keep_dirs: Set[Path],
) -> None:
    """Remove superseded immutable release directories and obsolete legacy backups."""
    plugin_dir = plugins_root / plugin_id
    resolved_keep = {p.resolve() for p in keep_dirs if p.exists()}

    releases_root = plugin_dir / "releases"
    if releases_root.is_dir():
        for child in list(releases_root.iterdir()):
            if child.name in keep_release_ids:
                continue
            child_resolved = child.resolve()
            if any(k == child_resolved or child_resolved in k.parents for k in resolved_keep):
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)

    backups_root = plugin_dir / "backups"
    if backups_root.is_dir():
        for child in list(backups_root.iterdir()):
            child_resolved = child.resolve()
            if any(k == child_resolved or child_resolved in k.parents for k in resolved_keep):
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)


async def spawn_verified_sdk_worker(
    manager: "PluginRuntimeManager",
    rec: InstalledPluginRecord,
) -> Tuple[SdkPluginWorker, WorkerHandshake]:
    """Prepare the release's isolated venv (if needed) and start a handshake-verified SdkPluginWorker."""
    src_dir = Path(rec.install_dir)
    if not src_dir.is_dir():
        raise FileNotFoundError(f"插件源码目录不存在: {src_dir}")
    manifest = await asyncio.to_thread(read_manifest_sync, src_dir)
    deps = manifest.get("dependencies") if isinstance(manifest.get("dependencies"), list) else []
    py_override = manager._sdk_python_overrides.get(rec.plugin_id)
    if py_override is not None:
        py_exe = py_override
    else:
        venv_dir = resolve_venv_dir(manager.plugins_root, rec)
        py_exe = await asyncio.to_thread(
            ensure_plugin_venv_sync,
            plugin_dir=src_dir,
            venv_dir=venv_dir,
            manifest_dependencies=deps,
        )

    worker = SdkPluginWorker(
        plugin_id=rec.plugin_id,
        plugin_dir=src_dir,
        data_dir=manager._plugin_data_dir(rec.plugin_id),
        runtime_dir=manager._plugin_runtime_dir(rec.plugin_id),
        python_executable=py_exe,
        cap_handler=lambda call_id, cap, args: manager._handle_sdk_capability(rec.plugin_id, call_id, cap, args),
    )
    try:
        hs = await worker.start()
    except Exception:
        await worker.stop()
        raise
    return worker, hs


async def activate_sdk_release(
    manager: "PluginRuntimeManager",
    cand_rec: InstalledPluginRecord,
    *,
    is_new_release: bool,
    action_label: str,
    candidate_release_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Atomically verify, commit registry, and cut over an SDK v2 plugin release.

    Caller MUST hold `manager._lock`.
    Invariant: the active worker, active src, active venv, registry.json, and tool catalog are NEVER
    modified until the candidate worker passes startup handshake AND registry.json commits cleanly.
    """
    pid = cand_rec.plugin_id
    prev = manager._records.get(pid)
    prev_copy = InstalledPluginRecord.from_dict(prev.to_dict()) if prev is not None else None
    prev_worker = manager._sdk_workers.get(pid)

    cand_worker: Optional[SdkPluginWorker] = None
    hs: Optional[WorkerHandshake] = None
    cfg_path: Optional[Path] = None
    created_initial_config = False

    async def _cleanup_failed_candidate() -> None:
        if cand_worker is not None:
            try:
                await cand_worker.stop()
            except Exception:
                pass
        if created_initial_config and cfg_path is not None and cfg_path.is_file():
            try:
                await asyncio.to_thread(cfg_path.unlink, True)
            except Exception:
                pass
        if is_new_release and candidate_release_dir is not None and candidate_release_dir.exists():
            await asyncio.to_thread(shutil.rmtree, candidate_release_dir, True)

    # Phase 1: Prepare isolated venv and verify worker startup BEFORE touching active state or registry.
    if cand_rec.enabled:
        try:
            cand_worker, hs = await spawn_verified_sdk_worker(manager, cand_rec)
        except Exception as exc:
            await _cleanup_failed_candidate()
            if prev_copy is not None:
                if action_label == "rollback":
                    raise ValueError(
                        f"回滚至 v{cand_rec.version} 启动失败，已恢复原版本 v{prev_copy.version}: {exc}"
                    ) from exc
                raise ValueError(
                    f"升级插件 {pid} 启动验证失败，已自动回滚至 v{prev_copy.version}: {exc}"
                ) from exc
            raise

    # Phase 1.5: Write initial config BEFORE committing registry.json so any config I/O error
    # rolls back cleanly without splitting registry/memory from the active worker.
    if cand_rec.enabled and cand_worker is not None and hs is not None:
        try:
            cfg_path = manager._plugin_config_path(pid)
            if not cfg_path.is_file() and hs.config_data:
                await asyncio.to_thread(manager._write_initial_config_sync, cfg_path, hs.config_data)
                created_initial_config = True
        except Exception as exc:
            await _cleanup_failed_candidate()
            logger.warning("写入插件 %s 初始配置失败，保持原活动版本不变: %s", pid, exc)
            raise

    # Phase 2 & 3: Commit registry.json cleanly via a shielded write BEFORE mutating in-memory records,
    # then run the infallible synchronous cutover (record + worker + tool catalog) with zero await in between.
    next_records = {**manager._records, pid: cand_rec}

    def _apply_cutover_sync() -> Optional[SdkPluginWorker]:
        manager._records[pid] = cand_rec
        if cand_rec.enabled and cand_worker is not None and hs is not None:
            manager._sdk_workers[pid] = cand_worker
            manager._register_components(pid, hs.commands, hs.tools)
            manager._plugin_errors.pop(pid, None)
            if prev_worker is not None and prev_worker is not cand_worker:
                manager._revoke_plugin_guards(pid)
                return prev_worker
            return None
        manager._revoke_plugin_guards(pid)
        manager._unregister_components(pid)
        old_w = manager._sdk_workers.pop(pid, None)
        manager._plugin_errors.pop(pid, None)
        return old_w

    manager._staged_registry_records = next_records
    save_task = asyncio.create_task(asyncio.to_thread(manager._save_registry_sync))
    worker_to_retire: Optional[SdkPluginWorker] = None
    try:
        await asyncio.shield(save_task)
    except asyncio.CancelledError:
        # Join the in-flight registry save cleanly so disk state and active worker can never split.
        save_succeeded = False
        try:
            await save_task
            save_succeeded = True
        except Exception:
            save_succeeded = False
        finally:
            manager._staged_registry_records = None
        if save_succeeded:
            worker_to_retire = _apply_cutover_sync()
            if worker_to_retire is not None:
                try:
                    await worker_to_retire.stop()
                except Exception:
                    pass
        else:
            await _cleanup_failed_candidate()
        raise
    except Exception as exc:
        manager._staged_registry_records = None
        await _cleanup_failed_candidate()
        logger.warning("写入插件 %s 注册表失败，保持原活动版本不变: %s", pid, exc)
        raise
    finally:
        manager._staged_registry_records = None

    worker_to_retire = _apply_cutover_sync()
    if worker_to_retire is not None:
        try:
            await worker_to_retire.stop()
        except Exception as stop_exc:
            logger.warning("停止插件 %s 旧版本 worker 时出现异常（新版本已激活）: %s", pid, stop_exc)

    # Phase 4: Prune superseded releases while preserving the active release and previous_snapshot release.
    keep_ids: Set[str] = set()
    keep_dirs: Set[Path] = set()
    if cand_rec.release_id:
        keep_ids.add(cand_rec.release_id)
    if cand_rec.install_dir:
        keep_dirs.add(Path(cand_rec.install_dir))
    if cand_rec.venv_dir:
        keep_dirs.add(Path(cand_rec.venv_dir))
    if isinstance(cand_rec.previous_snapshot, dict):
        prev_rid = str(cand_rec.previous_snapshot.get("release_id") or "").strip()
        if prev_rid:
            keep_ids.add(prev_rid)
        prev_sdir = snapshot_src_dir(cand_rec.previous_snapshot)
        if prev_sdir:
            keep_dirs.add(Path(prev_sdir))
        prev_vdir = str(cand_rec.previous_snapshot.get("venv_dir") or "").strip()
        if prev_vdir:
            keep_dirs.add(Path(prev_vdir))
    await asyncio.to_thread(
        prune_obsolete_releases_sync,
        manager.plugins_root,
        pid,
        keep_release_ids=keep_ids,
        keep_dirs=keep_dirs,
    )
    return manager._serialize_plugin_status(pid)


async def install_sdk_from_local_dir(
    manager: "PluginRuntimeManager",
    source_dir: Path,
    *,
    enabled: bool = True,
    source_label: str = "local",
    source_ref: str = "",
    repository_url: str = "",
    target_ref: str = "",
    resolved_commit: str = "",
    archive_url: str = "",
    archive_sha256: str = "",
    expected_plugin_id: str = "",
    require_existing_installed_at: Optional[float] = None,
    action: str = "",
    python_executable: Optional[Path] = None,
) -> Dict[str, Any]:
    """Stage an immutable release from a local directory and activate it atomically."""
    src = source_dir.resolve()
    manifest = await asyncio.to_thread(read_manifest_sync, src)
    pid = str(manifest.get("id") or src.name).strip()
    if not _PLUGIN_ID_SAFE_RE.match(pid):
        raise ValueError(f"非法插件 ID: {pid!r}")
    if expected_plugin_id and pid != expected_plugin_id:
        raise ValueError(f"升级包插件 ID ({pid}) 与已安装插件 ID ({expected_plugin_id}) 不一致")
    if pid in manager._native_plugins or pid in manager._unmounted_native:
        raise ValueError(f"插件 ID {pid!r} 与本机原生插件冲突")

    author_raw = manifest.get("author")
    author_name = (
        str(author_raw.get("name") or "") if isinstance(author_raw, dict) else str(author_raw or "")
    ).strip()
    new_ver = str(manifest.get("version") or "0.0.0").strip()
    release_id = make_release_id(new_ver, resolved_commit=resolved_commit, archive_sha256=archive_sha256)

    async with manager._lock:
        prev = manager._records.get(pid)
        if require_existing_installed_at is not None:
            if prev is None or prev.installed_at != require_existing_installed_at:
                raise KeyError(f"插件 {pid!r} 在升级期间已被卸载或重新安装，已取消本次升级")
        prev_copy = InstalledPluginRecord.from_dict(prev.to_dict()) if prev is not None else None
        had_prev = prev_copy is not None and bool(prev_copy.install_dir and Path(prev_copy.install_dir).is_dir())
        old_py_override = manager._sdk_python_overrides.get(pid)

        release_dir, staged_src, staged_venv = await asyncio.to_thread(
            stage_release_from_dir_sync,
            manager.plugins_root,
            pid,
            src,
            release_id,
        )
        if python_executable is not None:
            manager._sdk_python_overrides[pid] = python_executable

        now = time.time()
        eff_action = action or ("upgrade" if had_prev else "install")
        history = list(prev_copy.install_history) if prev_copy is not None else []
        history.append(
            make_history_entry(
                action=eff_action,
                version=new_ver,
                from_version=prev_copy.version if prev_copy is not None else "",
                source=source_label,
                repository_url=repository_url,
                target_ref=target_ref,
                resolved_commit=resolved_commit,
                archive_sha256=archive_sha256,
                timestamp=now,
            )
        )
        prev_snapshot = (
            snapshot_from_record(prev_copy, plugins_root=manager.plugins_root)
            if (had_prev and prev_copy is not None)
            else (prev_copy.previous_snapshot if prev_copy is not None else None)
        )
        cand_rec = InstalledPluginRecord(
            plugin_id=pid,
            kind="sdk_v2",
            name=str(manifest.get("name") or pid).strip(),
            version=new_ver,
            description=str(manifest.get("description") or "").strip(),
            author=author_name,
            enabled=enabled,
            install_dir=str(staged_src),
            release_id=release_id,
            venv_dir=str(staged_venv),
            source=source_label,
            source_ref=source_ref,
            repository_url=repository_url or (prev_copy.repository_url if prev_copy is not None else ""),
            target_ref=target_ref,
            resolved_commit=resolved_commit,
            archive_url=archive_url,
            archive_sha256=archive_sha256,
            capabilities=[str(c).strip() for c in (manifest.get("capabilities") or []) if str(c).strip()],
            policy=prev_copy.policy if prev_copy is not None else PluginHostPolicy(trigger_mode="prefix_or_at"),
            previous_snapshot=prev_snapshot,
            install_history=history[-12:],
            installed_at=prev_copy.installed_at if prev_copy is not None else now,
            updated_at=now,
        )
        try:
            return await activate_sdk_release(
                manager,
                cand_rec,
                is_new_release=True,
                action_label=eff_action,
                candidate_release_dir=release_dir,
            )
        except Exception:
            if python_executable is not None:
                if old_py_override is not None:
                    manager._sdk_python_overrides[pid] = old_py_override
                else:
                    manager._sdk_python_overrides.pop(pid, None)
            raise


async def fetch_market_release(
    manager: "PluginRuntimeManager",
    plugin_id: str,
    *,
    force_refresh: bool,
    fallback_repo_url: str = "",
) -> Tuple[bytes, str, str, str, str, str, str]:
    """Fetch a market plugin archive pinned to its immutable resolved_commit when declared.

    Returns (archive_bytes, archive_url, source_id, repo_url, target_ref, resolved_commit, archive_sha256).
    """
    if manager._market is None:
        raise RuntimeError("插件市场服务未启用")
    detail_wrap = await asyncio.to_thread(
        manager._market.get_detail_sync,
        plugin_id,
        auto_scan=True,
        force_refresh=force_refresh,
    )
    detail = detail_wrap.get("plugin") or {}
    compat = detail.get("compatibility") or {}
    if compat.get("status") == "incompatible":
        reasons = "; ".join(str(r.get("message") or "") for r in (compat.get("reasons") or []))
        raise ValueError(f"该插件被判定为确定不可用，已阻止安装或升级: {reasons}")

    repo_url = str(detail.get("repository_url") or fallback_repo_url or "").strip()
    target_ref = str((detail.get("releases") or {}).get("target_ref") or "main").strip()
    resolved_commit = extract_resolved_commit(detail, target_ref)
    if not repo_url:
        raise ValueError("该插件清单缺少 repository_url，无法下载安装包")

    # Pin download strictly to immutable commit SHA whenever available (never mutable tag/branch).
    download_ref = resolved_commit or target_ref
    archive_bytes, archive_url, source_id = await asyncio.to_thread(
        manager._market.download_plugin_archive_sync,
        repository_url=repo_url,
        target_ref=download_ref,
    )
    digest = sha256(archive_bytes).hexdigest()
    return archive_bytes, archive_url, source_id, repo_url, target_ref, resolved_commit, digest


async def install_sdk_from_market(
    manager: "PluginRuntimeManager",
    plugin_id: str,
    *,
    enabled: bool = True,
    force_refresh: bool = False,
    expected_plugin_id: str = "",
    action: str = "install",
) -> Dict[str, Any]:
    """Download (commit-pinned), extract, verify, and atomically activate a market SDK v2 plugin."""
    (
        archive_bytes,
        archive_url,
        source_id,
        repo_url,
        target_ref,
        resolved_commit,
        digest,
    ) = await fetch_market_release(manager, plugin_id, force_refresh=force_refresh)
    stage_dir = manager.plugins_root / f"_stage_{uuid4().hex[:10]}"
    try:
        await asyncio.to_thread(safe_extract_tarball_sync, archive_bytes, stage_dir)
        return await install_sdk_from_local_dir(
            manager,
            stage_dir,
            enabled=enabled,
            source_label=f"market:{source_id}",
            source_ref=f"{target_ref} ({archive_url})",
            repository_url=repo_url,
            target_ref=target_ref,
            resolved_commit=resolved_commit,
            archive_url=archive_url,
            archive_sha256=digest,
            expected_plugin_id=expected_plugin_id,
            action=action,
        )
    finally:
        if stage_dir.exists():
            await asyncio.to_thread(shutil.rmtree, stage_dir, True)


async def upgrade_sdk_plugin(
    manager: "PluginRuntimeManager",
    plugin_id: str,
    *,
    force: bool = False,
) -> Dict[str, Any]:
    """Upgrade an installed market SDK v2 plugin atomically with isolated release/venv and rollback preservation."""
    rec = manager._records.get(plugin_id)
    if rec is None:
        raise KeyError(f"未找到插件: {plugin_id}")
    if rec.kind == "native":
        raise ValueError("本机原生插件由本地维护，不支持市场升级")

    (
        archive_bytes,
        archive_url,
        source_id,
        repo_url,
        target_ref,
        resolved_commit,
        digest,
    ) = await fetch_market_release(
        manager,
        plugin_id,
        force_refresh=True,
        fallback_repo_url=rec.repository_url,
    )
    same_commit = (not resolved_commit) or (rec.resolved_commit == resolved_commit)
    same_ref = (not rec.target_ref) or (target_ref == rec.target_ref)
    if not force and rec.archive_sha256 and digest == rec.archive_sha256 and same_commit and same_ref:
        return {
            "upgraded": False,
            "already_latest": True,
            "plugin": manager._serialize_plugin_status(plugin_id),
        }

    stage_dir = manager.plugins_root / f"_stage_{uuid4().hex[:10]}"
    try:
        await asyncio.to_thread(safe_extract_tarball_sync, archive_bytes, stage_dir)
        item = await install_sdk_from_local_dir(
            manager,
            stage_dir,
            enabled=rec.enabled,
            source_label=f"market:{source_id}",
            source_ref=f"{target_ref} ({archive_url})",
            repository_url=repo_url,
            target_ref=target_ref,
            resolved_commit=resolved_commit,
            archive_url=archive_url,
            archive_sha256=digest,
            expected_plugin_id=plugin_id,
            require_existing_installed_at=rec.installed_at,
            action="upgrade",
        )
        return {"upgraded": True, "already_latest": False, "plugin": item}
    finally:
        if stage_dir.exists():
            await asyncio.to_thread(shutil.rmtree, stage_dir, True)


async def rollback_sdk_plugin(manager: "PluginRuntimeManager", plugin_id: str) -> Dict[str, Any]:
    """Atomically roll back an installed SDK v2 plugin to its preserved immutable previous release & venv."""
    async with manager._lock:
        rec = manager._records.get(plugin_id)
        if rec is None:
            raise KeyError(f"未找到插件: {plugin_id}")
        if rec.kind == "native":
            raise ValueError("本机原生插件不支持版本回滚")
        if not can_rollback_record(rec):
            raise ValueError("该插件没有可回滚的上一版本备份")

        snap = dict(rec.previous_snapshot or {})
        prev_src_dir = snapshot_src_dir(snap)
        old_rec_copy = InstalledPluginRecord.from_dict(rec.to_dict())
        now = time.time()
        restored_ver = str(snap.get("version") or "0.0.0").strip()
        history = list(old_rec_copy.install_history)
        history.append(
            make_history_entry(
                action="rollback",
                version=restored_ver,
                from_version=old_rec_copy.version,
                source=str(snap.get("source") or old_rec_copy.source),
                repository_url=str(snap.get("repository_url") or old_rec_copy.repository_url),
                target_ref=str(snap.get("target_ref") or ""),
                resolved_commit=str(snap.get("resolved_commit") or ""),
                archive_sha256=str(snap.get("archive_sha256") or ""),
                timestamp=now,
            )
        )
        restored_release_id = str(snap.get("release_id") or "").strip()
        restored_venv_dir = str(snap.get("venv_dir") or "").strip()
        synth_legacy_release_dir: Optional[Path] = None
        if not restored_release_id and not restored_venv_dir:
            safe_bak = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(prev_src_dir).name or "legacy")[:40]
            synth_legacy_release_dir = manager.plugins_root / plugin_id / "releases" / f"legacy_{safe_bak}"
            restored_venv_dir = str(synth_legacy_release_dir / ".venv")

        restored_rec = InstalledPluginRecord(
            plugin_id=plugin_id,
            kind="sdk_v2",
            name=str(snap.get("name") or old_rec_copy.name).strip(),
            version=restored_ver,
            description=str(snap.get("description") or old_rec_copy.description).strip(),
            author=str(snap.get("author") or old_rec_copy.author).strip(),
            enabled=old_rec_copy.enabled,
            install_dir=prev_src_dir,
            release_id=restored_release_id,
            venv_dir=restored_venv_dir,
            source=str(snap.get("source") or old_rec_copy.source).strip(),
            source_ref=str(snap.get("source_ref") or "").strip(),
            repository_url=str(snap.get("repository_url") or old_rec_copy.repository_url).strip(),
            target_ref=str(snap.get("target_ref") or "").strip(),
            resolved_commit=str(snap.get("resolved_commit") or "").strip(),
            archive_url=str(snap.get("archive_url") or "").strip(),
            archive_sha256=str(snap.get("archive_sha256") or "").strip(),
            capabilities=[str(c).strip() for c in (snap.get("capabilities") or []) if str(c).strip()],
            policy=old_rec_copy.policy,
            previous_snapshot=None,
            install_history=history[-12:],
            installed_at=old_rec_copy.installed_at,
            updated_at=now,
        )
        status_payload = await activate_sdk_release(
            manager,
            restored_rec,
            is_new_release=(synth_legacy_release_dir is not None),
            action_label="rollback",
            candidate_release_dir=synth_legacy_release_dir,
        )
        return {
            "rolled_back": True,
            "from_version": old_rec_copy.version,
            "to_version": restored_rec.version,
            "plugin": status_payload,
        }
