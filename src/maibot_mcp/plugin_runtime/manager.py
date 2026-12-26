"""Unified PluginRuntimeManager supervising native in-process plugins and isolated maibot_sdk v2 workers."""

from __future__ import annotations

from .attachments import AttachmentSpec

from .extensions import BridgeHints, SessionMode

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

import asyncio
import json
import os
import re
import shutil
import time
import tomllib
import tomlkit

from maibot_mcp.core.config import ConfigManager, PluginUsagePermissionConfig
from maibot_mcp.core.logging import get_logger
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.plugin_market.service import PluginMarketService
from maibot_mcp.plugin_market.sources import atomic_write_json
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent, parse_session_id

from .contracts import (
    BatchContextView,
    InstalledPluginRecord,
    NativePlugin,
    PluginCommandContext,
    PluginCommandResult,
    PluginCommandSpec,
    PluginHostPolicy,
    PluginToolContext,
    PluginToolResult,
    PluginToolSpec,
)
from .deployment import (
    can_rollback_record,
    install_sdk_from_local_dir,
    install_sdk_from_market,
    rollback_sdk_plugin,
    safe_extract_tarball_sync,
    sanitize_public_snapshot,
    spawn_verified_sdk_worker,
    upgrade_sdk_plugin,
)
from .host_send import HostSendService, ScopedSendGuard
from .sdk_worker_client import SdkPluginWorker

logger = get_logger("plugin_runtime.manager")

_LEADING_AT_RE = re.compile(r"^(?:@\S+\s*)+")
_PLUGIN_ID_SAFE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")
_safe_extract_tarball_sync = safe_extract_tarball_sync


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid4().hex[:8]}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _dump_toml(data: Dict[str, Any]) -> str:
    doc = tomlkit.document()
    for k, v in data.items():
        if v is None:
            continue
        doc[k] = v
    return tomlkit.dumps(doc)


def validate_tool_arguments(schema: Dict[str, Any], arguments: Any) -> Dict[str, Any]:
    """Strictly validate dynamic plugin tool arguments against its JSON Schema."""
    if not isinstance(arguments, dict):
        raise ValueError("arguments 必须为 JSON 对象")
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    allow_extra = schema.get("additionalProperties", False)

    for req_key in required:
        if req_key not in arguments or arguments[req_key] is None:
            raise ValueError(f"缺少必填参数: {req_key}")

    cleaned: Dict[str, Any] = {}
    for key, val in arguments.items():
        if key not in props:
            if allow_extra is False:
                raise ValueError(f"未知参数: {key}")
            cleaned[key] = val
            continue
        if val is None:
            continue
        spec = props[key] if isinstance(props[key], dict) else {}
        expected = spec.get("type")
        if expected == "string" and not isinstance(val, str):
            raise ValueError(f"参数 {key} 必须为字符串")
        elif expected == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            raise ValueError(f"参数 {key} 必须为整数")
        elif expected == "number" and (isinstance(val, bool) or not isinstance(val, (int, float))):
            raise ValueError(f"参数 {key} 必须为数字")
        elif expected == "boolean" and not isinstance(val, bool):
            raise ValueError(f"参数 {key} 必须为布尔值")
        elif expected == "array" and not isinstance(val, list):
            raise ValueError(f"参数 {key} 必须为数组")
        elif expected == "object" and not isinstance(val, dict):
            raise ValueError(f"参数 {key} 必须为对象")
        if isinstance(spec.get("enum"), list) and val not in spec["enum"]:
            raise ValueError(f"参数 {key} 取值 {val!r} 不在允许范围 {spec['enum']}")
        if expected in ("integer", "number"):
            if "minimum" in spec and val < spec["minimum"]:
                raise ValueError(f"参数 {key} 不能小于 {spec['minimum']}")
            if "maximum" in spec and val > spec["maximum"]:
                raise ValueError(f"参数 {key} 不能大于 {spec['maximum']}")
        cleaned[key] = val
    return cleaned


