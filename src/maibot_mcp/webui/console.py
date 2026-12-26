"""Local authentication, configuration and static pages shared by both entry points."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from maibot_mcp.source_extensions import installed_path
from pydantic import BaseModel, Field

from maibot_mcp import __version__
from maibot_mcp.core.config import ConfigManager

from .auth import WebUiAuthManager, is_allowed_loopback_host, is_allowed_loopback_origin

STATIC_DIR = Path(__file__).resolve().parent / "static"
SOURCE_BUNDLE = Path(__file__).resolve().parents[1] / "_release" / "silica-source.zip"


def _has_source_bundle() -> bool:
    return (
        not SOURCE_BUNDLE.is_symlink()
        and not SOURCE_BUNDLE.parent.is_symlink()
        and not SOURCE_BUNDLE.parent.is_junction()
        and SOURCE_BUNDLE.is_file()
    )


class WebUiVerifyRequest(BaseModel):
    token: str = Field(max_length=4096)


class WebUiUpdateTokenRequest(BaseModel):
    new_token: str = Field(min_length=10, max_length=4096)


def create_console_app(config_manager: ConfigManager, *, offline: bool) -> FastAPI:
    app = FastAPI(title="Silica", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    webui_auth = WebUiAuthManager(config_manager.data_dir)
    app.state.webui_auth = webui_auth

    _PUBLIC_AUTH_PATHS = frozenset({
        "/api/about",
        "/api/webui/auth/check",
        "/api/webui/auth/verify",
        "/api/webui/auth/logout",
    })
    _SENSITIVE_AUTH_REQUIRED_PREFIXES = (
        "/api/webui/auth/",
        "/api/config",
        "/api/migration",
        "/api/grants",
        "/api/models",
        "/api/modules/",
        "/api/bridge",
        "/api/monitor/simulate",
        "/api/learning/fallback",
    )

    @app.middleware("http")
    async def _loopback_guard(request: Request, call_next: Any) -> Any:
        def _deny(status_code: int, message: str) -> JSONResponse:
            return JSONResponse(
                {"error": message, "detail": message},
                status_code=status_code,
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "X-Frame-Options": "DENY",
                    "Referrer-Policy": "no-referrer",
                },
            )

        if request.client and request.client.host not in ("127.0.0.1", "::1", "testclient"):
            return _deny(403, "Loopback access only")
        host_hdr = request.headers.get("host", "")
        if not is_allowed_loopback_host(host_hdr):
            return _deny(403, "Forbidden Host header")
        path = request.url.path
        if path.startswith("/api/"):
            origin_hdr = request.headers.get("origin", "")
            if origin_hdr and not is_allowed_loopback_origin(
                origin_hdr,
                expected_host=host_hdr,
                expected_scheme=request.url.scheme,
            ):
                return _deny(403, "Cross-origin request denied")
            if request.method not in ("GET", "HEAD", "OPTIONS") and not webui_auth.is_bearer_authenticated(request):
                sec_fetch = request.headers.get("sec-fetch-site", "").strip().lower()
                if sec_fetch in ("cross-site", "same-site"):
                    return _deny(403, "Cross-site or cross-port cookie mutation denied")
            must_authenticate = path not in _PUBLIC_AUTH_PATHS and (
                config_manager.config.server.webui_auth_enabled
                or path.startswith(_SENSITIVE_AUTH_REQUIRED_PREFIXES)
            )
            if must_authenticate and not webui_auth.is_request_authenticated(request):
                return JSONResponse(
                    {"detail": "请先登录 WebUI 控制台", "authenticated": False},
                    status_code=401,
                    headers={
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "X-Frame-Options": "DENY",
                        "Referrer-Policy": "no-referrer",
                    },
                )

            if offline and path not in {"/api/config", "/api/status", "/api/about"} and not path.startswith("/api/webui/auth/"):
                return _deny(409, "离线模式仅提供本机配置和管理登录")

        response = await call_next(request)
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/api/webui/auth/check")
    def webui_auth_check(request: Request) -> Dict[str, Any]:
        enabled = bool(config_manager.config.server.webui_auth_enabled)
        authenticated = (not enabled) or webui_auth.is_request_authenticated(request)
        return {
            "authenticated": authenticated,
            "auth_enabled": enabled,
            "token_source": webui_auth.token_source if authenticated else "",
        }

    @app.post("/api/webui/auth/verify")
    async def webui_auth_verify(body: WebUiVerifyRequest, request: Request, response: Response) -> Dict[str, Any]:
        addr = request.client.host if request.client else "127.0.0.1"
        if webui_auth.attempts.is_blocked(addr):
            raise HTTPException(status_code=429, detail="认证失败次数过多，请稍后再试")
        valid = webui_auth.verify_token(body.token)
        webui_auth.attempts.record(addr, valid)
        if not valid:
            return {"valid": False, "authenticated": False, "message": "管理 Token 无效"}
        raw_sess = await asyncio.to_thread(webui_auth.create_session)
        webui_auth.set_session_cookie(response, raw_sess)
        return {"valid": True, "authenticated": True, "token_source": webui_auth.token_source}

    @app.post("/api/webui/auth/logout")
    async def webui_auth_logout(request: Request, response: Response) -> Dict[str, Any]:
        await asyncio.to_thread(webui_auth.revoke_session, request.cookies.get(webui_auth.cookie_name))
        webui_auth.clear_session_cookie(response)
        return {"ok": True}

    @app.post("/api/webui/auth/update")
    async def webui_auth_update(body: WebUiUpdateTokenRequest, response: Response) -> Dict[str, Any]:
        try:
            raw_sess = await asyncio.to_thread(webui_auth.update_token, body.new_token)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        webui_auth.set_session_cookie(response, raw_sess)
        return {"ok": True, "token_source": webui_auth.token_source}

    @app.post("/api/webui/auth/regenerate")
    async def webui_auth_regenerate(response: Response) -> Dict[str, Any]:
        fresh_token, raw_sess = await asyncio.to_thread(webui_auth.regenerate_token)
        webui_auth.set_session_cookie(response, raw_sess)
        return {"ok": True, "token": fresh_token, "token_source": webui_auth.token_source}

    # Only a trusted source checkout may supply a separately built local console.
    local = installed_path("webui")
    static_dir = STATIC_DIR
    if (
        local is not None
        and config_manager.root_dir == local.parents[2]
        and (local / "index.html").is_file()
        and (local / "index.html").resolve() == local / "index.html"
    ):
        static_dir = local
    app.state.static_dir = static_dir
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
        assets_dir = static_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/")
    def index_page() -> FileResponse:
        return FileResponse(static_dir / "index.html")

    @app.get("/api/about")
    def about() -> JSONResponse:
        return JSONResponse(
            {"version": __version__, "source_available": _has_source_bundle()},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/source")
    def download_source() -> FileResponse:
        # Never archive the installation or user-provided paths at request time.
        if not _has_source_bundle():
            raise HTTPException(
                status_code=503,
                detail="开发目录尚未生成对应源码包。维护者可运行 python scripts/build_release.py --source-only。",
            )
        return FileResponse(
            SOURCE_BUNDLE,
            filename=f"Silica-{__version__}-source.zip",
            media_type="application/zip",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/api/config")
    def get_config() -> Dict[str, Any]:
        return {
            "config": config_manager.to_public_dict(),
            "prompt_version": config_manager.config.prompt_version(),
        }

    @app.put("/api/config")
    async def put_config(body: Dict[str, Any]) -> Dict[str, Any]:
        patch = body["patch"] if "patch" in body and isinstance(body["patch"], dict) else body
        try:
            updated = await config_manager.update(patch)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"配置校验失败: {exc}") from exc
        return {
            "ok": True,
            "config": config_manager.to_public_dict(),
            "prompt_version": updated.prompt_version(),
        }

    return app


def mount_spa(app: FastAPI) -> None:
    static_dir: Path = getattr(app.state, "static_dir", STATIC_DIR)

    @app.get("/{full_path:path}")
    def spa_fallback(full_path: str) -> FileResponse:
        if full_path.startswith("api/") or full_path == "api":
            raise HTTPException(status_code=404, detail="API endpoint not found")
        candidate = (static_dir / full_path).resolve()
        if full_path and candidate.is_relative_to(static_dir.resolve()) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(static_dir / "index.html")


def create_offline_app(config_manager: ConfigManager) -> FastAPI:
    """Deliberately constructs no database, background services, plugins or credentials for agents."""
    app = create_console_app(config_manager, offline=True)

    @app.get("/api/status")
    def offline_status() -> Dict[str, Any]:
        cfg = config_manager.config
        return {
            "offline": True,
            "version": __version__,
            "prompt_version": cfg.prompt_version(),
            "onebot": {
                "enabled": False, "connected": False, "ws_connected": False, "bot_qq": "", "bot_nickname": "",
            },
            "mcp": {"running": False, "port": cfg.server.mcp_port, "url": "", "in_flight_calls": 0},
            "memory": {"enabled": False, "state": "offline"},
            "learning": {"enabled": False, "queue": {}},
            "bridge": {"enabled": False, "running": False, "channels": []},
            "focus_groups": [],
            "stats": dict.fromkeys(("messages", "sessions", "operations", "grants", "traces"), 0),
        }

    mount_spa(app)
    return app
