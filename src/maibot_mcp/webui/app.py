"""FastAPI WebUI backend following strict non-blocking event-loop rules."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import select

import asyncio
import json

from maibot_mcp import __version__
from maibot_mcp.core.config import AppConfig, ChatOverrideConfig, ConfigManager
from maibot_mcp.core.data_migrator import (
    MigrationOptions,
    inspect_maibot_source,
    migrate_from_maibot_sync,
)
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.logging import get_logger, get_recent_logs
from maibot_mcp.learning.codex_pool import PoolAction
from maibot_mcp.core.maibot_importer import parse_maibot_bot_config_toml
from maibot_mcp.core.models import (
    ChatSessionRecord,
    McpGrantRecord,
    McpOperationRecord,
    MessageRecord,
    ReasoningTraceRecord,
)
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.focus.sharing import rule_matches
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import MCP_INSTRUCTIONS, McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.plugin_market.service import PluginMarketService
from maibot_mcp.onebot.client import OneBotClient, OneBotError

from .auth import validate_public_url
from .console import STATIC_DIR as STATIC_DIR, create_console_app, mount_spa
from .learning_router import create_learning_router
from .memory_router import create_memory_admin_router
from .modules_router import create_modules_router
from .monitor_router import create_monitor_router
from .simulation import SimulationRequest, run_simulation
from .agent import AgentConsole, AgentRequest
from .plugin_market_router import create_plugin_market_router
from .plugin_runtime_router import create_plugin_runtime_router

if TYPE_CHECKING:
    from maibot_mcp.bridge.manager import EmbeddedBridgeManager
    from maibot_mcp.core.schedule import ScheduleService
    from maibot_mcp.emoji.manager import EmojiManager
    from maibot_mcp.learning.service import LearningService
    from maibot_mcp.media.files import ChatFileManager
    from maibot_mcp.media.local_dirs import LocalDirectoryService
    from maibot_mcp.media.tts import VoiceTtsService
    from maibot_mcp.memory.service import MemoryService
    from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager

logger = get_logger("webui")



class CancelTurnRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    batch_id: str = Field(min_length=1, max_length=200)
    attempt: int = Field(ge=1, strict=True)


class CreateGrantRequest(BaseModel):
    name: str = "Antigravity"
    focus_group_id: str = "default"
    allowed_chat_type: str = ""
    allowed_session_ids: List[str] = Field(default_factory=list)
    allow_send: bool = True
    allow_images: bool = True
    allow_reactions: bool = True
    allow_poke: bool = True
    allow_files: bool = True
    allow_background_tasks: bool = False


class UpdateGrantRequest(BaseModel):
    name: Optional[str] = None
    focus_group_id: Optional[str] = None
    allowed_chat_type: Optional[str] = None
    allowed_session_ids: Optional[List[str]] = None
    enabled: Optional[bool] = None
    allow_send: Optional[bool] = None
    allow_images: Optional[bool] = None
    allow_reactions: Optional[bool] = None
    allow_poke: Optional[bool] = None
    allow_files: Optional[bool] = None
    allow_background_tasks: Optional[bool] = None


class ConfigPatchRequest(BaseModel):
    patch: Dict[str, Any] = Field(default_factory=dict)


class ImportMaiBotConfigRequest(BaseModel):
    toml_content: str
    apply: bool = False


class MaiBotMigrationInspectRequest(BaseModel):
    source_root: str = ""


class MaiBotMigrationExecuteRequest(BaseModel):
    source_root: str = ""
    include_a_memorix: bool = True
    include_learning: bool = True
    include_emojis: bool = True
    include_sharing_groups: bool = True
    sync_embedding_dimension: bool = True
    backup_existing: bool = True


class MemorySearchRequest(BaseModel):
    query: str
    session_id: str = ""
    mode: str = "search"
    limit: int = 8


class ModelTestRequest(BaseModel):
    task_name: str = "memory"


class FetchModelsRequest(BaseModel):
    provider_name: str = ""
    base_url: str = ""
    api_key: str = ""


class DirectModelTestRequest(BaseModel):
    provider: str
    model_identifier: str
    model_type: str = "text_embedding"
    dimension: int = 0


class ProviderTestRequest(BaseModel):
    provider_name: str


class SessionSettingsUpdateRequest(BaseModel):
    paused: str = "inherit"
    learn_expression: str = "inherit"
    use_expression: str = "inherit"
    learn_jargon: str = "inherit"
    use_jargon: str = "inherit"
    custom_prompt: str = ""


def _build_agent_snippets(mcp_url: str, grant: McpGrantRecord, token_placeholder: str) -> Dict[str, Any]:
    antigravity_config = {
        "mcpServers": {
            "maibot-mcp": {
                "serverUrl": mcp_url,
                "headers": {
                    "Authorization": f"Bearer {token_placeholder}",
                },
            }
        }
    }
    codex_toml = (
        '[mcp_servers.maibot_mcp]\n'
        f'url = "{mcp_url}"\n'
        'http_headers = { Authorization = "Bearer ' + token_placeholder + '" }\n'
    )
    worker_prompt = (
        f"{MCP_INSTRUCTIONS}\n\n"
        f"当前绑定的 Focus 会话组：{grant.focus_group_id}（授权名：{grant.name}）。\n"
        "请保持循环运行：\n"
        "- 先调用 list_focus_chats 了解当前会话列表，再以 known_prompt_version='' 首次调用 wait_events（后续回传服务端返回的 prompt_version）。\n"
        "- 收到新事件后，始终通过 plan_reply 决策；决定回复时调用 send_and_wait，然后继续处理返回的 wait_result。\n"
        "- 若 wait_result.status == 'idle'，直接再次调用 wait_events。\n"
        "- 若消息带图且宿主将 ImageContent 存为本地临时文件，先用 read_file 查看图片内容再自然回复，并可在 plan_reply 中顺手附带 image_captions。\n"
        "- 如果你没有收到新消息或用户要求暂停，请勿伪造发言。"
    )
    background_worker_prompt = (
        "你是 Silica 的独立后台学习与记忆整理 Worker（不要调用 wait_events 或向前台发送 QQ 消息）。\n"
        "请按以下步骤处理积压的后台任务：\n"
        "1. 调用 claim_background_tasks(limit=5) 拉取待处理的 chat_learn / image_caption / emoji_tag 任务。\n"
        "2. 若 claimed_count == 0，直接汇报“当前无待处理后台学习任务”并结束本次轮次。\n"
        "3. 对每个任务：\n"
        "   - chat_learn：提炼 2~4 句摘要 summary、本人原话 person_facts:[{person_id, nickname, fact, source_line}]、口语表达 expressions(situation/style/source_line) 和群黑话 jargons(content/meaning/source_line)。source_line 填 [#行号] 中的整数，排除 Bot 自己和黑名单用户的发言。\n"
        "   - image_caption：用 read_file 查看对应的落盘图片，写出客观简洁的中文画面描述 description（<=120字）。\n"
        "   - emoji_tag：用 read_file 查看对应的表情包图片，给出简短描述 description、情绪标签 emotion_tags 和画面元素标签 content_tags。\n"
        "   - text_learn：按 payload.kind（expression 或 jargon）从文本分段抽取候选数组 candidates:[{title, description, evidence}]。\n"
        "   - memory_extract：从长文本分段中提炼长期记忆 memories:[{text, kind:'note'|'summary', tags:[...]}] 与人物原文 person_facts:[{person_id, nickname, fact, source_line}]。source_line 从任务 text 首行开始计为 1，包含空行。缺少明确人物 ID 时返回空列表。\n"
        "4. 一次性调用 submit_background_results(results=[...]) 回写服务端，服务端会自动调用向量模型入库。"
    )
    return {
        "mcp_url": mcp_url,
        "antigravity_mcp_json": json.dumps(antigravity_config, ensure_ascii=False, indent=2),
        "codex_toml": codex_toml,
        "worker_prompt": worker_prompt,
        "background_worker_prompt": background_worker_prompt,
    }


def create_webui_app(
    *,
    config_manager: ConfigManager,
    db: DatabaseManager,
    onebot: OneBotClient,
    focus_manager: FocusManager,
    grants: GrantManager,
    mcp_server: McpHttpServer,
    memory_service: Optional["MemoryService"] = None,
    llm_client: Optional[OpenAICompatClient] = None,
    emoji_manager: Optional["EmojiManager"] = None,
    learning_service: Optional["LearningService"] = None,
    chat_files: Optional["ChatFileManager"] = None,
    local_dirs: Optional["LocalDirectoryService"] = None,
    schedule_service: Optional["ScheduleService"] = None,
    voice_tts: Optional["VoiceTtsService"] = None,
    plugin_market: Optional[PluginMarketService] = None,
    plugin_runtime: Optional["PluginRuntimeManager"] = None,
    bridge_manager: Optional["EmbeddedBridgeManager"] = None,
    watchdog_status_getter: Optional[Callable[[], Dict[str, Any]]] = None,
    **extension_services: Any,
) -> FastAPI:
    app = create_console_app(config_manager, offline=False)
    webui_auth = app.state.webui_auth

    def _db_stats_sync() -> Dict[str, int]:
        with db.session(auto_commit=False) as session:
            msg_count = int(session.exec(select(func.count()).select_from(MessageRecord)).one())
            chat_count = int(session.exec(select(func.count()).select_from(ChatSessionRecord)).one())
            op_count = int(session.exec(select(func.count()).select_from(McpOperationRecord)).one())
            grant_count = int(session.exec(select(func.count()).select_from(McpGrantRecord)).one())
            trace_count = int(session.exec(select(func.count()).select_from(ReasoningTraceRecord)).one())
        return {
            "messages": msg_count,
            "sessions": chat_count,
            "operations": op_count,
            "grants": grant_count,
            "traces": trace_count,
        }

    @app.get("/api/status")
    async def get_status(request: Request) -> Dict[str, Any]:
        stats = await asyncio.to_thread(_db_stats_sync)
        is_authed = webui_auth.is_request_authenticated(request)
        learning_st = (
            await asyncio.to_thread(learning_service.status_sync)
            if learning_service is not None
            else {"enabled": False, "queue": {}}
        )
        srv_cfg = config_manager.config.server
        watchdog_st = (
            watchdog_status_getter()
            if watchdog_status_getter is not None
            else {
                "loop_name": "main",
                "enabled": bool(srv_cfg.event_loop_watchdog_enabled),
                "interval_seconds": 1.0,
                "warn_threshold_seconds": float(srv_cfg.event_loop_watchdog_warn_seconds),
                "lag_count": 0,
                "max_lag_seconds": 0.0,
                "last_lag_seconds": 0.0,
                "last_lag_at": None,
                "started_at": None,
                "recent_lags": [],
            }
        )
        return {
            "version": __version__,
            "offline": False,
            "plugin_workspaces": plugin_runtime.list_workspaces() if plugin_runtime else [],
            "prompt_version": config_manager.config.prompt_version(),
            "onebot": onebot.status(),
            "mcp": mcp_server.status(),
            "anti_slop": mcp_server.protocol_service.anti_slop_status(),
            "memory": (
                await asyncio.to_thread(memory_service.status)
                if memory_service is not None
                else {"enabled": False, "state": "unmounted"}
            ),
            "learning": learning_st,
            "bridge": (
                await asyncio.to_thread(bridge_manager.status_sync, include_sensitive_paths=is_authed)
                if bridge_manager is not None
                else {"enabled": False, "running": False, "channels": []}
            ),
            "focus_groups": [rt.snapshot() for rt in focus_manager.list_runtimes()],
            "watchdog": watchdog_st,
            "stats": stats,
        }

    @app.post("/api/config/import-maibot")
    async def import_maibot_config(req: ImportMaiBotConfigRequest) -> Dict[str, Any]:
        if not req.toml_content.strip():
            raise HTTPException(status_code=400, detail="请先选择或粘贴 MaiBot 的 bot_config.toml 内容")
        if not req.apply:
            try:
                patch, imported_items, skipped_items = await asyncio.to_thread(
                    parse_maibot_bot_config_toml,
                    req.toml_content,
                    base_config=config_manager.config,
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"解析 MaiBot bot_config.toml 失败: {exc}") from exc
            return {
                "ok": True,
                "applied": False,
                "imported_items": imported_items,
                "skipped_items": skipped_items,
                "preview_patch": patch,
            }

        def _locked_parse_and_patch(cur_cfg: AppConfig) -> Tuple[Dict[str, Any], Tuple[List[str], List[str]]]:
            p, imp, skp = parse_maibot_bot_config_toml(req.toml_content, base_config=cur_cfg)
            return p, (imp, skp)

        try:
            updated, (imported_items, skipped_items) = await config_manager.apply_transform(_locked_parse_and_patch)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"解析或应用 MaiBot bot_config.toml 失败: {exc}") from exc
        return {
            "ok": True,
            "applied": True,
            "imported_items": imported_items,
            "skipped_items": skipped_items,
            "config": config_manager.to_public_dict(),
            "prompt_version": updated.prompt_version(),
        }

    migration_lock = asyncio.Lock()

    @app.post("/api/migration/maibot/inspect")
    async def inspect_maibot_migration(req: MaiBotMigrationInspectRequest) -> Dict[str, Any]:
        src = req.source_root.strip()
        if not src:
            raise HTTPException(status_code=400, detail="请提供源 MaiBot 目录路径")
        try:
            return await asyncio.to_thread(inspect_maibot_source, Path(src))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"扫描源目录失败: {exc}") from exc

    @app.post("/api/migration/maibot/execute")
    async def execute_maibot_migration(req: MaiBotMigrationExecuteRequest) -> Dict[str, Any]:
        src = req.source_root.strip()
        if not src:
            raise HTTPException(status_code=400, detail="请提供源 MaiBot 目录路径")

        async def _run_full_migration() -> Dict[str, Any]:
            async with migration_lock:
                restart_memory = req.include_a_memorix and memory_service is not None
                if restart_memory and memory_service is not None:
                    await memory_service.stop()
                try:
                    opts = MigrationOptions(
                        include_a_memorix=req.include_a_memorix,
                        include_learning=req.include_learning,
                        include_emojis=req.include_emojis,
                        include_sharing_groups=req.include_sharing_groups,
                        sync_embedding_dimension=req.sync_embedding_dimension,
                        backup_existing=req.backup_existing,
                    )
                    report = await config_manager.run_serialized_sync(
                        migrate_from_maibot_sync,
                        source_root=Path(src),
                        config_manager=config_manager,
                        db=db,
                        options=opts,
                    )
                    if req.include_emojis and emoji_manager is not None:
                        await asyncio.to_thread(emoji_manager.reload_indices_sync)
                    if report.config_updates or report.sharing_groups_merged > 0:
                        await focus_manager.on_config_reload(config_manager.config)
                except FileNotFoundError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(status_code=500, detail=f"迁移执行失败: {exc}") from exc
                finally:
                    if restart_memory and memory_service is not None:
                        await memory_service.start()
                return {
                    **report.to_dict(),
                    "config": config_manager.to_public_dict(),
                    "memory_status": (
                        await asyncio.to_thread(memory_service.status)
                        if memory_service is not None
                        else {}
                    ),
                }

        task = asyncio.create_task(_run_full_migration())
        return await asyncio.shield(task)

    @app.post("/api/maintenance/cleanup-cache")
    async def maintenance_cleanup_cache() -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台维护服务未挂载")
        result = await learning_service.run_cache_cleanup_now()
        return {"ok": True, **result}

    @app.post("/api/onebot/test")
    async def test_onebot() -> Dict[str, Any]:
        try:
            result = await onebot.test_connection()
            return result
        except OneBotError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/onebot/directory")
    async def get_onebot_directory() -> Dict[str, Any]:
        try:
            groups = await onebot.refresh_groups()
            friends = await onebot.refresh_friends()
        except OneBotError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"groups": groups, "friends": friends}

    @app.get("/api/grants")
    def list_grants() -> Dict[str, Any]:
        return {"grants": grants.list_grants_sync()}

    @app.post("/api/grants")
    async def create_grant(req: CreateGrantRequest) -> Dict[str, Any]:
        rt = focus_manager.get_runtime(req.focus_group_id)
        if rt is None:
            raise HTTPException(status_code=400, detail=f"Focus 会话组 {req.focus_group_id!r} 不存在")
        req_ct = req.allowed_chat_type.strip().lower()
        if req_ct in ("group", "private") and not any(r.chat_type in ("*", req_ct) for r in rt.config.targets):
            raise HTTPException(
                status_code=400,
                detail=f"allowed_chat_type={req_ct!r} 与 Focus 会话组 {req.focus_group_id!r} 的规则无交集",
            )
        for sid in req.allowed_session_ids:
            cleaned_sid = sid.strip()
            if cleaned_sid and not McpProtocolService._session_allowed_in_runtime(rt, cleaned_sid):
                raise HTTPException(status_code=400, detail=f"会话 {cleaned_sid!r} 不在 Focus 会话组 {req.focus_group_id!r} 允许范围内")
        try:
            record, plaintext = await asyncio.to_thread(
                grants.create_grant_sync,
                name=req.name,
                focus_group_id=req.focus_group_id,
                allowed_chat_type=req.allowed_chat_type,
                allowed_session_ids=req.allowed_session_ids,
                allow_send=req.allow_send,
                allow_images=req.allow_images,
                allow_reactions=req.allow_reactions,
                allow_poke=req.allow_poke,
                allow_files=req.allow_files,
                allow_background_tasks=req.allow_background_tasks,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        mcp_url = mcp_server.status()["url"]
        return {
            "grant": grants.to_public_dict(record),
            "token": plaintext,
            "snippets": _build_agent_snippets(mcp_url, record, plaintext),
        }

    @app.patch("/api/grants/{grant_id}")
    async def patch_grant(grant_id: str, req: UpdateGrantRequest) -> Dict[str, Any]:
        patch = {k: v for k, v in req.model_dump().items() if v is not None}
        existing_grant = await asyncio.to_thread(grants.get_grant_sync, grant_id)
        if existing_grant is None:
            raise HTTPException(status_code=404, detail="授权不存在")
        target_fg = str(patch.get("focus_group_id") or existing_grant.focus_group_id)
        rt = focus_manager.get_runtime(target_fg)
        if rt is None:
            raise HTTPException(status_code=400, detail=f"Focus 会话组 {target_fg!r} 不存在")
        target_ct = str(patch.get("allowed_chat_type") if "allowed_chat_type" in patch else existing_grant.allowed_chat_type).strip().lower()
        if target_ct in ("group", "private") and not any(r.chat_type in ("*", target_ct) for r in rt.config.targets):
            raise HTTPException(
                status_code=400,
                detail=f"allowed_chat_type={target_ct!r} 与 Focus 会话组 {target_fg!r} 的规则无交集",
            )
        target_sids = patch["allowed_session_ids"] if "allowed_session_ids" in patch else grants.to_public_dict(existing_grant)["allowed_session_ids"]
        for sid in target_sids:
            cleaned_sid = str(sid).strip()
            if cleaned_sid and not McpProtocolService._session_allowed_in_runtime(rt, cleaned_sid):
                raise HTTPException(status_code=400, detail=f"会话 {cleaned_sid!r} 不在 Focus 会话组 {target_fg!r} 允许范围内")
        old_sids = set(grants.to_public_dict(existing_grant)["allowed_session_ids"])
        try:
            updated = await asyncio.to_thread(grants.update_grant_sync, grant_id, patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="授权不存在")
        new_sids = set(grants.to_public_dict(updated)["allowed_session_ids"])
        scope_narrowed = (
            (not updated.enabled)
            or (existing_grant.allow_send and not updated.allow_send)
            or (existing_grant.allow_images and not updated.allow_images)
            or (existing_grant.allow_reactions and not updated.allow_reactions)
            or (existing_grant.allow_poke and not updated.allow_poke)
            or (existing_grant.allow_files and not updated.allow_files)
            or (existing_grant.allow_background_tasks and not updated.allow_background_tasks)
            or (existing_grant.focus_group_id != updated.focus_group_id)
            or (existing_grant.allowed_chat_type != updated.allowed_chat_type and updated.allowed_chat_type != "")
            or (not old_sids and bool(new_sids))
            or bool(old_sids - new_sids)
        )
        if scope_narrowed:
            mcp_server.cancel_grant_calls(grant_id)
        return {"grant": grants.to_public_dict(updated)}

    @app.post("/api/grants/{grant_id}/rotate")
    async def rotate_grant(grant_id: str) -> Dict[str, Any]:
        result = await asyncio.to_thread(grants.rotate_grant_sync, grant_id)
        if result is None:
            raise HTTPException(status_code=404, detail="授权不存在")
        record, plaintext = result
        mcp_server.cancel_grant_calls(grant_id)
        mcp_url = mcp_server.status()["url"]
        return {
            "grant": grants.to_public_dict(record),
            "token": plaintext,
            "snippets": _build_agent_snippets(mcp_url, record, plaintext),
        }

    @app.delete("/api/grants/{grant_id}")
    async def delete_grant(grant_id: str) -> Dict[str, Any]:
        deleted = await asyncio.to_thread(grants.delete_grant_sync, grant_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="授权不存在")
        mcp_server.cancel_grant_calls(grant_id)
        return {"ok": True}

    @app.get("/api/snippets/{grant_id}")
    def get_snippets(grant_id: str) -> Dict[str, Any]:
        record = grants.get_grant_sync(grant_id)
        if record is None:
            raise HTTPException(status_code=404, detail="授权不存在")
        mcp_url = mcp_server.status()["url"]
        placeholder = f"<{record.token_prefix}...请替换为创建时保存的完整Token>"
        return _build_agent_snippets(mcp_url, record, placeholder)

    @app.post("/api/focus/{group_id}/pause")
    async def pause_focus(group_id: str) -> Dict[str, Any]:
        rt = focus_manager.get_runtime(group_id)
        if rt is None:
            raise HTTPException(status_code=404, detail="Focus 会话组不存在")
        rt.pause()
        return {"ok": True, "group": rt.snapshot()}

    @app.post("/api/focus/{group_id}/resume")
    async def resume_focus(group_id: str) -> Dict[str, Any]:
        rt = focus_manager.get_runtime(group_id)
        if rt is None:
            raise HTTPException(status_code=404, detail="Focus 会话组不存在")
        rt.resume()
        return {"ok": True, "group": rt.snapshot()}

    @app.post("/api/focus/{group_id}/reset")
    async def reset_focus(group_id: str) -> Dict[str, Any]:
        rt = focus_manager.get_runtime(group_id)
        if rt is None:
            raise HTTPException(status_code=404, detail="Focus 会话组不存在")
        await rt.reset_checkpoint()
        return {"ok": True, "group": rt.snapshot()}

    def _resolve_session_groups(rec: ChatSessionRecord) -> Dict[str, List[Dict[str, Any]]]:
        cfg = config_manager.config
        f_groups = [
            {"id": g.id, "name": g.name, "enabled": g.enabled}
            for g in cfg.focus_groups
            if any(rule_matches(rule, rec.platform, rec.chat_type, rec.target_id) for rule in g.targets)
        ]
        s_groups = [
            {
                "id": g.id,
                "name": g.name,
                "color": g.color,
                "enabled": g.enabled,
                "share_expression": g.share_expression,
                "share_jargon": g.share_jargon,
                "share_memory": g.share_memory,
            }
            for g in cfg.sharing_groups
            if any(rule_matches(rule, rec.platform, rec.chat_type, rec.target_id) for rule in g.targets)
        ]
        return {"focus_groups": f_groups, "sharing_groups": s_groups}

    @app.get("/api/sessions")
    def list_sessions() -> Dict[str, Any]:
        with db.session(auto_commit=False) as session:
            stmt = select(ChatSessionRecord).order_by(ChatSessionRecord.last_active_at.desc())  # type: ignore[union-attr]
            records = list(session.exec(stmt).all())
            counts_stmt = select(MessageRecord.session_id, func.count()).group_by(MessageRecord.session_id)
            count_map = {str(sid): int(cnt) for sid, cnt in session.exec(counts_stmt).all()}
        cfg = config_manager.config
        items: List[Dict[str, Any]] = []
        for rec in records:
            groups_info = _resolve_session_groups(rec)
            override = cfg.chat_overrides.get(rec.session_id, ChatOverrideConfig())
            items.append(
                {
                    "session_id": rec.session_id,
                    "platform": rec.platform,
                    "chat_type": rec.chat_type,
                    "target_id": rec.target_id,
                    "display_name": rec.display_name or rec.session_id,
                    "last_active_at": rec.last_active_at,
                    "message_count": count_map.get(rec.session_id, 0),
                    "focus_groups": groups_info["focus_groups"],
                    "sharing_groups": groups_info["sharing_groups"],
                    "override": override.model_dump(mode="json"),
                }
            )
        return {"sessions": items}

    @app.get("/api/sessions/{session_id}")
    def get_session_detail(session_id: str) -> Dict[str, Any]:
        with db.session(auto_commit=False) as session:
            rec = session.get(ChatSessionRecord, session_id)
            if rec is None:
                raise HTTPException(status_code=404, detail="聊天流不存在")
            msg_count = int(
                session.exec(
                    select(func.count()).select_from(MessageRecord).where(MessageRecord.session_id == session_id)
                ).one()
            )
        cfg = config_manager.config
        groups_info = _resolve_session_groups(rec)
        override = cfg.chat_overrides.get(session_id, ChatOverrideConfig())
        return {
            "session": {
                "session_id": rec.session_id,
                "platform": rec.platform,
                "chat_type": rec.chat_type,
                "target_id": rec.target_id,
                "display_name": rec.display_name or rec.session_id,
                "last_active_at": rec.last_active_at,
                "created_at": rec.created_at,
                "message_count": msg_count,
                "focus_groups": groups_info["focus_groups"],
                "sharing_groups": groups_info["sharing_groups"],
                "override": override.model_dump(mode="json"),
                "global_defaults": {
                    "use_expression": cfg.learning.use_expression,
                    "learn_expression": cfg.learning.learn_expression,
                    "use_jargon": cfg.learning.use_jargon,
                    "learn_jargon": cfg.learning.learn_jargon,
                },
            }
        }

    @app.put("/api/sessions/{session_id}/settings")
    async def update_session_settings(session_id: str, req: SessionSettingsUpdateRequest) -> Dict[str, Any]:
        validated = ChatOverrideConfig.model_validate(req.model_dump())
        current_overrides = {k: v.model_dump(mode="json") for k, v in config_manager.config.chat_overrides.items()}
        is_default = (
            validated.paused == "inherit"
            and validated.learn_expression == "inherit"
            and validated.use_expression == "inherit"
            and validated.learn_jargon == "inherit"
            and validated.use_jargon == "inherit"
            and not validated.custom_prompt.strip()
        )
        if is_default:
            current_overrides.pop(session_id, None)
        else:
            current_overrides[session_id] = validated.model_dump(mode="json")
        # Mirror custom_prompt into personality.chat_prompts so foreground prompt injection picks it up immediately.
        chat_prompts = dict(config_manager.config.personality.chat_prompts)
        if validated.custom_prompt.strip():
            chat_prompts[session_id] = validated.custom_prompt.strip()
        else:
            chat_prompts.pop(session_id, None)
        updated = await config_manager.update(
            {
                "chat_overrides": current_overrides,
                "personality": {"chat_prompts": chat_prompts},
            }
        )
        return {
            "ok": True,
            "override": updated.chat_overrides.get(session_id, ChatOverrideConfig()).model_dump(mode="json"),
            "prompt_version": updated.prompt_version(),
        }

    @app.get("/api/operations")
    def list_operations(limit: int = 40) -> Dict[str, Any]:
        bounded = max(1, min(limit, 200))
        with db.session(auto_commit=False) as session:
            stmt = select(McpOperationRecord).order_by(McpOperationRecord.id.desc()).limit(bounded)  # type: ignore[union-attr]
            ops = list(session.exec(stmt).all())
            session_ids = {op.target_session_id for op in ops if op.target_session_id}
            name_map: Dict[str, str] = {}
            if session_ids:
                s_stmt = select(ChatSessionRecord).where(ChatSessionRecord.session_id.in_(session_ids))  # type: ignore[union-attr]
                for chat in session.exec(s_stmt).all():
                    name_map[chat.session_id] = chat.display_name or chat.session_id
        items: List[Dict[str, Any]] = []
        for op in ops:
            try:
                receipt = json.loads(op.receipt_json or "{}")
            except ValueError:
                receipt = {}
            items.append(
                {
                    "id": op.id,
                    "grant_id": op.grant_id,
                    "idempotency_key": op.idempotency_key,
                    "plan_id": op.plan_id,
                    "operation_type": op.operation_type,
                    "session_id": op.target_session_id,
                    "display_name": name_map.get(op.target_session_id, receipt.get("display_name") or op.target_session_id),
                    "status": op.status,
                    "sent_count": receipt.get("sent_count", 0),
                    "total_bubbles": receipt.get("total_bubbles", 0),
                    "aborted_stale": receipt.get("aborted_stale", False),
                    "error_message": op.error_message,
                    "created_at": op.created_at,
                }
            )
        return {"operations": items}

    @app.get("/api/logs/recent")
    def recent_logs(limit: int = 150) -> Dict[str, Any]:
        return {"logs": get_recent_logs(limit=max(1, min(limit, 500)))}

    @app.get("/api/memory/status")
    def memory_status() -> Dict[str, Any]:
        if memory_service is None:
            return {"enabled": False, "state": "unmounted"}
        return memory_service.status()

    @app.post("/api/memory/search")
    async def memory_search(req: MemorySearchRequest) -> Dict[str, Any]:
        if memory_service is None:
            raise HTTPException(status_code=503, detail="长期记忆服务未挂载")
        return await memory_service.search_memory(
            req.query,
            session_id=req.session_id,
            mode=req.mode,
            limit=req.limit,
        )

    @app.post("/api/memory/summarize-now")
    async def memory_summarize_now() -> Dict[str, Any]:
        if memory_service is None:
            raise HTTPException(status_code=503, detail="长期记忆服务未挂载")
        from maibot_mcp.memory.prompts.summary_relations import SummaryBatchError

        try:
            committed = await memory_service.run_summary_pass_once()
        except SummaryBatchError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"ok": True, "committed_sessions": committed}

    @app.post("/api/models/test")
    async def test_model_task(req: ModelTestRequest) -> Dict[str, Any]:
        client = llm_client or OpenAICompatClient(config_manager)
        task_name = req.task_name.strip()
        try:
            if task_name == "embedding":
                vecs = await client.create_embeddings("embedding", ["测试向量连通性"])
                return {"ok": True, "task_name": task_name, "dimension": len(vecs[0]) if vecs else 0}
            if task_name == "image_embedding":
                from io import BytesIO
                from PIL import Image

                buf = BytesIO()
                Image.new("RGB", (32, 32), (40, 120, 220)).save(buf, format="JPEG")
                vec = await client.create_image_embedding("image_embedding", buf.getvalue(), mime_type="image/jpeg")
                return {"ok": True, "task_name": task_name, "dimension": len(vec)}
            if task_name == "voice":
                from io import BytesIO
                import wave

                buf = BytesIO()
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(b"\x00\x00" * 3200)
                transcript = await client.transcribe_audio(
                    buf.getvalue(),
                    filename="ping.wav",
                    mime_type="audio/wav",
                    task_name="voice",
                )
                return {"ok": True, "task_name": task_name, "reply": transcript[:120] or "(empty)"}
            reply = await client.chat_completion(
                task_name,
                [{"role": "user", "content": "请仅回复 OK"}],
                max_tokens=16,
                temperature=0.0,
            )
            return {"ok": True, "task_name": task_name, "reply": reply[:120]}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"模型测试失败 ({task_name}): {exc}") from exc

    @app.post("/api/models/fetch")
    async def fetch_provider_models_api(req: FetchModelsRequest) -> Dict[str, Any]:
        client = llm_client or OpenAICompatClient(config_manager)
        prov_name = req.provider_name.strip()
        raw_base_url = req.base_url.strip()
        raw_api_key = req.api_key.strip()

        if prov_name:
            if raw_base_url or raw_api_key:
                raise HTTPException(
                    status_code=400,
                    detail="安全限制：按已保存供应商名称拉取模型时，禁止同时传入自定义 base_url 或 api_key",
                )
            saved = client.get_provider(prov_name)
            if saved is None or not saved.base_url.strip():
                raise HTTPException(status_code=404, detail=f"未找到已配置的供应商: {prov_name}")
            base_url = saved.base_url.strip()
            api_key = saved.api_key
        else:
            if not raw_base_url:
                raise HTTPException(status_code=400, detail="请先填写供应商 Base URL")
            if "***" in raw_api_key:
                raise HTTPException(status_code=400, detail="请填写完整的临时 API Key（不能包含掩码占位符）")
            try:
                base_url = await asyncio.to_thread(
                    validate_public_url,
                    raw_base_url,
                    require_public_network=False,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            api_key = raw_api_key

        try:
            models = await client.fetch_provider_models(base_url=base_url, api_key=api_key)
            return {"ok": True, "models": models, "count": len(models)}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/models/test-provider")
    async def test_provider_connection_api(req: ProviderTestRequest) -> Dict[str, Any]:
        client = llm_client or OpenAICompatClient(config_manager)
        try:
            return await client.test_provider_connection(req.provider_name.strip())
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/models/test-direct")
    async def test_model_direct_api(req: DirectModelTestRequest) -> Dict[str, Any]:
        import time as _time

        client = llm_client or OpenAICompatClient(config_manager)
        t0 = _time.perf_counter()
        try:
            res = await client.test_model_direct(
                provider_name=req.provider.strip(),
                model_identifier=req.model_identifier.strip(),
                model_type=req.model_type.strip(),
                dimension=req.dimension,
            )
            res["latency_ms"] = round((_time.perf_counter() - t0) * 1000.0, 1)
            return res
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"模型测试失败: {exc}") from exc

    app.include_router(
        create_learning_router(
            db=db,
            learning_service=learning_service,
            emoji_manager=emoji_manager,
        )
    )
    app.include_router(
        create_monitor_router(
            config_manager=config_manager,
            db=db,
            focus_manager=focus_manager,
        )
    )
    app.include_router(
        create_memory_admin_router(
            memory_service=memory_service,
            db=db,
            learning_service=learning_service,
        )
    )
    app.include_router(
        create_modules_router(
            chat_files=chat_files,
            local_dirs=local_dirs,
            schedule_service=schedule_service,
            voice_tts=voice_tts,
            onebot=onebot,
            focus_manager=focus_manager,
            db=db,
        )
    )
    market_svc = plugin_market if plugin_market is not None else PluginMarketService(config_manager.data_dir)
    app.include_router(create_plugin_market_router(market_service=market_svc))
    extension_router = APIRouter(prefix="/api")
    if plugin_runtime is not None:
        app.include_router(create_plugin_runtime_router(plugin_runtime=plugin_runtime))
        plugin_runtime.mount_routes(extension_router)
    # Standalone hosts may pass a native service without a plugin manager.
    for name, service in extension_services.items():
        if service is not None and (plugin_runtime is None or plugin_runtime.get_native_plugin(f"builtin.{name}") is None):
            service.mount_routes(extension_router)
    app.include_router(extension_router)

    @app.post("/api/monitor/simulate")
    async def simulate(req: SimulationRequest) -> Dict[str, Any]:
        return await run_simulation(req, config_manager.config, mcp_server.protocol_service, llm_client)

    agent_console = AgentConsole(config_manager, bridge_manager, grants, focus_manager, mcp_server.protocol_service, onebot)

    @app.post("/api/monitor/agent")
    async def agent_message(req: AgentRequest, request: Request) -> Dict[str, Any]:
        return await agent_console.run(req, request)

    @app.post("/api/bridge/cancel")
    async def cancel_turn(req: CancelTurnRequest) -> Dict[str, Any]:
        if bridge_manager is None or not await bridge_manager.cancel_turn(req.session_id, req.batch_id, req.attempt):
            raise HTTPException(status_code=409, detail="该轮已结束、已取消或进入了新的尝试")
        return {"ok": True}

    @app.get("/api/bridge/status")
    async def get_bridge_status() -> Dict[str, Any]:
        bridge_st = (
            await asyncio.to_thread(bridge_manager.status_sync)
            if bridge_manager is not None
            else {"enabled": False, "running": False, "channels": [], "totals": {}}
        )
        fallback_st = learning_service.api_fallback_status() if learning_service is not None else {"enabled": False, "active": False}
        return {"ok": True, "bridge": bridge_st, "learning_fallback": fallback_st}

    @app.get("/api/bridge/models")
    async def get_bridge_models(force: bool = False) -> Dict[str, Any]:
        if bridge_manager is None:
            return {"ok": False, "models": [], "error": "内置桥接器管理器未挂载"}
        return await bridge_manager.list_agy_models(force_refresh=force)

    @app.get("/api/bridge/codex-pool")
    async def learning_codex_accounts() -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        return learning_service.codex_pool.snapshot()

    @app.post("/api/bridge/codex-pool")
    async def manage_learning_codex(req: PoolAction) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            return await learning_service.codex_pool.manage(**req.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail="后台账号配置无法保存") from exc

    @app.get("/api/bridge/codex/quota")
    async def get_codex_quota() -> Dict[str, Any]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        return await bridge_manager.codex_identity(quota=True)

    @app.get("/api/bridge/agy/quota")
    async def get_agy_quota() -> Dict[str, Any]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        return await bridge_manager.agy_account(quota=True)

    @app.get("/api/bridge/codex/account")
    async def get_codex_account() -> Dict[str, Any]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        return await bridge_manager.codex_identity()

    @app.post("/api/bridge/codex/login")
    async def login_codex_account() -> Dict[str, Any]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        return await bridge_manager.codex_identity(login=True)

    @app.get("/api/bridge/agy/account")
    async def get_agy_account() -> Dict[str, str]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        return await bridge_manager.agy_account()

    @app.post("/api/bridge/agy/login")
    async def login_agy_account() -> Dict[str, str]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        result = await bridge_manager.agy_account(login=True)
        if result["state"] == "disabled":
            raise HTTPException(status_code=409, detail="Bot 独立登录未启用或目录不可用，未操作桌面账号。")
        if result["state"] == "pending":
            raise HTTPException(status_code=409, detail="已有登录请求，请在浏览器中完成授权。")
        return result

    @app.post("/api/bridge/start")
    async def start_bridge() -> Dict[str, Any]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        res = await bridge_manager.start()
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "启动内置无头桥接器失败"))
        bridge_st = await asyncio.to_thread(bridge_manager.status_sync)
        return {"ok": True, "bridge": bridge_st}

    @app.post("/api/bridge/stop")
    async def stop_bridge() -> Dict[str, Any]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        await bridge_manager.stop()
        bridge_st = await asyncio.to_thread(bridge_manager.status_sync)
        return {"ok": True, "bridge": bridge_st}

    @app.post("/api/bridge/reload")
    async def reload_bridge() -> Dict[str, Any]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        res = await bridge_manager.reload()
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "重载内置无头桥接器失败"))
        bridge_st = await asyncio.to_thread(bridge_manager.status_sync)
        return {"ok": True, "bridge": bridge_st}

    @app.post("/api/bridge/channels/{session_id:path}/rotate")
    async def rotate_bridge_channel(session_id: str) -> Dict[str, Any]:
        if bridge_manager is None:
            raise HTTPException(status_code=503, detail="内置桥接器管理器未挂载")
        res = await bridge_manager.rotate_channel(session_id)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "换新频道上下文失败"))
        bridge_st = await asyncio.to_thread(bridge_manager.status_sync)
        return {"ok": True, "deferred": bool(res.get("deferred")), "bridge": bridge_st}

    @app.post("/api/learning/fallback/reset")
    def reset_learning_fallback() -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        return {"ok": True, "learning_fallback": learning_service.reset_api_quota_fallback()}

    mount_spa(app)
    return app
