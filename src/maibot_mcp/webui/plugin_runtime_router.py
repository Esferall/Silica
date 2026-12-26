"""WebUI REST router for managing installed native & maibot_sdk v2 plugins."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from maibot_mcp.plugin_market.sources import MarketError
from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager


class InstallMarketPluginRequest(BaseModel):
    plugin_id: str
    enabled: bool = True


class UpgradePluginRequest(BaseModel):
    force: bool = False


class UpdatePluginConfigRequest(BaseModel):
    config_data: Optional[Dict[str, Any]] = None
    raw_toml: Optional[str] = None
    policy: Optional[Dict[str, Any]] = None
    usage_permission: Optional[Dict[str, Any]] = None


class UpdatePluginUsagePermissionRequest(BaseModel):
    enabled: bool = False
    allow_users: List[str] = Field(default_factory=list)
    allow_chats: List[str] = Field(default_factory=list)


def create_plugin_runtime_router(*, plugin_runtime: PluginRuntimeManager) -> APIRouter:
    router = APIRouter(prefix="/api/plugins", tags=["plugins"])

    @router.get("")
    def list_installed_plugins() -> Dict[str, Any]:
        return {
            "ok": True,
            "catalog_version": plugin_runtime.catalog_version,
            "plugins": plugin_runtime.list_plugins(),
        }

    @router.post("/install")
    async def install_market_plugin(req: InstallMarketPluginRequest) -> Dict[str, Any]:
        pid = req.plugin_id.strip()
        if not pid:
            raise HTTPException(status_code=400, detail="plugin_id 不能为空")
        try:
            item = await plugin_runtime.install_from_market(pid, enabled=req.enabled)
            return {"ok": True, "plugin": item, "catalog_version": plugin_runtime.catalog_version}
        except MarketError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        except (ValueError, KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"安装插件失败: {exc}") from exc

    @router.post("/{plugin_id}/enable")
    async def enable_plugin(plugin_id: str) -> Dict[str, Any]:
        try:
            item = await plugin_runtime.set_plugin_enabled(plugin_id, True)
            return {"ok": True, "plugin": item, "catalog_version": plugin_runtime.catalog_version}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.post("/{plugin_id}/disable")
    async def disable_plugin(plugin_id: str) -> Dict[str, Any]:
        try:
            item = await plugin_runtime.set_plugin_enabled(plugin_id, False)
            return {"ok": True, "plugin": item, "catalog_version": plugin_runtime.catalog_version}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.post("/{plugin_id}/restart")
    async def restart_plugin(plugin_id: str) -> Dict[str, Any]:
        try:
            item = await plugin_runtime.restart_plugin(plugin_id)
            return {"ok": True, "plugin": item, "catalog_version": plugin_runtime.catalog_version}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.post("/{plugin_id}/upgrade")
    async def upgrade_plugin(plugin_id: str, req: Optional[UpgradePluginRequest] = None) -> Dict[str, Any]:
        try:
            res = await plugin_runtime.upgrade_plugin(plugin_id, force=bool(req.force) if req is not None else False)
            return {"ok": True, **res, "catalog_version": plugin_runtime.catalog_version}
        except MarketError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"升级插件失败: {exc}") from exc

    @router.post("/{plugin_id}/rollback")
    async def rollback_plugin(plugin_id: str) -> Dict[str, Any]:
        try:
            res = await plugin_runtime.rollback_plugin(plugin_id)
            return {"ok": True, **res, "catalog_version": plugin_runtime.catalog_version}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"回滚插件失败: {exc}") from exc

    @router.delete("/{plugin_id}")
    async def uninstall_plugin(plugin_id: str) -> Dict[str, Any]:
        try:
            return await plugin_runtime.uninstall_plugin(plugin_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.get("/{plugin_id}/config")
    def get_plugin_config(plugin_id: str) -> Dict[str, Any]:
        try:
            return {"ok": True, **plugin_runtime.get_plugin_config_payload(plugin_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.put("/{plugin_id}/config")
    async def update_plugin_config(plugin_id: str, req: UpdatePluginConfigRequest) -> Dict[str, Any]:
        try:
            payload = await plugin_runtime.update_plugin_config(
                plugin_id,
                config_data=req.config_data,
                raw_toml=req.raw_toml,
                policy=req.policy,
                usage_permission=req.usage_permission,
            )
            return {"ok": True, **payload}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.put("/{plugin_id}/usage-permission")
    async def update_plugin_usage_permission(
        plugin_id: str,
        req: UpdatePluginUsagePermissionRequest,
    ) -> Dict[str, Any]:
        try:
            usage_perm = await plugin_runtime.update_usage_permission(plugin_id, req.model_dump())
            return {
                "ok": True,
                "plugin_id": plugin_id,
                "usage_permission": usage_perm,
                "catalog_version": plugin_runtime.catalog_version,
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.get("/{plugin_id}/logs")
    def get_plugin_logs(plugin_id: str, limit: int = 100) -> Dict[str, Any]:
        return {"ok": True, "plugin_id": plugin_id, "logs": plugin_runtime.get_plugin_logs(plugin_id, limit=limit)}

    return router
