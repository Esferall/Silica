"""FastAPI router for MaiBot Plugin Market browsing, on-demand AST scan, and manual overrides."""

from __future__ import annotations

from typing import Any, Dict, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import asyncio

from maibot_mcp.plugin_market.service import MarketSort, PluginMarketService
from maibot_mcp.plugin_market.sources import MarketError, SourceId


class UpdateMarketSettingsRequest(BaseModel):
    information_source: SourceId = "cnb"
    download_source: SourceId = "cnb"


class SetCompatOverrideRequest(BaseModel):
    status: Literal["verified", "incompatible"]
    note: str = Field(default="", max_length=500)
    tested_version: str = Field(default="", max_length=64)


def _raise_http(exc: MarketError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


def create_plugin_market_router(*, market_service: PluginMarketService) -> APIRouter:
    router = APIRouter(prefix="/api/plugin-market", tags=["plugin-market"])

    @router.get("/settings")
    def get_market_settings() -> Dict[str, Any]:
        return {"ok": True, **market_service.get_settings_sync()}

    @router.put("/settings")
    def update_market_settings(req: UpdateMarketSettingsRequest) -> Dict[str, Any]:
        try:
            updated = market_service.update_settings_sync(
                information_source=req.information_source,
                download_source=req.download_source,
            )
            return {"ok": True, **updated}
        except MarketError as exc:
            raise _raise_http(exc) from exc

    @router.get("/search")
    async def search_market_plugins(
        query: str = "",
        category: str = "",
        compat_status: Literal["all", "uncertain", "incompatible", "verified"] = "all",
        sort_by: MarketSort = "name",
        page: int = 1,
        limit: int = 24,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(
                market_service.search_sync,
                query=query,
                category=category,
                compat_status=compat_status,
                sort_by=sort_by,
                page=page,
                limit=limit,
                force_refresh=force_refresh,
            )
        except MarketError as exc:
            raise _raise_http(exc) from exc

    @router.get("/plugins/{plugin_id}/readme")
    async def get_market_plugin_readme(
        plugin_id: str,
        force_refresh: bool = False,
        max_chars: int = 120000,
    ) -> Dict[str, Any]:
        bounded_chars = max(500, min(int(max_chars), 200000))
        try:
            return await asyncio.to_thread(
                market_service.get_readme_sync,
                plugin_id,
                force_refresh=force_refresh,
                max_chars=bounded_chars,
            )
        except MarketError as exc:
            raise _raise_http(exc) from exc

    @router.post("/plugins/{plugin_id}/scan")
    async def scan_market_plugin_source(plugin_id: str) -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(market_service.scan_plugin_sync, plugin_id)
        except MarketError as exc:
            raise _raise_http(exc) from exc

    @router.get("/plugins/{plugin_id}")
    async def get_market_plugin_detail(
        plugin_id: str,
        auto_scan: bool = True,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(
                market_service.get_detail_sync,
                plugin_id,
                auto_scan=auto_scan,
                force_refresh=force_refresh,
            )
        except MarketError as exc:
            raise _raise_http(exc) from exc

    @router.put("/overrides/{plugin_id}")
    def put_compat_override(plugin_id: str, req: SetCompatOverrideRequest) -> Dict[str, Any]:
        try:
            return market_service.set_override_sync(
                plugin_id,
                status=req.status,
                note=req.note,
                tested_version=req.tested_version,
            )
        except MarketError as exc:
            raise _raise_http(exc) from exc

    @router.delete("/overrides/{plugin_id}")
    def delete_compat_override(plugin_id: str) -> Dict[str, Any]:
        try:
            return market_service.delete_override_sync(plugin_id)
        except MarketError as exc:
            raise _raise_http(exc) from exc

    return router
