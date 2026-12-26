"""Loopback-only authenticated Streamable HTTP MCP server."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Dict, Optional, Tuple

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import anyio
import asyncio
import json
import socket
import uvicorn

from maibot_mcp import __version__
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import McpGrantRecord
from maibot_mcp.plugin_runtime.native import agent_features

from .auth import AccessDeniedError, GrantManager
from .protocol import LONG_POLL_TOOLS, MCP_INSTRUCTIONS, McpProtocolService

logger = get_logger("mcp.server")

MAX_REQUEST_BODY_BYTES = 256 * 1024


def _timeout_payload(name: str) -> dict[str, object]:
    if any(name in feature.uncertain_timeout_tools for feature in agent_features()):
        return {
            "ok": False,
            "error_type": "uncertain_outcome",
            "error": "工具超过服务端硬超时，远端受理与扣费状态未知，请勿自动重试。",
        }
    return {"ok": False, "error": "工具执行超过服务端硬超时，请重试。"}


class McpHttpServer:
    """Hosts Streamable HTTP MCP on 127.0.0.1:<port>/mcp with Bearer auth and cancellation tracking."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        grants: GrantManager,
        protocol_service: McpProtocolService,
    ) -> None:
        self._config_manager = config_manager
        self._grants = grants
        self._protocol = protocol_service
        self._pending: Dict[Tuple[str, str], asyncio.Event] = {}
        self._grants.add_revoke_listener(self.cancel_grant_calls)
        self._wait_limiter: Optional[anyio.CapacityLimiter] = None
        self._ordinary_limiter: Optional[anyio.CapacityLimiter] = None
        self._uvicorn_server: Optional[uvicorn.Server] = None
        self._serve_task: Optional[asyncio.Task[None]] = None
        self._listener: Optional[socket.socket] = None
        self._bound_port: int = 0
        self._last_error: str = ""

    @property
    def port(self) -> int:
        return self._bound_port or self._config_manager.config.server.mcp_port

    @property
    def protocol_service(self) -> McpProtocolService:
        return self._protocol

    def status(self) -> Dict[str, Any]:
        running = self._serve_task is not None and not self._serve_task.done()
        return {
            "enabled": self._config_manager.config.server.mcp_enabled,
            "running": running,
            "host": self._config_manager.config.server.host,
            "port": self.port,
            "url": f"http://127.0.0.1:{self.port}/mcp",
            "in_flight_calls": len(self._pending),
            "last_error": self._last_error,
        }

    def build_app(self, port: int) -> Starlette:
        mcp_server = Server("maibot-mcp", version=__version__, instructions=MCP_INSTRUCTIONS)
        allowed_hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
        allowed_origins = [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
        manager = StreamableHTTPSessionManager(
            mcp_server,
            json_response=True,
            stateless=True,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=allowed_hosts,
                allowed_origins=allowed_origins,
            ),
        )

        def _current_grant() -> McpGrantRecord:
            request = mcp_server.request_context.request
            assert request is not None
            return request.scope["state"]["mcp_grant"]

        @mcp_server.list_tools()
        async def list_tools() -> list[types.Tool]:
            grant = _current_grant()
            return self._protocol.tool_definitions(grant)

        @mcp_server.call_tool(validate_input=False)
        async def call_tool(name: str, arguments: Any) -> list[types.TextContent | types.ImageContent]:
            request = mcp_server.request_context.request
            assert request is not None
            grant: McpGrantRecord = request.scope["state"]["mcp_grant"]
            cancel_event: asyncio.Event = request.scope["state"]["mcp_cancel"]
            if self._wait_limiter is None:
                self._wait_limiter = anyio.CapacityLimiter(16)
            if self._ordinary_limiter is None:
                self._ordinary_limiter = anyio.CapacityLimiter(32)
            limiter = self._wait_limiter if name in LONG_POLL_TOOLS else self._ordinary_limiter
            hard_timeout_s = 660 if name in LONG_POLL_TOOLS else 180

            try:
                async with limiter:
                    with anyio.fail_after(hard_timeout_s):
                        return await self._protocol.call_tool(
                            grant=grant,
                            name=name,
                            arguments=arguments if isinstance(arguments, dict) else {},
                            cancel_event=cancel_event,
                        )
            except TimeoutError:
                err_payload = _timeout_payload(name)
                return [
                    types.TextContent(
                        type="text",
                        text=json.dumps(err_payload, ensure_ascii=False),
                    )
                ]
            except asyncio.CancelledError:
                cancel_event.set()
                raise
            except Exception as exc:
                logger.exception("MCP 工具执行未预期异常 (%s): %s", name, exc)
                return [
                    types.TextContent(
                        type="text",
                        text=json.dumps({"ok": False, "error": f"工具执行异常: {exc}"}, ensure_ascii=False),
                    )
                ]
            finally:
                cancel_event.set()

        server_self = self

        class Endpoint:
            async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
                request = Request(scope, receive)

                def _reject(status_code: int, message: str = "MCP request denied") -> JSONResponse:
                    return JSONResponse(
                        {"error": message},
                        status_code=status_code,
                        headers={"Cache-Control": "no-store"},
                    )

                host = request.headers.get("host", "")
                origin = request.headers.get("origin")
                if host not in allowed_hosts or (origin and origin != f"http://{host}"):
                    await _reject(403, "Forbidden host or origin")(scope, receive, send)
                    return
                if request.client and request.client.host not in ("127.0.0.1", "::1", "testclient"):
                    await _reject(403, "Loopback clients only")(scope, receive, send)
                    return
                if request.method == "GET":
                    await _reject(405, "GET SSE not supported in stateless JSON mode")(scope, receive, send)
                    return

                auth = request.headers.get("authorization", "")
                if not auth.startswith("Bearer "):
                    await _reject(401, "Missing Bearer token")(scope, receive, send)
                    return
                try:
                    grant = await asyncio.to_thread(server_self._grants.verify_token_sync, auth[7:])
                except AccessDeniedError:
                    await _reject(401, "Invalid or disabled Bearer token")(scope, receive, send)
                    return

                cancel_event = asyncio.Event()
                pre_key = (grant.grant_id, f"__reading__:{id(cancel_event)}")
                server_self._pending[pre_key] = cancel_event

                body = bytearray()
                payload: Dict[str, Any] = {}
                try:
                    if request.method == "POST":
                        try:
                            with anyio.fail_after(10):
                                async for chunk in request.stream():
                                    body.extend(chunk)
                                    if len(body) > MAX_REQUEST_BODY_BYTES:
                                        await _reject(413, "Request body too large")(scope, receive, send)
                                        return
                            parsed = json.loads(body)
                        except ClientDisconnect:
                            cancel_event.set()
                            return
                        except (ValueError, TimeoutError):
                            await _reject(400, "Invalid JSON-RPC payload")(scope, receive, send)
                            return
                        if not isinstance(parsed, dict):
                            await _reject(400, "JSON-RPC payload must be an object")(scope, receive, send)
                            return
                        payload = parsed

                    scope.setdefault("state", {})["mcp_grant"] = grant
                    scope["state"]["mcp_cancel"] = cancel_event

                    method = payload.get("method")
                    if method == "notifications/cancelled":
                        params = payload.get("params")
                        if isinstance(params, dict):
                            cancelled_id = json.dumps(params.get("requestId"), sort_keys=True)
                            prefix = f"{cancelled_id}#"
                            matching_events = [
                                ev
                                for (owner, pending_id), ev in list(server_self._pending.items())
                                if owner == grant.grant_id
                                and (pending_id == cancelled_id or pending_id.startswith(prefix))
                            ]
                            if len(matching_events) == 1:
                                matching_events[0].set()
                            elif len(matching_events) > 1:
                                logger.debug(
                                    "跳过模糊的 notifications/cancelled (grant=%s, requestId=%s, matches=%d)",
                                    grant.grant_id,
                                    cancelled_id,
                                    len(matching_events),
                                )

                    registered = method == "tools/call" and "id" in payload
                    req_id_str = json.dumps(payload.get("id"), sort_keys=True)
                    req_key = (grant.grant_id, f"{req_id_str}#{id(cancel_event)}")
                    if registered:
                        server_self._pending[req_key] = cancel_event
                finally:
                    server_self._pending.pop(pre_key, None)

                try:
                    # Re-verify grant & cancel_event before AND after DB lookup so mid-flight revocation has zero gap!
                    if cancel_event.is_set():
                        await _reject(401, "Grant revoked or request cancelled")(scope, receive, send)
                        return
                    try:
                        grant = await asyncio.to_thread(server_self._grants.verify_token_sync, auth[7:])
                        scope["state"]["mcp_grant"] = grant
                    except AccessDeniedError:
                        await _reject(401, "Invalid or disabled Bearer token")(scope, receive, send)
                        return
                    if cancel_event.is_set():
                        await _reject(401, "Grant revoked or request cancelled")(scope, receive, send)
                        return

                    sent_once = False
                    disconnect_fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()

                    async def _watch_client_disconnect() -> None:
                        try:
                            while True:
                                msg = await receive()
                                if msg.get("type") == "http.disconnect":
                                    cancel_event.set()
                                    if not disconnect_fut.done():
                                        disconnect_fut.set_result(msg)
                                    return
                                await asyncio.sleep(0)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            cancel_event.set()
                            if not disconnect_fut.done():
                                disconnect_fut.set_result({"type": "http.disconnect"})

                    async def replay() -> Any:
                        nonlocal sent_once
                        if not sent_once:
                            sent_once = True
                            return {"type": "http.request", "body": bytes(body), "more_body": False}
                        return await asyncio.shield(disconnect_fut)

                    watch_task = asyncio.create_task(_watch_client_disconnect())
                    try:
                        await manager.handle_request(scope, replay, send)
                    finally:
                        if not watch_task.done():
                            watch_task.cancel()
                        with anyio.CancelScope(shield=True):
                            await asyncio.gather(watch_task, return_exceptions=True)
                finally:
                    if registered:
                        server_self._pending.pop(req_key, None)
                    cancel_event.set()

        @asynccontextmanager
        async def lifespan(_app: Starlette) -> Any:
            async with manager.run():
                yield

        return Starlette(
            routes=[Route("/mcp", Endpoint(), methods=["POST", "GET", "DELETE"])],
            lifespan=lifespan,
        )

    async def start(self, *, port_override: Optional[int] = None) -> int:
        if self._serve_task is not None and not self._serve_task.done():
            return self._bound_port
        cfg = self._config_manager.config.server
        if not cfg.mcp_enabled and port_override is None:
            logger.info("MCP 服务已禁用，跳过启动")
            return 0

        target_port = cfg.mcp_port if port_override is None else port_override
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", target_port))
            listener.listen(128)
            listener.setblocking(False)
        except OSError as exc:
            listener.close()
            self._last_error = f"MCP 端口 127.0.0.1:{target_port} 绑定失败: {exc}"
            raise RuntimeError(self._last_error) from exc

        actual_port = int(listener.getsockname()[1])
        self._listener = listener
        self._bound_port = actual_port
        self._last_error = ""
        app = self.build_app(actual_port)
        uv_cfg = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=actual_port,
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=3,
        )
        server = uvicorn.Server(uv_cfg)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._uvicorn_server = server
        self._serve_task = asyncio.create_task(server.serve(sockets=[listener]), name="mcp.http")

        for _ in range(100):
            if server.started:
                break
            if self._serve_task.done():
                exc = self._serve_task.exception()
                raise RuntimeError(f"MCP 服务启动失败: {exc}")
            await asyncio.sleep(0.02)

        logger.info("MCP Streamable HTTP 服务已启动: http://127.0.0.1:%d/mcp", actual_port)
        return actual_port

    async def cancel_bridge_turn(self, session_id: str, batch_id: str) -> bool:
        """Local control plane only. Do not cancel other calls sharing the grant."""
        return await self._protocol.cancel_bridge_turn(session_id, batch_id)

    def cancel_grant_calls(self, grant_id: Optional[str] = None) -> None:
        for (owner, _), event in list(self._pending.items()):
            if grant_id is None or owner == grant_id:
                event.set()

    async def stop(self) -> None:
        self.cancel_grant_calls(None)
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True
        if self._serve_task is not None:
            try:
                await asyncio.wait_for(self._serve_task, timeout=3.0)
            except asyncio.TimeoutError:
                if self._uvicorn_server is not None:
                    self._uvicorn_server.force_exit = True
                self._serve_task.cancel()
                try:
                    await asyncio.wait_for(self._serve_task, timeout=1.5)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    pass
            self._serve_task = None
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        self._uvicorn_server = None
        self._bound_port = 0