class PluginRuntimeManager:
    """Coordinates native first-party plugins and isolated maibot_sdk v2 worker plugins."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        onebot: OneBotClient,
        focus_manager: FocusManager,
        plugin_market: Optional[PluginMarketService] = None,
        plugins_root: Optional[Path] = None,
    ) -> None:
        self._config_manager = config_manager
        self._onebot = onebot
        self._focus_manager = focus_manager
        self._market = plugin_market
        self.plugins_root = (plugins_root or (config_manager.data_dir / "plugins")).resolve()
        self.plugins_root.mkdir(parents=True, exist_ok=True)
        self._registry_path = self.plugins_root / "registry.json"
        self.host_send = HostSendService(
            config_manager=config_manager,
            onebot=onebot,
            focus_manager=focus_manager,
        )

        self._lock = asyncio.Lock()
        self._records: Dict[str, InstalledPluginRecord] = {}
        # Kept on disk, invisible to runtime operations until the package registers again.
        self._unmounted_native: Dict[str, InstalledPluginRecord] = {}
        self._staged_registry_records: Optional[Dict[str, InstalledPluginRecord]] = None
        self._native_plugins: Dict[str, NativePlugin] = {}
        self._sdk_workers: Dict[str, SdkPluginWorker] = {}
        self._sdk_python_overrides: Dict[str, Path] = {}
        self._commands: Dict[str, List[Tuple[PluginCommandSpec, re.Pattern[str]]]] = {}
        self._tools: Dict[str, PluginToolSpec] = {}
        self._top_level_tools: Dict[str, PluginToolSpec] = {}
        self._plugin_errors: Dict[str, str] = {}
        self._active_guards: Dict[str, ScopedSendGuard] = {}
        self._enabled_listeners: List[Callable[[str, bool], Awaitable[None]]] = []
        self._catalog_ver: str = "empty"
        self._started = False

        self._load_registry_sync()

    def _load_registry_sync(self) -> None:
        if not self._registry_path.is_file():
            return
        try:
            raw = json.loads(self._registry_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("读取插件注册表失败: %s", exc)
            return
        items = raw.get("plugins") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            rec = InstalledPluginRecord.from_dict(item)
            if rec.plugin_id:
                records = self._unmounted_native if rec.kind == "native" else self._records
                records[rec.plugin_id] = rec

    def _save_registry_sync(self) -> None:
        source_records = self._staged_registry_records if self._staged_registry_records is not None else self._records
        source_records = {**self._unmounted_native, **source_records}
        payload = {
            "schema_version": 1,
            "updated_at": time.time(),
            "plugins": [rec.to_dict() for rec in sorted(source_records.values(), key=lambda r: r.plugin_id)],
        }
        atomic_write_json(self._registry_path, payload)

    def _plugin_data_dir(self, plugin_id: str) -> Path:
        p = self.plugins_root / plugin_id / "data"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _plugin_runtime_dir(self, plugin_id: str) -> Path:
        p = self.plugins_root / plugin_id / "runtime"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _plugin_config_path(self, plugin_id: str) -> Path:
        return self._plugin_data_dir(plugin_id) / "config.toml"

    def _recompute_catalog_version(self) -> None:
        items = [
            {
                "id": spec.tool_id,
                "desc": spec.brief_description or spec.description,
                "scope": spec.chat_scope,
                "schema": spec.parameters_schema,
            }
            for spec in sorted(self._tools.values(), key=lambda s: s.tool_id)
            if spec.expose_via_proxy
        ]
        if not items:
            self._catalog_ver = "empty"
        else:
            raw = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            self._catalog_ver = sha256(raw.encode("utf-8")).hexdigest()[:12]

    @property
    def catalog_version(self) -> str:
        return self._catalog_ver

    def register_enabled_listener(self, cb: Callable[[str, bool], Awaitable[None]]) -> None:
        """Register an async listener notified whenever a plugin's enabled state changes."""
        self._enabled_listeners.append(cb)

    def is_plugin_enabled(self, plugin_id: str) -> bool:
        rec = self._records.get(plugin_id)
        return bool(rec is not None and rec.enabled)

    def get_native_plugin(self, plugin_id: str) -> Optional[NativePlugin]:
        return self._native_plugins.get(plugin_id)

    def list_top_level_tool_specs(self) -> List[PluginToolSpec]:
        """Return fixed first-party top-level MCP tool specs, refreshing dynamic descriptions from native plugins."""
        refreshed: Dict[str, PluginToolSpec] = dict(self._top_level_tools)
        for plugin in self._native_plugins.values():
            for spec in plugin.get_tools():
                top_name = spec.top_level_name.strip()
                if top_name:
                    refreshed[top_name] = spec
        self._top_level_tools = refreshed
        return [refreshed[k] for k in sorted(refreshed.keys())]

    def has_top_level_tool(self, tool_name: str) -> bool:
        return tool_name in self._top_level_tools

    def is_plugin_session_allowed(self, plugin_id: str, session_id: str) -> bool:
        """Return True iff plugin_id is enabled and permitted for session_id under both host policy and usage_permissions."""
        rec = self._records.get(plugin_id)
        if rec is None or not rec.enabled:
            return False
        try:
            plat, ct, tid = parse_session_id(str(session_id))
        except ValueError:
            return False
        return self._policy_allows_chat(rec.policy, chat_type=ct, target_id=tid) and (
            self._usage_permission_allows_tool(
                plugin_id, session_id=str(session_id), platform=plat, chat_type=ct, target_id=tid
            )[0]
        )

    @property
    def session_modes(self) -> list[SessionMode]:
        return sorted(
            (plugin.session_mode for pid, plugin in self._native_plugins.items()
             if plugin.session_mode is not None and self.is_plugin_enabled(pid)),
            key=lambda mode: mode.priority, reverse=True,
        )

    def resolve_domain(self, sid: str) -> str:
        return next((m.domain for m in self.session_modes if m.active(sid)), "real_chat")

    def reply_attachments(self) -> dict[str, tuple[str, AttachmentSpec]]:
        result: dict[str, tuple[str, AttachmentSpec]] = {}
        for pid, plugin in self._native_plugins.items():
            spec = plugin.reply_attachment()
            if spec is not None:
                if spec.argument in result or any(s.receipt == spec.receipt for _, s in result.values()):
                    raise ValueError(f"Duplicate attachment: {spec.argument}")
                result[spec.argument] = (pid, spec)
        return result

    def is_idle_sender(self, sender: str) -> bool:
        return bool(sender) and any(p.idle_sender == sender for p in self._native_plugins.values())

    def notify_activity(self, sid: str) -> None:
        for pid, plugin in self._native_plugins.items():
            if self.is_plugin_enabled(pid):
                plugin.on_session_activity(sid)

    def higher_priority_active(self, sid: str, priority: int) -> bool:
        return any(m.priority > priority and m.active(sid) for m in self.session_modes)

    def enabled_bindings(self) -> dict[str, tuple[str, ...]]:
        return {pid: p.enabled_path for pid, p in self._native_plugins.items() if p.enabled_path}

    def suppress_idle(self, sid: str) -> bool:
        return any(m.suppress_idle and m.active(sid) for m in self.session_modes)

    def defer_rotation(self, sid: str) -> bool:
        return any(m.defer_rotation is not None and m.defer_rotation(sid) for m in self.session_modes)

    def notify_rotation(self, sid: str, reason: str) -> None:
        for mode in self.session_modes:
            if mode.rotated is not None:
                mode.rotated(sid, reason)

    def bridge_hints(self) -> BridgeHints:
        return BridgeHints.combine([m.hints for m in self.session_modes])

    def mount_routes(self, router: Any) -> None:
        for plugin in self._native_plugins.values():
            plugin.mount_routes(router)

    async def build_pre_injections(self, batch: Any) -> Dict[str, Any]:
        """Aggregate pre-injection payloads from all currently enabled native plugins, enforcing host chat policies."""
        merged: Dict[str, Any] = {}
        for pid, plugin in list(self._native_plugins.items()):
            rec = self._records.get(pid)
            if rec is None or not rec.enabled:
                continue
            try:
                part = await plugin.build_pre_injections(batch)
                if not isinstance(part, dict) or not part:
                    continue
                if plugin.session_mode is not None:
                    per_sid_key = plugin.session_mode.state_key
                    if per_sid_key in part and isinstance(part[per_sid_key], dict):
                        filtered_states: Dict[str, Any] = {}
                        for sid, st in part[per_sid_key].items():
                            try:
                                plat, ct, tid = parse_session_id(str(sid))
                            except ValueError:
                                continue
                            if self._policy_allows_chat(
                                rec.policy, chat_type=ct, target_id=tid
                            ) and self._usage_permission_allows_tool(
                                pid, session_id=str(sid), platform=plat, chat_type=ct, target_id=tid
                            )[0]:
                                filtered_states[sid] = st
                        part = dict(part)
                        if filtered_states:
                            part[per_sid_key] = filtered_states
                        else:
                            part.pop(per_sid_key, None)
                if part:
                    merged.update(part)
            except Exception as exc:
                logger.warning("原生插件 %s 预注入钩子执行失败（已隔离）: %s", pid, exc)
        return merged

    async def observe_inbound_event(self, event: InboundEvent) -> None:
        """Broadcast an observed inbound event to all currently enabled native plugins (fail-isolated)."""
        for pid, plugin in list(self._native_plugins.items()):
            rec = self._records.get(pid)
            if rec is None or not rec.enabled:
                continue
            try:
                await plugin.on_inbound_event(event)
            except Exception as exc:
                logger.warning("原生插件 %s 入站观察钩子执行失败（已隔离）: %s", pid, exc)

    def notify_session_cleared(self, session_id: str) -> None:
        """Notify enabled native plugins when a session executes /clear."""
        for pid, plugin in list(self._native_plugins.items()):
            rec = self._records.get(pid)
            if rec is None or not rec.enabled:
                continue
            try:
                plugin.on_session_cleared(session_id)
            except Exception as exc:
                logger.warning("原生插件 %s 会话清理钩子执行失败（已隔离）: %s", pid, exc)

    def register_native_plugin(self, plugin: NativePlugin) -> None:
        """Register a first-party in-process plugin (preserving persisted enabled/policy state)."""
        pid = plugin.meta.plugin_id.strip()
        if not _PLUGIN_ID_SAFE_RE.match(pid):
            raise ValueError(f"非法插件 ID: {pid!r}")
        if pid in self._native_plugins or (pid in self._records and self._records[pid].kind != "native"):
            raise ValueError(f"Plugin ID already registered: {pid}")
        self._native_plugins[pid] = plugin
        for spec in plugin.get_tools():
            top_name = spec.top_level_name.strip()
            if top_name:
                self._top_level_tools[top_name] = spec
        if pid in self._unmounted_native:
            self._records[pid] = self._unmounted_native.pop(pid)
        existing = self._records.get(pid)
        now = time.time()
        if existing is None:
            self._records[pid] = InstalledPluginRecord(
                plugin_id=pid,
                kind="native",
                name=plugin.meta.name,
                version=plugin.meta.version,
                description=plugin.meta.description,
                author=plugin.meta.author,
                enabled=plugin.meta.default_enabled,
                source="builtin",
                capabilities=list(plugin.meta.capabilities),
                policy=PluginHostPolicy(trigger_mode="prefix_or_at"),
                installed_at=now,
                updated_at=now,
            )
            self._save_registry_sync()
        else:
            existing.kind = "native"
            existing.name = plugin.meta.name
            existing.version = plugin.meta.version
            existing.description = plugin.meta.description
            existing.author = plugin.meta.author
            existing.capabilities = list(plugin.meta.capabilities)

        # Load persisted config.toml or materialize default config.toml
        cfg_path = self._plugin_config_path(pid)
        raw_cfg: Dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                raw_cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("读取原生插件 %s 配置失败，回退默认配置: %s", pid, exc)
        normalized = plugin.load_config_dict(raw_cfg)
        if not cfg_path.is_file() and normalized:
            _atomic_write_text(cfg_path, _dump_toml(normalized))

    def _register_components(
        self,
        plugin_id: str,
        commands: Sequence[PluginCommandSpec],
        tools: Sequence[PluginToolSpec],
    ) -> None:
        self._unregister_components(plugin_id)
        compiled: List[Tuple[PluginCommandSpec, re.Pattern[str]]] = []
        for cmd in commands:
            pat = cmd.pattern.strip()
            if not pat:
                continue
            try:
                compiled.append((cmd, re.compile(pat, re.IGNORECASE | re.DOTALL)))
            except re.error as exc:
                logger.warning("插件 %s 命令 %s 正则编译失败 (%s): %s", plugin_id, cmd.name, pat, exc)
        if compiled:
            self._commands[plugin_id] = compiled
        for tool in tools:
            self._tools[tool.tool_id] = tool
        self._recompute_catalog_version()

    def _unregister_components(self, plugin_id: str) -> None:
        self._commands.pop(plugin_id, None)
        for tid in [k for k, spec in self._tools.items() if spec.plugin_id == plugin_id]:
            self._tools.pop(tid, None)
        self._recompute_catalog_version()

    def _revoke_plugin_guards(self, plugin_id: str) -> None:
        for guard in list(self._active_guards.values()):
            if guard.plugin_id == plugin_id:
                guard.revoke()

    async def start(self) -> None:
        async with self._lock:
            self._started = True
            for pid, rec in list(self._records.items()):
                if not rec.enabled:
                    continue
                try:
                    await self._start_plugin_unlocked(pid)
                except Exception as exc:
                    self._plugin_errors[pid] = str(exc)
                    logger.warning("启动插件 %s 失败（已隔离不影响宿主）: %s", pid, exc)

    async def stop(self) -> None:
        async with self._lock:
            self._started = False
            for pid in list(self._records.keys()):
                await self._stop_plugin_unlocked(pid)

    @staticmethod
    def _write_initial_config_sync(cfg_path: Path, config_data: Dict[str, Any]) -> None:
        if not cfg_path.is_file() and config_data:
            _atomic_write_text(cfg_path, _dump_toml(config_data))

    async def _start_plugin_unlocked(self, plugin_id: str) -> None:
        rec = self._records.get(plugin_id)
        if rec is None:
            raise KeyError(f"未找到已安装插件: {plugin_id}")
        self._plugin_errors.pop(plugin_id, None)
        if rec.kind == "native":
            plugin = self._native_plugins.get(plugin_id)
            if plugin is None:
                raise RuntimeError(f"原生插件 {plugin_id} 未在宿主注册")
            await plugin.on_start()
            self._register_components(plugin_id, plugin.get_commands(), plugin.get_tools())
            return

        # Third-party maibot_sdk v2 worker (bound to this release's immutable install_dir & venv_dir)
        worker, hs = await spawn_verified_sdk_worker(self, rec)
        cfg_path = self._plugin_config_path(plugin_id)
        if not cfg_path.is_file() and hs.config_data:
            await asyncio.to_thread(self._write_initial_config_sync, cfg_path, hs.config_data)

        old_worker = self._sdk_workers.get(plugin_id)
        self._sdk_workers[plugin_id] = worker
        self._register_components(plugin_id, hs.commands, hs.tools)
        if old_worker is not None and old_worker is not worker:
            await old_worker.stop()

    async def _stop_plugin_unlocked(self, plugin_id: str) -> None:
        self._revoke_plugin_guards(plugin_id)
        self._unregister_components(plugin_id)
        native = self._native_plugins.get(plugin_id)
        if native is not None:
            try:
                await native.on_stop()
            except Exception as exc:
                logger.warning("停止原生插件 %s 异常: %s", plugin_id, exc)
        worker = self._sdk_workers.pop(plugin_id, None)
        if worker is not None:
            await worker.stop()

    async def install_from_local_dir(
        self,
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
        action: str = "",
        python_executable: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Install or atomically upgrade a maibot_sdk v2 plugin from a local directory."""
        return await install_sdk_from_local_dir(
            self,
            source_dir,
            enabled=enabled,
            source_label=source_label,
            source_ref=source_ref,
            repository_url=repository_url,
            target_ref=target_ref,
            resolved_commit=resolved_commit,
            archive_url=archive_url,
            archive_sha256=archive_sha256,
            expected_plugin_id=expected_plugin_id,
            action=action,
            python_executable=python_executable,
        )

    async def install_from_market(
        self,
        plugin_id: str,
        *,
        enabled: bool = True,
        force_refresh: bool = False,
        expected_plugin_id: str = "",
        action: str = "install",
    ) -> Dict[str, Any]:
        """Download (commit-pinned), verify, install, and start a maibot_sdk v2 plugin from PluginMarketService."""
        return await install_sdk_from_market(
            self,
            plugin_id,
            enabled=enabled,
            force_refresh=force_refresh,
            expected_plugin_id=expected_plugin_id,
            action=action,
        )

    async def upgrade_plugin(self, plugin_id: str, *, force: bool = False) -> Dict[str, Any]:
        """Upgrade an installed market SDK v2 plugin atomically with isolated release/venv and rollback preservation."""
        return await upgrade_sdk_plugin(self, plugin_id, force=force)

    async def rollback_plugin(self, plugin_id: str) -> Dict[str, Any]:
        """Roll back an installed SDK v2 plugin to its preserved immutable previous release & venv."""
        return await rollback_sdk_plugin(self, plugin_id)

    async def set_plugin_enabled(
        self,
        plugin_id: str,
        enabled: bool,
        *,
        notify_listeners: bool = True,
    ) -> Dict[str, Any]:
        changed = False
        async with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(f"未找到插件: {plugin_id}")
            changed = rec.enabled != enabled
            rec.enabled = enabled
            rec.updated_at = time.time()
            await asyncio.to_thread(self._save_registry_sync)
            if enabled:
                try:
                    await self._start_plugin_unlocked(plugin_id)
                except Exception as exc:
                    self._plugin_errors[plugin_id] = str(exc)
                    raise
            else:
                await self._stop_plugin_unlocked(plugin_id)
                self._plugin_errors.pop(plugin_id, None)
            status_payload = self._serialize_plugin_status(plugin_id)
        if notify_listeners and changed:
            for cb in list(self._enabled_listeners):
                try:
                    await cb(plugin_id, enabled)
                except Exception as exc:
                    logger.warning("插件状态监听器执行异常 (%s): %s", plugin_id, exc)
        return status_payload

    async def restart_plugin(self, plugin_id: str) -> Dict[str, Any]:
        async with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(f"未找到插件: {plugin_id}")
            await self._stop_plugin_unlocked(plugin_id)
            if rec.enabled:
                try:
                    await self._start_plugin_unlocked(plugin_id)
                except Exception as exc:
                    self._plugin_errors[plugin_id] = str(exc)
                    raise
            return self._serialize_plugin_status(plugin_id)

    async def uninstall_plugin(self, plugin_id: str) -> Dict[str, Any]:
        async with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(f"未找到插件: {plugin_id}")
            if rec.kind == "native":
                raise ValueError("本机原生插件不支持卸载，请使用停用开关")
            await self._stop_plugin_unlocked(plugin_id)
            self._records.pop(plugin_id, None)
            self._plugin_errors.pop(plugin_id, None)
            self._sdk_python_overrides.pop(plugin_id, None)
            await asyncio.to_thread(self._save_registry_sync)
            pdir = self.plugins_root / plugin_id
            if pdir.exists():
                await asyncio.to_thread(shutil.rmtree, pdir, True)
            return {"ok": True, "plugin_id": plugin_id}

    def get_plugin_config_payload(self, plugin_id: str) -> Dict[str, Any]:
        rec = self._records.get(plugin_id)
        if rec is None:
            raise KeyError(f"未找到插件: {plugin_id}")
        cfg_path = self._plugin_config_path(plugin_id)
        raw_toml = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        config_data: Dict[str, Any] = {}
        config_schema: Dict[str, Any] = {}
        if rec.kind == "native":
            plugin = self._native_plugins.get(plugin_id)
            if plugin is not None:
                config_data = plugin.dump_config_dict()
                config_schema = plugin.config_json_schema()
                if not raw_toml and config_data:
                    raw_toml = _dump_toml(config_data)
        else:
            worker = self._sdk_workers.get(plugin_id)
            if worker is not None and worker.handshake is not None:
                config_data = dict(worker.handshake.config_data)
                config_schema = dict(worker.handshake.config_schema)
            elif raw_toml:
                try:
                    config_data = tomllib.loads(raw_toml)
                except Exception:
                    config_data = {}
        return {
            "plugin_id": plugin_id,
            "kind": rec.kind,
            "config_data": config_data,
            "config_schema": config_schema,
            "raw_toml": raw_toml,
            "policy": rec.policy.model_dump(mode="json"),
            "usage_permission": self._serialize_usage_permission(plugin_id),
        }

    async def _persist_usage_permission(
        self,
        plugin_id: str,
        rule: PluginUsagePermissionConfig,
    ) -> Dict[str, Any]:
        """Atomically persist per-plugin usage permission into config.toml outside self._lock."""
        normalized_rule = rule.model_dump(mode="json")

        def _transform(cfg: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            next_map = {
                pid: item.model_dump(mode="json")
                for pid, item in cfg.modules.usage_permissions.items()
            }
            if not rule.enabled and not rule.allow_users and not rule.allow_chats:
                next_map.pop(plugin_id, None)
            else:
                next_map[plugin_id] = normalized_rule
            return {"modules": {"usage_permissions": next_map}}, normalized_rule

        await self._config_manager.apply_transform(_transform)
        return normalized_rule

    async def update_usage_permission(
        self,
        plugin_id: str,
        usage_permission: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate and persist usage_permissions matrix entry for a registered plugin."""
        if plugin_id not in self._records:
            raise KeyError(f"未找到插件: {plugin_id}")
        validated = PluginUsagePermissionConfig.model_validate(usage_permission)
        return await self._persist_usage_permission(plugin_id, validated)

    async def update_plugin_config(
        self,
        plugin_id: str,
        *,
        config_data: Optional[Dict[str, Any]] = None,
        raw_toml: Optional[str] = None,
        policy: Optional[Dict[str, Any]] = None,
        usage_permission: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Validate, atomically write config.toml, restart worker if needed, and rollback on failure."""
        validated_usage = (
            PluginUsagePermissionConfig.model_validate(usage_permission)
            if usage_permission is not None
            else None
        )
        async with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(f"未找到插件: {plugin_id}")

            new_policy = rec.policy
            if policy is not None:
                new_policy = PluginHostPolicy.model_validate(policy)

            parsed_cfg: Optional[Dict[str, Any]] = None
            if raw_toml is not None:
                try:
                    parsed_cfg = tomllib.loads(raw_toml)
                except Exception as exc:
                    raise ValueError(f"TOML 语法错误: {exc}") from exc
            elif config_data is not None:
                if not isinstance(config_data, dict):
                    raise ValueError("config_data 必须为字典")
                parsed_cfg = config_data

            cfg_path = self._plugin_config_path(plugin_id)
            old_toml_text: Optional[str] = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else None

            if rec.kind == "native":
                plugin = self._native_plugins.get(plugin_id)
                if plugin is None:
                    raise RuntimeError(f"原生插件 {plugin_id} 未注册")
                if parsed_cfg is not None:
                    old_cfg = plugin.dump_config_dict()
                    try:
                        normalized = plugin.load_config_dict(parsed_cfg)
                        toml_out = raw_toml if raw_toml is not None else _dump_toml(normalized)
                        await asyncio.to_thread(_atomic_write_text, cfg_path, toml_out)
                        if rec.enabled:
                            await plugin.on_config_updated()
                    except Exception:
                        plugin.load_config_dict(old_cfg)
                        if old_toml_text is not None:
                            await asyncio.to_thread(_atomic_write_text, cfg_path, old_toml_text)
                        raise
                rec.policy = new_policy
                rec.updated_at = time.time()
                await asyncio.to_thread(self._save_registry_sync)
            else:
                # SDK v2 worker: validate + atomic file write + restart + rollback on failure
                if parsed_cfg is not None:
                    cur_worker = self._sdk_workers.get(plugin_id)
                    if cur_worker is not None and cur_worker.is_alive:
                        parsed_cfg = await cur_worker.validate_config(parsed_cfg)
                    toml_out = raw_toml if raw_toml is not None else _dump_toml(parsed_cfg)
                    await asyncio.to_thread(_atomic_write_text, cfg_path, toml_out)
                    if rec.enabled:
                        try:
                            await self._start_plugin_unlocked(plugin_id)
                        except Exception as exc:
                            # Rollback config.toml and restore previous running worker
                            if old_toml_text is not None:
                                await asyncio.to_thread(_atomic_write_text, cfg_path, old_toml_text)
                            elif cfg_path.is_file():
                                cfg_path.unlink(missing_ok=True)
                            try:
                                await self._start_plugin_unlocked(plugin_id)
                            except Exception:
                                pass
                            raise ValueError(f"新配置启动验证失败，已自动回滚旧配置: {exc}") from exc

                rec.policy = new_policy
                rec.updated_at = time.time()
                await asyncio.to_thread(self._save_registry_sync)

        if validated_usage is not None:
            await self._persist_usage_permission(plugin_id, validated_usage)
        return self.get_plugin_config_payload(plugin_id)

    def _serialize_plugin_status(self, plugin_id: str) -> Dict[str, Any]:
        rec = self._records[plugin_id]
        worker = self._sdk_workers.get(plugin_id)
        last_err = self._plugin_errors.get(plugin_id, "")
        if not rec.enabled:
            status = "disabled"
        elif last_err:
            status = "error"
        elif rec.kind == "native":
            status = "running" if plugin_id in self._native_plugins else "error"
        else:
            status = "running" if (worker is not None and worker.is_alive) else "stopped"
        cmds = [
            {
                "name": spec.name,
                "pattern": spec.pattern,
                "description": spec.description,
                "usage": spec.usage,
                "examples": list(spec.examples),
            }
            for spec, _ in self._commands.get(plugin_id, [])
        ]
        tools = [
            {
                "tool_id": spec.tool_id,
                "name": spec.name,
                "top_level_name": spec.top_level_name,
                "expose_via_proxy": spec.expose_via_proxy,
                "description": spec.brief_description or spec.description,
                "chat_scope": spec.chat_scope,
            }
            for spec in self._tools.values()
            if spec.plugin_id == plugin_id
        ]
        public_prev = sanitize_public_snapshot(rec.previous_snapshot)
        native_plugin = self._native_plugins.get(plugin_id)
        recent_logs = (
            worker.recent_logs(40)
            if worker is not None
            else (native_plugin.get_recent_logs(40) if native_plugin is not None else [])
        )
        return {
            **rec.to_dict(),
            "session_editor": native_plugin.session_editor if native_plugin is not None else None,
            "workspace": native_plugin.workspace if native_plugin is not None else "",
            "usage_permission": self._serialize_usage_permission(plugin_id),
            "previous_snapshot": public_prev,
            "can_rollback": can_rollback_record(rec),
            "status": status,
            "last_error": last_err,
            "commands": cmds,
            "tools": tools,
            "recent_logs": recent_logs,
        }

    def list_workspaces(self) -> list[str]:
        return sorted({p.workspace for p in self._native_plugins.values() if p.workspace})

    def list_plugins(self) -> List[Dict[str, Any]]:
        return [self._serialize_plugin_status(pid) for pid in sorted(self._records.keys())]

    def get_plugin_logs(self, plugin_id: str, limit: int = 100) -> List[str]:
        worker = self._sdk_workers.get(plugin_id)
        if worker is not None:
            return worker.recent_logs(limit)
        native = self._native_plugins.get(plugin_id)
        return native.get_recent_logs(limit) if native is not None else []

    def collect_plugin_secrets(self) -> List[str]:
        """Collect non-empty secret strings declared by native plugins for outbound DLP redaction."""
        secrets: List[str] = []
        for plugin in list(self._native_plugins.values()):
            try:
                for raw in plugin.get_dlp_secrets():
                    cleaned = str(raw or "").strip()
                    if len(cleaned) >= 6:
                        secrets.append(cleaned)
            except Exception:
                continue
        return secrets

    def _get_active_usage_permission(self, plugin_id: str) -> Optional[PluginUsagePermissionConfig]:
        rule = self._config_manager.config.modules.usage_permissions.get(plugin_id)
        if rule is not None and rule.enabled:
            return rule
        return None

    def _serialize_usage_permission(self, plugin_id: str) -> Dict[str, Any]:
        rule = self._config_manager.config.modules.usage_permissions.get(plugin_id)
        if rule is None:
            return {"enabled": False, "allow_users": [], "allow_chats": []}
        return rule.model_dump(mode="json")

    def _usage_permission_allows_tool(
        self,
        plugin_id: str,
        *,
        session_id: str = "",
        platform: str = "",
        chat_type: str = "",
        target_id: str = "",
    ) -> Tuple[bool, Optional[str]]:
        """Enforce modules.usage_permissions for tools/attachments/pre-injections (fail-closed when enabled).

        Aligned with MaiBot semantics:
        - `allow_chats` grants access to matching real session_id (both group and private).
        - `allow_users` grants access to private tools for matching platform:user_id or bare user_id;
          group tools are authorized strictly by `allow_chats`.
        """
        rule = self._get_active_usage_permission(plugin_id)
        if rule is None:
            return True, None
        clean_sid = session_id.strip()
        eff_platform = platform.strip().lower()
        eff_chat_type = chat_type.strip().lower()
        eff_target_id = target_id.strip()
        if clean_sid:
            try:
                p_plat, p_ct, p_tid = parse_session_id(clean_sid)
                eff_platform = eff_platform or p_plat
                eff_chat_type = eff_chat_type or p_ct
                eff_target_id = eff_target_id or p_tid
            except ValueError:
                pass
        elif eff_chat_type and eff_target_id:
            clean_sid = f"{eff_platform or 'qq'}:{eff_chat_type}:{eff_target_id}"
        if not clean_sid:
            return False, f"插件 {plugin_id} 已启用使用范围限制，必须指定 session_id 或 batch_id"
        if clean_sid in set(rule.allow_chats):
            return True, None
        if eff_chat_type == "private" and eff_target_id and FocusManager.matches_user_principal(
            eff_platform or "qq", eff_target_id, rule.allow_users
        ):
            return True, None
        return False, f"插件 {plugin_id} 已启用使用范围限制，当前会话未在放行白名单内"

    def _usage_permission_allows_command(self, plugin_id: str, event: InboundEvent) -> bool:
        """Enforce modules.usage_permissions for inbound @Command triggers (allow_users OR allow_chats)."""
        rule = self._get_active_usage_permission(plugin_id)
        if rule is None:
            return True
        if event.session_id.strip() in set(rule.allow_chats):
            return True
        return FocusManager.matches_user_principal(event.platform, event.sender_id, rule.allow_users)

    def _policy_allows_chat(self, policy: PluginHostPolicy, *, chat_type: str, target_id: str) -> bool:
        mode = policy.chat_filter_mode
        if mode == "all":
            return True
        pool = policy.allowed_groups if chat_type == "group" else policy.allowed_users
        in_pool = target_id in set(pool)
        return in_pool if mode == "whitelist" else (not in_pool)

    def evaluate_plugin_access(
        self,
        plugin_id: str,
        *,
        session_id: str = "",
        require_tool_calls: bool = False,
        require_send: bool = False,
        allow_send: bool = True,
        chat_scope: str = "all",
        requires_session: bool = False,
        allow_unscoped_when_filtered: bool = False,
        tool_label: str = "",
    ) -> Tuple[Optional[InstalledPluginRecord], str, str, bool, Optional[str]]:
        """Single source of truth for host plugin authorization across top-level tools, proxy tools, and attachments."""
        rec = self._records.get(plugin_id)
        if rec is None or not rec.enabled:
            return None, "", "", False, f"插件 {plugin_id} 当前已停用，请先在 WebUI 插件管理中启用。"
        if require_tool_calls and not rec.policy.allow_tool_calls:
            return None, "", "", False, f"插件 {plugin_id} 未启用或禁止工具调用"

        clean_sid = session_id.strip()
        platform = ""
        chat_type = ""
        target_id = ""
        if clean_sid:
            platform, chat_type, target_id = parse_session_id(clean_sid)
            if chat_scope != "all" and chat_scope != chat_type:
                label = tool_label or plugin_id
                return None, chat_type, target_id, False, f"工具 {label} 不支持当前聊天类型 ({chat_type})"
            if not self._policy_allows_chat(rec.policy, chat_type=chat_type, target_id=target_id):
                return None, chat_type, target_id, False, f"插件 {plugin_id} 未对当前会话放行"
            usage_ok, usage_err = self._usage_permission_allows_tool(
                plugin_id,
                session_id=clean_sid,
                platform=platform,
                chat_type=chat_type,
                target_id=target_id,
            )
            if not usage_ok:
                return None, chat_type, target_id, False, usage_err or f"插件 {plugin_id} 未对当前会话放行"
        else:
            if requires_session:
                label = tool_label or plugin_id
                return None, "", "", False, f"调用 {label} 必须指定 session_id"
            has_usage_restriction = self._get_active_usage_permission(plugin_id) is not None
            if (rec.policy.chat_filter_mode != "all" or has_usage_restriction) and not allow_unscoped_when_filtered:
                label = tool_label or plugin_id
                return None, "", "", False, f"插件 {plugin_id} 已启用会话或使用范围限制，调用 {label} 必须指定 session_id 或 batch_id"

        effective_send = bool(allow_send and rec.policy.allow_send)
        if require_send and not effective_send:
            return None, chat_type, target_id, False, f"插件 {plugin_id} 或当前授权未开启发送权限"
        return rec, chat_type, target_id, effective_send, None

    def _make_before_image_send(
        self,
        plugin_id: str,
        session_id: str,
    ) -> Optional[Callable[[str], Optional[str]]]:
        native = self._native_plugins.get(plugin_id)
        if native is None:
            return None
        return lambda caption_note, plug=native, sid=session_id: plug.check_before_image_send(sid, caption_note)

    def authorize_attachment_send(
        self,
        plugin_id: str,
        *,
        session_id: str,
        display_name: str = "",
        allow_send: bool = True,
        reply_to_msg_id: str = "",
        is_still_allowed: Optional[Callable[[], bool]] = None,
    ) -> Tuple[Optional[ScopedSendGuard], Optional[str]]:
        """Authorize a gateway attachment send using unified host policy."""
        clean_sid = session_id.strip()
        rec, chat_type, target_id, effective_send, deny_err = self.evaluate_plugin_access(
            plugin_id,
            session_id=clean_sid,
            require_tool_calls=False,
            require_send=True,
            allow_send=allow_send,
            requires_session=True,
            tool_label=f"{plugin_id} 附件发送",
        )
        if deny_err is not None or rec is None:
            return None, deny_err or f"插件 {plugin_id} 未放行附件发送"
        guard = ScopedSendGuard(
            plugin_id=rec.plugin_id,
            session_id=clean_sid,
            display_name=display_name or clean_sid,
            allow_send=effective_send,
            reply_to_msg_id=reply_to_msg_id,
            is_still_allowed=lambda pid=rec.plugin_id, sid=clean_sid, ct=chat_type, tid=target_id, extra=is_still_allowed: (
                bool(
                    (r := self._records.get(pid)) is not None
                    and r.enabled
                    and r.policy.allow_send
                    and self._policy_allows_chat(r.policy, chat_type=ct, target_id=tid)
                    and self._usage_permission_allows_tool(pid, session_id=sid, chat_type=ct, target_id=tid)[0]
                )
                and (extra() if callable(extra) else True)
            ),
            before_image_send=self._make_before_image_send(rec.plugin_id, clean_sid),
        )
        return guard, None

    def _wrap_batch_view_with_policy(
        self,
        rec: InstalledPluginRecord,
        batch_view: Optional[BatchContextView],
    ) -> Optional[BatchContextView]:
        if batch_view is None:
            return None
        orig_allowed = batch_view.is_session_allowed

        def _checked_session_allowed(sid: str) -> bool:
            if not orig_allowed(sid):
                return False
            plat, ct, tid = parse_session_id(sid)
            return self._policy_allows_chat(rec.policy, chat_type=ct, target_id=tid) and (
                self._usage_permission_allows_tool(
                    rec.plugin_id, session_id=sid, platform=plat, chat_type=ct, target_id=tid
                )[0]
            )

        return replace(
            batch_view,
            allow_send=batch_view.allow_send and rec.policy.allow_send,
            is_session_allowed=_checked_session_allowed,
        )

    @staticmethod
    def _extract_command_text(event: InboundEvent, trigger_mode: str) -> Optional[str]:
        """Enforce host trigger policy (`prefix_or_at` default) and normalize text for pattern matching."""
        raw = (event.pure_text or event.plain_text or "").strip()
        if not raw:
            return None
        stripped_at = _LEADING_AT_RE.sub("", raw).strip() if event.is_at_bot else raw
        has_slash = raw.startswith("/") or (event.is_at_bot and stripped_at.startswith("/"))
        if trigger_mode == "prefix_only":
            return stripped_at if has_slash else None
        if trigger_mode == "prefix_or_at":
            if has_slash:
                return stripped_at
            if event.is_at_bot and stripped_at:
                return stripped_at
            return None
        # bare_allowed
        return stripped_at or raw

    async def dispatch_inbound_command(self, event: InboundEvent) -> PluginCommandResult:
        """Try matching enabled plugins' @Command handlers against an inbound QQ message."""
        if event.is_self or event.is_notify or event.is_command or event.event_kind != "message":
            return PluginCommandResult(handled=False)

        for plugin_id, cmd_entries in list(self._commands.items()):
            rec = self._records.get(plugin_id)
            if rec is None or not rec.enabled:
                continue
            if not self._policy_allows_chat(rec.policy, chat_type=event.chat_type, target_id=event.target_id):
                continue
            if not self._usage_permission_allows_command(plugin_id, event):
                continue
            cand_text = self._extract_command_text(event, rec.policy.trigger_mode)
            if not cand_text:
                continue

            for spec, regex in cmd_entries:
                match = regex.search(cand_text)
                if match is None:
                    continue
                groups = {k: str(v or "") for k, v in match.groupdict().items()}
                res = await self._execute_matched_command(rec, spec, event, cand_text, groups)
                if res.handled or res.block_propagation:
                    event.is_command = True
                if res.block_propagation:
                    await self.observe_inbound_event(event)
                return res

        return PluginCommandResult(handled=False)

    async def _execute_matched_command(
        self,
        rec: InstalledPluginRecord,
        spec: PluginCommandSpec,
        event: InboundEvent,
        matched_text: str,
        matched_groups: Dict[str, str],
    ) -> PluginCommandResult:
        call_id = f"cmd_{uuid4().hex[:12]}"
        guard = ScopedSendGuard(
            plugin_id=rec.plugin_id,
            session_id=event.session_id,
            display_name=event.display_name or event.session_id,
            allow_send=rec.policy.allow_send,
            reply_to_msg_id=event.platform_msg_id,
            is_command_context=True,
            is_still_allowed=lambda pid=rec.plugin_id, ev=event: bool(
                (r := self._records.get(pid)) is not None
                and r.enabled
                and r.policy.allow_send
                and self._policy_allows_chat(r.policy, chat_type=ev.chat_type, target_id=ev.target_id)
                and self._usage_permission_allows_command(pid, ev)
            ),
            before_image_send=self._make_before_image_send(rec.plugin_id, event.session_id),
        )
        self._active_guards[call_id] = guard
        try:
            if rec.kind == "native":
                plugin = self._native_plugins.get(rec.plugin_id)
                if plugin is None:
                    return PluginCommandResult(handled=False)
                ctx = PluginCommandContext(
                    plugin_id=rec.plugin_id,
                    session_id=event.session_id,
                    platform=event.platform,
                    chat_type=event.chat_type,
                    target_id=event.target_id,
                    display_name=event.display_name or event.session_id,
                    sender_id=event.sender_id,
                    sender_name=event.sender_card or event.sender_name or event.sender_id,
                    platform_msg_id=event.platform_msg_id,
                    raw_text=event.plain_text,
                    matched_text=matched_text,
                    is_at_bot=event.is_at_bot,
                    matched_groups=matched_groups,
                    send_text=lambda text: self.host_send.send_text(guard, text, is_command_reply=True),
                    send_image=lambda raw, note="": self.host_send.send_image_bytes(
                        guard,
                        raw,
                        caption_note=note,
                        is_command_reply=plugin.meta.hide_command_image_replies,
                    ),
                )
                res = await asyncio.wait_for(
                    plugin.handle_command(spec.name, ctx),
                    timeout=rec.policy.command_timeout_seconds,
                )
                res.sent_any = res.sent_any or (guard.sent_count > 0)
                res.send_uncertain = guard.send_uncertain
                if res.sent_any or res.send_uncertain:
                    res.block_propagation = True
                return res

            worker = self._sdk_workers.get(rec.plugin_id)
            if worker is None or not worker.is_alive:
                return PluginCommandResult(handled=False)

            group_id = event.target_id if event.chat_type == "group" else ""
            sdk_kwargs: Dict[str, Any] = {
                "stream_id": event.session_id,
                "user_id": event.sender_id,
                "group_id": group_id,
                "matched_groups": matched_groups,
                "raw_message": event.plain_text,
                "text": matched_text,
                "is_at": event.is_at_bot,
                "is_mentioned": event.is_at_bot,
                "message": {
                    "is_at": event.is_at_bot,
                    "is_mentioned": event.is_at_bot,
                    "raw_message": event.plain_text,
                    "message_info": {
                        "group_info": {"group_id": group_id} if group_id else None,
                        "user_info": {
                            "user_id": event.sender_id,
                            "user_nickname": event.sender_name,
                            "user_cardname": event.sender_card,
                        },
                    },
                },
            }
            raw_res = await worker.invoke_command(
                call_id=call_id,
                command_name=spec.name,
                kwargs=sdk_kwargs,
                timeout=rec.policy.command_timeout_seconds,
            )
            handled = bool(raw_res.get("handled", False))
            block_level = int(raw_res.get("block_level", 0) or 0)
            sent_any = guard.sent_count > 0
            block_prop = (handled and block_level >= 1) or sent_any or guard.send_uncertain
            return PluginCommandResult(
                handled=handled or sent_any,
                message=str(raw_res.get("message") or ""),
                block_propagation=block_prop,
                sent_any=sent_any,
                send_uncertain=guard.send_uncertain,
            )
        except asyncio.TimeoutError:
            guard.revoke()
            logger.warning("插件 %s 命令 %s 执行超时", rec.plugin_id, spec.name)
            return PluginCommandResult(
                handled=guard.sent_count > 0 or guard.send_uncertain,
                block_propagation=guard.sent_count > 0 or guard.send_uncertain,
                sent_any=guard.sent_count > 0,
                send_uncertain=guard.send_uncertain,
            )
        except Exception as exc:
            guard.revoke()
            logger.warning("插件 %s 命令 %s 执行异常: %s", rec.plugin_id, spec.name, exc)
            return PluginCommandResult(
                handled=guard.sent_count > 0 or guard.send_uncertain,
                block_propagation=guard.sent_count > 0 or guard.send_uncertain,
                sent_any=guard.sent_count > 0,
                send_uncertain=guard.send_uncertain,
            )
        finally:
            guard.revoke()
            self._active_guards.pop(call_id, None)

    async def _handle_sdk_capability(
        self,
        plugin_id: str,
        call_id: str,
        capability: str,
        args: Dict[str, Any],
    ) -> Dict[str, Any]:
        rec = self._records.get(plugin_id)
        if rec is None or not rec.enabled:
            raise PermissionError(f"插件 {plugin_id} 已停用")

        if capability == "config.get":
            key = str(args.get("key") or "").strip()
            default = args.get("default")
            cfg = self._config_manager.config
            val: Any = default
            if key in {"bot.qq_account", "bot.qq"}:
                val = self._onebot.bot_qq or default
            elif key == "bot.nickname":
                val = cfg.personality.nickname or default
            elif key == "bot.alias_names":
                val = list(cfg.personality.alias_names)
            return {"success": True, "value": val}

        if capability in {"config.get_plugin", "config.get_all"}:
            worker = self._sdk_workers.get(plugin_id)
            data = dict(worker.handshake.config_data) if (worker is not None and worker.handshake is not None) else {}
            return {"success": True, "value": data}

        guard = self._active_guards.get(call_id)
        if guard is None or guard.plugin_id != plugin_id:
            raise PermissionError("拒绝未绑定有效调用上下文的发送请求")

        if capability == "send.text":
            return await self.host_send.send_text(
                guard,
                str(args.get("text") or ""),
                stream_id=str(args.get("stream_id") or ""),
                is_command_reply=guard.is_command_context,
            )
        if capability == "send.image":
            return await self.host_send.send_image_base64(
                guard,
                str(args.get("image_base64") or ""),
                stream_id=str(args.get("stream_id") or ""),
            )
        if capability == "send.forward":
            raw_msgs = args.get("messages")
            return await self.host_send.send_forward(
                guard,
                raw_msgs if isinstance(raw_msgs, list) else [],
                stream_id=str(args.get("stream_id") or ""),
            )
        raise PermissionError(f"当前宿主未开放能力: {capability}")

    def list_tools(
        self,
        *,
        session_id: str = "",
        chat_type: str = "",
        target_id: str = "",
        allow_send: bool = True,
    ) -> List[Dict[str, Any]]:
        """List authorized enabled proxy plugin tools for describe_plugin_tool / compact catalog hints."""
        eff_sid = session_id.strip()
        eff_plat = ""
        eff_ct = chat_type.strip()
        eff_tid = target_id.strip()
        if eff_sid:
            try:
                p_plat, p_ct, p_tid = parse_session_id(eff_sid)
                eff_plat = p_plat
                eff_ct = eff_ct or p_ct
                eff_tid = eff_tid or p_tid
            except ValueError:
                pass
        out: List[Dict[str, Any]] = []
        for spec in sorted(self._tools.values(), key=lambda s: s.tool_id):
            if not spec.expose_via_proxy:
                continue
            rec = self._records.get(spec.plugin_id)
            if rec is None or not rec.enabled or not rec.policy.allow_tool_calls:
                continue
            if spec.has_side_effects and (not allow_send or not rec.policy.allow_send):
                continue
            if eff_ct and spec.chat_scope != "all" and spec.chat_scope != eff_ct:
                continue
            if eff_ct and eff_tid and not self._policy_allows_chat(rec.policy, chat_type=eff_ct, target_id=eff_tid):
                continue
            if (eff_sid or (eff_ct and eff_tid)) and not self._usage_permission_allows_tool(
                spec.plugin_id,
                session_id=eff_sid,
                platform=eff_plat,
                chat_type=eff_ct,
                target_id=eff_tid,
            )[0]:
                continue
            props = spec.parameters_schema.get("properties") if isinstance(spec.parameters_schema, dict) else {}
            arg_keys = list(props.keys()) if isinstance(props, dict) else []
            out.append(
                {
                    "tool_id": spec.tool_id,
                    "plugin_id": spec.plugin_id,
                    "name": spec.name,
                    "description": spec.brief_description or spec.description,
                    "arg_keys": arg_keys,
                    "requires_session": spec.requires_session,
                    "has_side_effects": spec.has_side_effects,
                    "chat_scope": spec.chat_scope,
                }
            )
        return out

    def describe_tool(
        self,
        tool_id: str,
        *,
        session_id: str = "",
        chat_type: str = "",
        target_id: str = "",
        allow_send: bool = True,
    ) -> Optional[Dict[str, Any]]:
        spec = self._tools.get(tool_id.strip())
        if spec is None or not spec.expose_via_proxy:
            return None
        rec = self._records.get(spec.plugin_id)
        if rec is None or not rec.enabled or not rec.policy.allow_tool_calls:
            return None
        if spec.has_side_effects and (not allow_send or not rec.policy.allow_send):
            return None
        eff_sid = session_id.strip()
        eff_plat = ""
        eff_ct = chat_type.strip()
        eff_tid = target_id.strip()
        if eff_sid:
            try:
                p_plat, p_ct, p_tid = parse_session_id(eff_sid)
                eff_plat = p_plat
                eff_ct = eff_ct or p_ct
                eff_tid = eff_tid or p_tid
            except ValueError:
                pass
        if eff_ct and spec.chat_scope != "all" and spec.chat_scope != eff_ct:
            return None
        if eff_ct and eff_tid and not self._policy_allows_chat(rec.policy, chat_type=eff_ct, target_id=eff_tid):
            return None
        if (eff_sid or (eff_ct and eff_tid)) and not self._usage_permission_allows_tool(
            spec.plugin_id,
            session_id=eff_sid,
            platform=eff_plat,
            chat_type=eff_ct,
            target_id=eff_tid,
        )[0]:
            return None
        return {
            "tool_id": spec.tool_id,
            "plugin_id": spec.plugin_id,
            "name": spec.name,
            "description": spec.description or spec.brief_description,
            "parameters_schema": spec.parameters_schema,
            "requires_session": spec.requires_session,
            "has_side_effects": spec.has_side_effects,
            "chat_scope": spec.chat_scope,
            "catalog_version": self._catalog_ver,
        }

    async def call_top_level_tool(
        self,
        *,
        tool_name: str,
        arguments: Dict[str, Any],
        grant_id: str,
        session_id: str = "",
        display_name: str = "",
        allow_send: bool = False,
        batch_id: str = "",
        is_still_allowed: Optional[Any] = None,
        batch_view: Optional[BatchContextView] = None,
    ) -> PluginToolResult:
        """Dispatch a fixed top-level MCP tool to its native plugin."""
        spec = self._top_level_tools.get(tool_name.strip())
        if spec is None:
            return PluginToolResult(ok=False, error=f"未注册顶层插件工具: {tool_name}")
        rec = self._records.get(spec.plugin_id)
        if rec is None or not rec.enabled:
            return PluginToolResult(ok=False, error=f"插件 {spec.plugin_id} 当前已停用，请先在 WebUI 插件管理中启用。")
        return await self.call_tool(
            tool_id=spec.tool_id,
            arguments=arguments,
            grant_id=grant_id,
            session_id=session_id,
            display_name=display_name,
            allow_send=allow_send,
            batch_id=batch_id,
            is_still_allowed=is_still_allowed,
            batch_view=batch_view,
        )

    async def call_tool(
        self,
        *,
        tool_id: str,
        arguments: Dict[str, Any],
        grant_id: str,
        session_id: str,
        display_name: str,
        allow_send: bool,
        batch_id: str = "",
        is_still_allowed: Optional[Any] = None,
        batch_view: Optional[BatchContextView] = None,
    ) -> PluginToolResult:
        spec = self._tools.get(tool_id.strip())
        if spec is None:
            return PluginToolResult(ok=False, error=f"未找到已启用的插件工具: {tool_id}")

        rec, chat_type, target_id, effective_send, deny_err = self.evaluate_plugin_access(
            spec.plugin_id,
            session_id=session_id,
            require_tool_calls=True,
            require_send=spec.has_side_effects,
            allow_send=allow_send,
            chat_scope=spec.chat_scope,
            requires_session=spec.requires_session,
            allow_unscoped_when_filtered=spec.allow_filtered_listing,
            tool_label=tool_id,
        )
        if deny_err is not None or rec is None:
            return PluginToolResult(ok=False, error=deny_err or f"插件 {spec.plugin_id} 拒绝执行 {tool_id}")

        if spec.validate_args_in_plugin:
            if not isinstance(arguments, dict):
                return PluginToolResult(
                    ok=False,
                    error="参数校验失败: arguments 必须为 JSON 对象",
                    data={"ok": False, "error_type": "invalid_arguments", "error": "arguments 必须为 JSON 对象"},
                )
            validated_args = dict(arguments)
        else:
            try:
                validated_args = validate_tool_arguments(spec.parameters_schema, arguments)
            except ValueError as exc:
                return PluginToolResult(
                    ok=False,
                    error=f"参数校验失败: {exc}",
                    data={"ok": False, "error_type": "invalid_arguments", "error": f"参数校验失败: {exc}"},
                )

        call_id = f"tl_{uuid4().hex[:12]}"
        guard = ScopedSendGuard(
            plugin_id=rec.plugin_id,
            session_id=session_id,
            display_name=display_name or session_id,
            allow_send=effective_send,
            is_still_allowed=lambda pid=rec.plugin_id, sid=session_id, ct=chat_type, tid=target_id, extra=is_still_allowed: (
                bool(
                    (r := self._records.get(pid)) is not None
                    and r.enabled
                    and r.policy.allow_send
                    and (not ct or self._policy_allows_chat(r.policy, chat_type=ct, target_id=tid))
                    and (
                        self._usage_permission_allows_tool(pid, session_id=sid, chat_type=ct, target_id=tid)[0]
                        if sid
                        else self._get_active_usage_permission(pid) is None
                    )
                )
                and (extra() if callable(extra) else True)
            ),
            before_image_send=self._make_before_image_send(rec.plugin_id, session_id),
        )
        self._active_guards[call_id] = guard
        wrapped_view = self._wrap_batch_view_with_policy(rec, batch_view)
        try:
            if rec.kind == "native":
                plugin = self._native_plugins.get(rec.plugin_id)
                if plugin is None:
                    return PluginToolResult(ok=False, error=f"原生插件 {rec.plugin_id} 未加载")
                ctx = PluginToolContext(
                    plugin_id=rec.plugin_id,
                    grant_id=grant_id,
                    session_id=session_id,
                    chat_type=chat_type,
                    target_id=target_id,
                    display_name=display_name or session_id,
                    allow_send=effective_send,
                    batch_id=batch_id,
                    send_text=lambda text: self.host_send.send_text(guard, text),
                    send_image=lambda raw, note="": self.host_send.send_image_bytes(guard, raw, caption_note=note),
                    batch_view=wrapped_view,
                )
                coro = plugin.handle_tool(spec.name, validated_args, ctx)
                if spec.timeout_override_seconds is not None and spec.timeout_override_seconds <= 0:
                    res = await coro
                else:
                    timeout_s = (
                        spec.timeout_override_seconds
                        if spec.timeout_override_seconds is not None
                        else rec.policy.tool_timeout_seconds
                    )
                    res = await asyncio.wait_for(coro, timeout=timeout_s)
                res.sent_any = res.sent_any or (guard.sent_count > 0)
                return res

            worker = self._sdk_workers.get(rec.plugin_id)
            if worker is None or not worker.is_alive:
                return PluginToolResult(ok=False, error=f"插件 {rec.plugin_id} worker 未运行")

            group_id = target_id if chat_type == "group" else ""
            sdk_kwargs: Dict[str, Any] = {
                **validated_args,
                "stream_id": session_id,
                "group_id": group_id,
                "user_id": target_id if chat_type == "private" else "",
            }
            raw_out = await worker.invoke_tool(
                call_id=call_id,
                tool_name=spec.name,
                kwargs=sdk_kwargs,
                timeout=rec.policy.tool_timeout_seconds,
            )
            if isinstance(raw_out, dict):
                return PluginToolResult(
                    ok=bool(raw_out.get("ok", True)),
                    text=str(raw_out.get("content") or raw_out.get("message") or ""),
                    data=raw_out,
                    sent_any=guard.sent_count > 0,
                )
            return PluginToolResult(
                ok=True,
                text=str(raw_out or ""),
                data={"result": raw_out},
                sent_any=guard.sent_count > 0,
            )
        except asyncio.TimeoutError:
            guard.revoke()
            return PluginToolResult(ok=False, error=f"插件工具 {tool_id} 执行超时", sent_any=guard.sent_count > 0)
        except Exception as exc:
            guard.revoke()
            return PluginToolResult(ok=False, error=f"插件工具 {tool_id} 执行失败: {exc}", sent_any=guard.sent_count > 0)
        finally:
            guard.revoke()
            self._active_guards.pop(call_id, None)
