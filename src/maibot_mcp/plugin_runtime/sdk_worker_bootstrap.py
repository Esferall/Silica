"""Isolated subprocess bootstrap for running unmodified official maibot-plugin-sdk v2 plugins over stdio JSON-Lines."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

import asyncio
import contextvars
import importlib.util
import inspect
import json
import logging
import os
import sys
import tomllib
import types

# CRITICAL: Duplicate raw fd 1 for exclusive JSON-Lines RPC BEFORE importing any plugin or third-party code,
# and redirect raw fd 1 -> fd 2 so print() / C extensions can never corrupt the protocol channel.
_PROTO_FD = os.dup(1)
try:
    os.set_inheritable(_PROTO_FD, False)
except OSError:
    pass
os.dup2(2, 1)
sys.stdout = sys.stderr

_ACTIVE_CALL_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_active_call_id", default="")


def _load_toml_file(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _serialize_tool_schema(comp: Dict[str, Any]) -> Dict[str, Any]:
    """Convert maibot_sdk Tool component parameters list/dict into a strict JSON Schema object."""
    raw_params = comp.get("parameters") or comp.get("metadata", {}).get("parameters")
    if isinstance(raw_params, dict) and raw_params.get("type") == "object":
        schema = dict(raw_params)
        schema.setdefault("additionalProperties", False)
        return schema

    properties: Dict[str, Any] = {}
    required: List[str] = []
    if isinstance(raw_params, list):
        for item in raw_params:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                p_type = str(item.get("type") or item.get("param_type") or "string").strip().lower()
                type_map = {
                    "str": "string",
                    "string": "string",
                    "int": "integer",
                    "integer": "integer",
                    "float": "number",
                    "number": "number",
                    "bool": "boolean",
                    "boolean": "boolean",
                    "list": "array",
                    "array": "array",
                    "dict": "object",
                    "object": "object",
                }
                prop: Dict[str, Any] = {
                    "type": type_map.get(p_type, "string"),
                    "description": str(item.get("description") or "").strip(),
                }
                enum_vals = item.get("enum") or item.get("enum_values")
                if isinstance(enum_vals, list) and enum_vals:
                    prop["enum"] = enum_vals
                if "default" in item and item["default"] is not None:
                    prop["default"] = item["default"]
                properties[name] = prop
                if bool(item.get("required", False)):
                    required.append(name)
            elif hasattr(item, "name"):
                name = str(getattr(item, "name", "") or "").strip()
                if not name:
                    continue
                raw_t = getattr(item, "param_type", None) or getattr(item, "type", "string")
                p_type = str(getattr(raw_t, "value", raw_t) or "string").strip().lower()
                prop = {
                    "type": {
                        "str": "string",
                        "string": "string",
                        "int": "integer",
                        "integer": "integer",
                        "float": "number",
                        "number": "number",
                        "bool": "boolean",
                        "boolean": "boolean",
                        "list": "array",
                        "array": "array",
                        "dict": "object",
                        "object": "object",
                    }.get(p_type, "string"),
                    "description": str(getattr(item, "description", "") or "").strip(),
                }
                enum_vals = getattr(item, "enum_values", None) or getattr(item, "enum", None)
                if isinstance(enum_vals, (list, tuple)) and enum_vals:
                    prop["enum"] = list(enum_vals)
                properties[name] = prop
                if bool(getattr(item, "required", False)):
                    required.append(name)

    out: Dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        out["required"] = required
    return out


class _SdkWorkerRuntime:
    def __init__(self, plugin_dir: Path, data_dir: Path, runtime_dir: Path) -> None:
        self.plugin_dir = plugin_dir.resolve()
        self.data_dir = data_dir.resolve()
        self.runtime_dir = runtime_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self._proto_out = os.fdopen(_PROTO_FD, "wb", buffering=0)
        self._write_lock = asyncio.Lock()
        self._pending_host_calls: Dict[str, asyncio.Future[Any]] = {}
        self._plugin_id: str = ""
        self._manifest: Dict[str, Any] = {}
        self._plugin: Any = None
        self._components: List[Dict[str, Any]] = []
        self._command_handlers: Dict[str, str] = {}
        self._tool_handlers: Dict[str, str] = {}
        self._config_data: Dict[str, Any] = {}
        self._shutdown_event = asyncio.Event()

    async def _send_frame(self, frame: Dict[str, Any]) -> None:
        raw = (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proto_out.write(raw)

    async def _rpc_call_host(
        self,
        method: str,
        plugin_id: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout_ms: Optional[int] = None,
    ) -> Any:
        req_id = f"h_{uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending_host_calls[req_id] = fut
        await self._send_frame(
            {
                "type": "host_call",
                "id": req_id,
                "call_id": _ACTIVE_CALL_ID.get(),
                "method": method,
                "plugin_id": plugin_id or self._plugin_id,
                "payload": payload or {},
            }
        )
        timeout_sec = max(1.0, (float(timeout_ms) / 1000.0) if timeout_ms else 30.0)
        try:
            return await asyncio.wait_for(fut, timeout=timeout_sec)
        finally:
            self._pending_host_calls.pop(req_id, None)

    def _load_plugin_instance(self) -> None:
        from maibot_sdk import MaiBotPlugin
        from maibot_sdk.context import PluginContext, PluginPaths

        manifest_path = self.plugin_dir / "_manifest.json"
        if not manifest_path.is_file():
            manifest_path = self.plugin_dir / "manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"插件缺少 _manifest.json: {self.plugin_dir}")

        self._manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self._plugin_id = str(self._manifest.get("id") or self.plugin_dir.name).strip()

        if str(self.plugin_dir) not in sys.path:
            sys.path.insert(0, str(self.plugin_dir))

        entry_file = self.plugin_dir / "plugin.py"
        if not entry_file.is_file():
            raise FileNotFoundError(f"插件缺少入口文件 plugin.py: {self.plugin_dir}")

        pkg_name = f"maibot_sdk_plugin_{self._plugin_id.replace('.', '_').replace('-', '_')}"
        pkg_mod = types.ModuleType(pkg_name)
        pkg_mod.__path__ = [str(self.plugin_dir)]
        pkg_mod.__package__ = pkg_name
        sys.modules[pkg_name] = pkg_mod

        mod_name = f"{pkg_name}.plugin"
        spec = importlib.util.spec_from_file_location(mod_name, str(entry_file))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法构建插件模块 spec: {entry_file}")
        module = importlib.util.module_from_spec(spec)
        module.__package__ = pkg_name
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)

        plugin_obj: Any = None
        if hasattr(module, "create_plugin") and callable(module.create_plugin):
            plugin_obj = module.create_plugin()
        else:
            for _, attr in inspect.getmembers(module, inspect.isclass):
                if attr is not MaiBotPlugin and issubclass(attr, MaiBotPlugin) and attr.__module__ == module.__name__:
                    plugin_obj = attr()
                    break
        if plugin_obj is None:
            raise RuntimeError("plugin.py 未提供 create_plugin() 或 MaiBotPlugin 子类")

        ctx = PluginContext(
            plugin_id=self._plugin_id,
            rpc_call=self._rpc_call_host,
            paths=PluginPaths(data_dir=self.data_dir, runtime_dir=self.runtime_dir),
        )
        plugin_obj._set_context(ctx)

        # Load and normalize config (prefer data_dir/config.toml, fallback to plugin_dir/config.toml)
        cfg_file = self.data_dir / "config.toml"
        if not cfg_file.is_file():
            cfg_file = self.plugin_dir / "config.toml"
        raw_cfg = _load_toml_file(cfg_file)
        normalized_cfg, _changed = plugin_obj.normalize_plugin_config(raw_cfg)
        plugin_obj.set_plugin_config(normalized_cfg)
        self._config_data = normalized_cfg
        self._plugin = plugin_obj

    async def start(self) -> None:
        self._load_plugin_instance()
        if hasattr(self._plugin, "on_load"):
            res = self._plugin.on_load()
            if inspect.isawaitable(res):
                await res

        raw_comps = self._plugin.get_components() or []
        self._components = raw_comps
        commands: List[Dict[str, Any]] = []
        tools: List[Dict[str, Any]] = []
        for comp in raw_comps:
            ctype = str(comp.get("type") or comp.get("component_type") or "").strip().lower()
            meta = comp.get("metadata") if isinstance(comp.get("metadata"), dict) else {}
            name = str(comp.get("name") or "").strip()
            if not name:
                continue
            if ctype == "command":
                handler_name = str(meta.get("handler_name") or comp.get("handler_name") or "").strip()
                if handler_name:
                    self._command_handlers[name] = handler_name
                commands.append(
                    {
                        "name": name,
                        "pattern": str(
                            comp.get("pattern") or meta.get("command_pattern") or meta.get("pattern") or ""
                        ),
                        "description": str(comp.get("description") or meta.get("description") or ""),
                        "usage": str(meta.get("usage") or ""),
                        "examples": list(meta.get("examples") or []),
                        "aliases": list(comp.get("aliases") or meta.get("aliases") or []),
                    }
                )
            elif ctype == "tool":
                handler_name = str(meta.get("handler_name") or comp.get("handler_name") or "").strip()
                if handler_name:
                    self._tool_handlers[name] = handler_name
                tools.append(
                    {
                        "name": name,
                        "description": str(comp.get("description") or meta.get("description") or ""),
                        "brief_description": str(
                            comp.get("brief_description") or meta.get("brief_description") or meta.get("description") or ""
                        ),
                        "parameters_schema": _serialize_tool_schema(comp),
                        "chat_scope": str(comp.get("chat_scope") or meta.get("chat_scope") or "all"),
                    }
                )

        try:
            config_schema = self._plugin.get_webui_config_schema(
                plugin_id=self._plugin_id,
                plugin_name=str(self._manifest.get("name") or self._plugin_id),
                plugin_version=str(self._manifest.get("version") or "0.0.0"),
                plugin_description=str(self._manifest.get("description") or ""),
                plugin_author=str(
                    (self._manifest.get("author") or {}).get("name", "")
                    if isinstance(self._manifest.get("author"), dict)
                    else self._manifest.get("author", "")
                ),
            )
        except Exception:
            config_schema = {}

        await self._send_frame(
            {
                "type": "ready",
                "plugin_id": self._plugin_id,
                "version": str(self._manifest.get("version") or "0.0.0"),
                "commands": commands,
                "tools": tools,
                "config_data": self._config_data,
                "config_schema": config_schema,
            }
        )

    async def _call_plugin_handler(
        self,
        handler_map: Dict[str, str],
        comp_name: str,
        kwargs: Dict[str, Any],
    ) -> Any:
        handler_name = handler_map.get(comp_name)
        if not handler_name:
            raise LookupError(f"未找到组件处理器: {comp_name}")
        fn = getattr(self._plugin, handler_name)
        sig = inspect.signature(fn)
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        call_kw = kwargs if accepts_var_kw else {k: v for k, v in kwargs.items() if k in sig.parameters}
        out = fn(**call_kw)
        if inspect.isawaitable(out):
            return await out
        return out

    async def _handle_request(self, msg: Dict[str, Any]) -> None:
        req_id = str(msg.get("id") or "")
        op = str(msg.get("op") or "")
        token = _ACTIVE_CALL_ID.set(req_id)
        try:
            if op == "ping":
                await self._send_frame({"type": "response", "id": req_id, "ok": True, "result": {"pong": True}})
                return
            if op == "shutdown":
                if self._plugin is not None and hasattr(self._plugin, "on_unload"):
                    res = self._plugin.on_unload()
                    if inspect.isawaitable(res):
                        await res
                await self._send_frame({"type": "response", "id": req_id, "ok": True, "result": {"stopped": True}})
                self._shutdown_event.set()
                return
            if op == "validate_config":
                raw_cfg = msg.get("config")
                if not isinstance(raw_cfg, dict):
                    raise ValueError("config 必须为字典")
                norm, _ = self._plugin.normalize_plugin_config(raw_cfg)
                await self._send_frame({"type": "response", "id": req_id, "ok": True, "result": {"config": norm}})
                return
            if op == "invoke_command":
                comp_name = str(msg.get("name") or "")
                kwargs = msg.get("kwargs") if isinstance(msg.get("kwargs"), dict) else {}
                out = await self._call_plugin_handler(self._command_handlers, comp_name, kwargs)
                handled = False
                message = ""
                block_level = 0
                if isinstance(out, (tuple, list)):
                    if len(out) >= 1:
                        handled = bool(out[0])
                    if len(out) >= 2 and out[1] is not None:
                        message = str(out[1])
                    if len(out) >= 3 and isinstance(out[2], (int, float)):
                        block_level = int(out[2])
                elif isinstance(out, bool):
                    handled = out
                    block_level = 2 if out else 0
                await self._send_frame(
                    {
                        "type": "response",
                        "id": req_id,
                        "ok": True,
                        "result": {
                            "handled": handled,
                            "message": message,
                            "block_level": block_level,
                        },
                    }
                )
                return
            if op == "invoke_tool":
                comp_name = str(msg.get("name") or "")
                kwargs = msg.get("kwargs") if isinstance(msg.get("kwargs"), dict) else {}
                out = await self._call_plugin_handler(self._tool_handlers, comp_name, kwargs)
                await self._send_frame(
                    {
                        "type": "response",
                        "id": req_id,
                        "ok": True,
                        "result": out if isinstance(out, (dict, list, str, int, float, bool, type(None))) else str(out),
                    }
                )
                return
            raise ValueError(f"不支持的 worker 操作: {op}")
        except Exception as exc:
            await self._send_frame(
                {
                    "type": "response",
                    "id": req_id,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        finally:
            _ACTIVE_CALL_ID.reset(token)

    async def serve_forever(self) -> None:
        loop = asyncio.get_running_loop()
        await self.start()

        def _read_stdin_line() -> bytes:
            return sys.stdin.buffer.readline()

        active_tasks: set[asyncio.Task[None]] = set()
        while not self._shutdown_event.is_set():
            line = await loop.run_in_executor(None, _read_stdin_line)
            if not line:
                break
            try:
                msg = json.loads(line.decode("utf-8"))
            except Exception:
                continue
            mtype = msg.get("type")
            if mtype == "host_response":
                req_id = str(msg.get("id") or "")
                fut = self._pending_host_calls.get(req_id)
                if fut is not None and not fut.done():
                    if msg.get("ok"):
                        fut.set_result(msg.get("result"))
                    else:
                        fut.set_exception(RuntimeError(str(msg.get("error") or "Host capability failed")))
            elif mtype == "request":
                task = asyncio.create_task(self._handle_request(msg))
                active_tasks.add(task)
                task.add_done_callback(active_tasks.discard)

        for task in list(active_tasks):
            task.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    if len(sys.argv) < 4:
        sys.stderr.write("Usage: sdk_worker_bootstrap.py <plugin_dir> <data_dir> <runtime_dir>\n")
        sys.exit(2)
    worker = _SdkWorkerRuntime(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
    try:
        asyncio.run(worker.serve_forever())
    except Exception as exc:
        err_frame = (
            json.dumps({"type": "boot_error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        try:
            worker._proto_out.write(err_frame)
        except Exception:
            pass
        sys.stderr.write(f"Worker boot failed: {exc}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
