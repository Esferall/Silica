"""FastAPI router for core chat files, schedules and voice services."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlmodel import select

import asyncio
import base64

from maibot_mcp.core.models import ChatSessionRecord
from maibot_mcp.media.tts import VoiceTtsError
from maibot_mcp.media.tts_router import HEAT_TO_INT, TtsRoutingError
from maibot_mcp.onebot.client import OneBotError
from maibot_mcp.onebot.models import parse_session_id

if TYPE_CHECKING:
    from maibot_mcp.core.database import DatabaseManager
    from maibot_mcp.core.schedule import ScheduleService
    from maibot_mcp.focus.group_manager import FocusManager
    from maibot_mcp.media.files import ChatFileManager
    from maibot_mcp.media.local_dirs import LocalDirectoryService
    from maibot_mcp.media.tts import VoiceTtsService
    from maibot_mcp.onebot.client import OneBotClient


class SendChatFileRequest(BaseModel):
    session_id: str
    file_name: str
    data_base64: str = ""
    text_content: str = ""


class TtsPreviewRequest(BaseModel):
    text: str
    style: str = ""
    voice: str = ""
    model: str = ""
    ref_id: str = ""
    bucket: str = ""
    allow_intimate_preview: bool = False


class TtsTestSendRequest(BaseModel):
    session_id: str
    text: str
    style: str = ""
    voice: str = ""
    model: str = ""
    ref_id: str = ""
    bucket: str = ""
    preview_id: str = ""


class TtsSessionRoutingUpdateRequest(BaseModel):
    mode: str = "auto"
    locked_scene: str = ""
    locked_bucket: str = ""
    locked_ref_id: str = ""
    expire_preset: str = "none"
    max_heat: str = "L1"
    allow_L4: bool = False


class ValidateLocalDirRequest(BaseModel):
    path: str = ""


def create_modules_router(
    *,
    chat_files: Optional["ChatFileManager"] = None,
    local_dirs: Optional["LocalDirectoryService"] = None,
    schedule_service: Optional["ScheduleService"] = None,
    voice_tts: Optional["VoiceTtsService"] = None,
    onebot: Optional["OneBotClient"] = None,
    focus_manager: Optional["FocusManager"] = None,
    db: Optional["DatabaseManager"] = None,
) -> APIRouter:
    router = APIRouter(prefix="/api", tags=["capabilities-modules"])

    # ------------------------------------------------------------------
    # 1. Chat File Attachments
    # ------------------------------------------------------------------

    @router.get("/files")
    def list_chat_files(session_id: str = "", limit: int = 50) -> Dict[str, Any]:
        if chat_files is None:
            return {"ok": True, "enabled": False, "files": []}
        return {
            "ok": True,
            "enabled": chat_files.cfg.enabled,
            "files": chat_files.list_files_sync(session_id=session_id, limit=limit),
        }

    @router.get("/files/{file_id}/read")
    def read_chat_file(file_id: str, offset: int = 0, max_chars: int = 12000) -> Dict[str, Any]:
        if chat_files is None:
            raise HTTPException(status_code=503, detail="聊天文件服务未挂载")
        try:
            return chat_files.read_file_text_sync(
                file_id,
                offset=max(0, offset),
                max_chars=max_chars,
                max_json_bytes=None,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/files/{file_id}/download")
    def download_chat_file(file_id: str) -> FileResponse:
        if chat_files is None:
            raise HTTPException(status_code=503, detail="聊天文件服务未挂载")
        try:
            path, file_name, mime_type = chat_files.resolve_download_sync(file_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(path, filename=file_name, media_type=mime_type)

    @router.post("/files/send")
    async def send_chat_file(req: SendChatFileRequest) -> Dict[str, Any]:
        if chat_files is None:
            raise HTTPException(status_code=503, detail="聊天文件服务未挂载")
        if req.data_base64.strip():
            raw_b64 = req.data_base64.strip()
            if "," in raw_b64 and raw_b64.startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(raw_b64, validate=True)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Base64 解码失败: {exc}") from exc
        else:
            raw_bytes = req.text_content.encode("utf-8")
        try:
            item = await chat_files.send_file(
                session_id=req.session_id,
                file_name=req.file_name,
                raw_bytes=raw_bytes,
            )
            return {"ok": True, "file": item}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"发送文件失败: {exc}") from exc

    @router.delete("/files/{file_id}")
    async def delete_chat_file(file_id: str) -> Dict[str, Any]:
        if chat_files is None:
            raise HTTPException(status_code=503, detail="聊天文件服务未挂载")
        deleted = await asyncio.to_thread(chat_files.delete_file_sync, file_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="文件记录不存在")
        return {"ok": True}

    # ------------------------------------------------------------------
    # 5. Persistent Schedules
    # ------------------------------------------------------------------

    @router.get("/modules/schedules")
    def list_schedules(session_id: str = "", status: str = "") -> Dict[str, Any]:
        if schedule_service is None:
            return {"ok": True, "enabled": False, "schedules": []}
        return {
            "ok": True,
            "enabled": schedule_service.enabled,
            "schedules": schedule_service.list_schedules_sync(session_id=session_id, status=status),
        }

    @router.delete("/modules/schedules/{todo_id}")
    def cancel_schedule(todo_id: str) -> Dict[str, Any]:
        if schedule_service is None:
            raise HTTPException(status_code=503, detail="定时提醒服务未挂载")
        res = schedule_service.cancel_schedule_sync(todo_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "定时任务不存在"))
        return res

    # ------------------------------------------------------------------
    # 6. Outbound Local GPT-SoVITS TTS
    # ------------------------------------------------------------------

    def _resolve_chat_name_sync(session_id: str) -> str:
        if db is None:
            return session_id
        with db.session(auto_commit=False) as session:
            rec = session.get(ChatSessionRecord, session_id)
            if rec is not None and rec.display_name.strip():
                return rec.display_name.strip()
        return session_id

    def _resolve_chat_names_batch_sync(session_ids: List[str]) -> Dict[str, str]:
        if db is None or not session_ids:
            return {}
        with db.session(auto_commit=False) as session:
            stmt = select(ChatSessionRecord).where(ChatSessionRecord.session_id.in_(session_ids))  # type: ignore[union-attr]
            return {
                r.session_id: r.display_name.strip()
                for r in session.exec(stmt).all()
                if r.display_name and r.display_name.strip()
            }

    @router.get("/modules/tts/status")
    async def get_tts_status() -> Dict[str, Any]:
        if voice_tts is None:
            return {
                "ok": True,
                "enabled": False,
                "recent_events": [],
                "model_modes": [],
                "server": {"online": False, "voices": []},
                "process": {"managed": False, "pid": None, "state": "stopped", "last_error": "", "recent_logs": []},
            }
        base_status = await asyncio.to_thread(voice_tts.status_sync)
        server_health = await voice_tts.fetch_server_health()
        proc_status = voice_tts.server_process_status_sync(online=bool(server_health.get("online")))
        return {"ok": True, **base_status, "server": server_health, "process": proc_status}

    @router.post("/modules/tts/preview")
    async def preview_tts(req: TtsPreviewRequest) -> Dict[str, Any]:
        if voice_tts is None:
            raise HTTPException(status_code=503, detail="语音合成服务未挂载")
        eff_voice = req.voice.strip() or voice_tts.cfg.voice
        eff_model = req.model.strip() or voice_tts.cfg.model
        target_ref_id = req.ref_id.strip()
        target_overrides: Optional[Dict[str, Any]] = None
        expected_breath = 0
        max_breath = 4 if req.allow_intimate_preview else 0
        if not target_ref_id and req.bucket.strip():
            cat = voice_tts.router.get_catalog(eff_voice)
            b_refs = cat.buckets.get(req.bucket.strip()) if cat is not None else None
            if not b_refs:
                raise HTTPException(status_code=400, detail=f"未找到情绪桶 {req.bucket.strip()!r}")
            target_ref_id = b_refs[0].id
            target_overrides = dict(b_refs[0].infer_overrides)
            expected_breath = int(b_refs[0].breath_level)
            max_breath = max(max_breath, expected_breath if req.allow_intimate_preview else 0)
        elif target_ref_id:
            cat = voice_tts.router.get_catalog(eff_voice)
            r_meta = cat.refs.get(target_ref_id) if cat is not None else None
            if r_meta is not None:
                target_overrides = dict(r_meta.infer_overrides)
                expected_breath = int(r_meta.breath_level)
        try:
            synth_kwargs: Dict[str, Any] = {
                "style": req.style,
                "voice": req.voice,
                "model": req.model,
                "enforce_length": False,
            }
            if target_ref_id:
                synth_kwargs["ref_id"] = target_ref_id
                synth_kwargs["max_breath_level"] = max_breath
                synth_kwargs["allow_same_bucket_fallback"] = not bool(req.ref_id.strip())
            if target_overrides:
                synth_kwargs["infer_overrides"] = target_overrides
            res = await voice_tts.synthesize(req.text, **synth_kwargs)
        except VoiceTtsError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if expected_breath > res.breath_level:
            res.breath_level = expected_breath
        preview_id = voice_tts.store_preview_sync(
            res,
            text=req.text.strip(),
            voice=eff_voice,
            model=eff_model,
            style=req.style.strip(),
            bucket=req.bucket.strip(),
            ref_id=req.ref_id.strip(),
        )
        return {
            "ok": True,
            "preview_id": preview_id,
            "audio_base64": base64.b64encode(res.audio_bytes).decode("ascii"),
            "mime_type": res.mime_type,
            "model": res.model,
            "voice": res.voice,
            "ref_id": res.ref_id,
            "bucket": res.bucket,
            "breath_level": res.breath_level,
            "style": res.style,
            "duration_seconds": res.duration_seconds,
            "sample_rate": res.sample_rate,
            "latency_ms": res.latency_ms,
            "requested_ref_id": res.requested_ref_id or res.ref_id,
            "actual_refs": res.actual_refs or res.ref_id,
            "chunks": res.chunks,
            "split_reason": res.split_reason,
            "retried": res.retried,
        }

    @router.post("/modules/tts/test-send")
    async def test_send_tts(req: TtsTestSendRequest) -> Dict[str, Any]:
        if voice_tts is None or onebot is None:
            raise HTTPException(status_code=503, detail="语音合成或 OneBot 服务未挂载")
        sid = req.session_id.strip()
        if not sid:
            raise HTTPException(status_code=400, detail="请选择目标聊天会话")
        try:
            platform, chat_type, target_id = parse_session_id(sid)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        eff_voice = req.voice.strip() or voice_tts.cfg.voice
        eff_model = req.model.strip() or voice_tts.cfg.model
        target_ref_id = req.ref_id.strip()
        target_overrides: Optional[Dict[str, Any]] = None
        snap = voice_tts.router.session_snapshot_sync(sid)
        pol = snap["policy"]
        allowed_breath = 0 if chat_type == "group" else HEAT_TO_INT.get(str(pol.get("max_heat") or "L1"), 1)
        if allowed_breath >= 4 and not bool(pol.get("allow_L4")):
            allowed_breath = 3

        reused_preview = False
        req_preview_id = req.preview_id.strip()
        if req_preview_id:
            cached = voice_tts.get_preview_sync(req_preview_id)
            if cached is None:
                raise HTTPException(status_code=410, detail="试听预览缓存已过期，请重新点击「浏览器试听」后再发送。")
            if (
                cached.text != req.text.strip()
                or cached.voice != eff_voice
                or cached.model != eff_model
                or cached.style != req.style.strip()
                or cached.bucket != req.bucket.strip()
                or cached.ref_id != req.ref_id.strip()
            ):
                raise HTTPException(status_code=409, detail="测试台词或音色/情绪参数已变更，请重新试听后再发送预览。")
            max_chars = int(voice_tts.cfg.max_text_chars)
            if len(cached.result.text) > max_chars:
                raise HTTPException(
                    status_code=400,
                    detail=f"语音文本长度（{len(cached.result.text)} 字）超出上限 {max_chars} 字，请精简台词。",
                )
            if int(cached.result.breath_level) > allowed_breath:
                scope_label = "群聊" if chat_type == "group" else "当前私聊"
                raise HTTPException(
                    status_code=403,
                    detail=f"该试听音频呼吸等级 L{cached.result.breath_level} 超出{scope_label}上限 L{allowed_breath}，禁止直接发送。",
                )
            res = cached.result
            reused_preview = True
        else:
            if not target_ref_id and req.bucket.strip():
                cat = voice_tts.router.get_catalog(eff_voice)
                b_refs = cat.buckets.get(req.bucket.strip()) if cat is not None else None
                if not b_refs:
                    raise HTTPException(status_code=400, detail=f"未找到情绪桶 {req.bucket.strip()!r}")
                target_ref_id = b_refs[0].id
                target_overrides = dict(b_refs[0].infer_overrides)
            elif target_ref_id:
                cat = voice_tts.router.get_catalog(eff_voice)
                r_meta = cat.refs.get(target_ref_id) if cat is not None else None
                if r_meta is not None:
                    target_overrides = dict(r_meta.infer_overrides)

            try:
                synth_kwargs: Dict[str, Any] = {
                    "style": req.style,
                    "voice": req.voice,
                    "model": req.model,
                    "enforce_length": True,
                }
                if target_ref_id:
                    synth_kwargs["ref_id"] = target_ref_id
                    synth_kwargs["max_breath_level"] = allowed_breath
                    synth_kwargs["allow_same_bucket_fallback"] = not bool(req.ref_id.strip())
                if target_overrides:
                    synth_kwargs["infer_overrides"] = target_overrides
                res = await voice_tts.synthesize(req.text, **synth_kwargs)
            except VoiceTtsError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        try:
            send_res = await onebot.send_voice(
                chat_type=chat_type,
                target_id=target_id,
                audio_bytes=res.audio_bytes,
                transcript=res.text,
            )
        except OneBotError as exc:
            raise HTTPException(status_code=502, detail=f"QQ 语音发送失败: {exc}") from exc

        display_name = await asyncio.to_thread(_resolve_chat_name_sync, sid)
        msg_id = str(send_res.get("message_id") or "")
        if focus_manager is not None:
            await focus_manager.record_self_message(
                session_id=sid,
                platform=platform,
                chat_type=chat_type,
                target_id=target_id,
                display_name=display_name,
                account_id=onebot.bot_qq,
                platform_msg_id=msg_id,
                text=str(send_res.get("display_text") or f"[语音消息: {res.text}]"),
                segments=send_res.get("segments", []),
                is_command=True,
            )
        await voice_tts.record_sent(
            session_id=sid,
            display_name=display_name,
            result=res,
            source="webui_test",
            message_id=msg_id,
        )
        return {
            "ok": True,
            "reused_preview": reused_preview,
            "session_id": sid,
            "display_name": display_name,
            "message_id": msg_id,
            "voice": res.voice,
            "ref_id": res.ref_id,
            "requested_ref_id": res.requested_ref_id or res.ref_id,
            "actual_refs": res.actual_refs or res.ref_id,
            "bucket": res.bucket,
            "duration_seconds": res.duration_seconds,
            "sample_rate": res.sample_rate,
            "latency_ms": 0 if reused_preview else res.latency_ms,
            "chunks": res.chunks,
            "split_reason": res.split_reason,
            "retried": res.retried,
        }

    @router.get("/modules/tts/routing")
    def get_tts_routing(voice: str = "") -> Dict[str, Any]:
        if voice_tts is None:
            return {"ok": True, "sessions": {}, "global_tone_counts": {}, "recent_traces": [], "grouped_buckets": []}
        eff_voice = voice.strip() or voice_tts.cfg.voice
        snap = voice_tts.router.snapshot_sync(active_voice_id=eff_voice)
        name_map = _resolve_chat_names_batch_sync(list(snap["sessions"].keys()))
        for sid, sdata in snap["sessions"].items():
            sdata["display_name"] = name_map.get(sid, sid)
        return {"ok": True, "voice": eff_voice, **snap}

    @router.put("/modules/tts/routing/sessions/{session_id}")
    def update_tts_session_routing(session_id: str, req: TtsSessionRoutingUpdateRequest) -> Dict[str, Any]:
        if voice_tts is None:
            raise HTTPException(status_code=503, detail="语音合成服务未挂载")
        try:
            updated = voice_tts.router.update_session_policy(
                session_id.strip(),
                mode=req.mode,
                locked_scene=req.locked_scene,
                locked_bucket=req.locked_bucket,
                locked_ref_id=req.locked_ref_id,
                expire_preset=req.expire_preset,
                max_heat=req.max_heat,
                allow_L4=req.allow_L4,
            )
        except (TtsRoutingError, ValueError) as exc:
            status = exc.status_code if isinstance(exc, TtsRoutingError) else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        updated["display_name"] = _resolve_chat_name_sync(session_id.strip())
        return {"ok": True, "session": updated}

    @router.delete("/modules/tts/routing/sessions/{session_id}")
    def reset_tts_session_routing(session_id: str) -> Dict[str, Any]:
        if voice_tts is None:
            raise HTTPException(status_code=503, detail="语音合成服务未挂载")
        try:
            updated = voice_tts.router.reset_session(session_id.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updated["display_name"] = _resolve_chat_name_sync(session_id.strip())
        return {"ok": True, "session": updated}

    @router.get("/modules/tts/ref-audio/{voice_id}/{ref_id}")
    async def get_tts_ref_audio(voice_id: str, ref_id: str) -> Response:
        if voice_tts is None:
            raise HTTPException(status_code=503, detail="语音合成服务未挂载")
        try:
            audio_bytes, mime = await voice_tts.fetch_ref_audio(voice_id, ref_id)
        except VoiceTtsError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return Response(content=audio_bytes, media_type=mime)

    @router.post("/modules/tts/unload")
    async def unload_tts_vram() -> Dict[str, Any]:
        if voice_tts is None:
            raise HTTPException(status_code=503, detail="语音合成服务未挂载")
        try:
            await voice_tts.unload_vram()
        except VoiceTtsError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        server_health = await voice_tts.fetch_server_health()
        proc_status = voice_tts.server_process_status_sync(online=bool(server_health.get("online")))
        return {"ok": True, "server": server_health, "process": proc_status}

    @router.post("/modules/tts/server/start")
    async def start_tts_server() -> Dict[str, Any]:
        if voice_tts is None:
            raise HTTPException(status_code=503, detail="语音合成服务未挂载")
        try:
            return await asyncio.shield(voice_tts.start_local_server())
        except VoiceTtsError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @router.post("/modules/tts/server/stop")
    async def stop_tts_server() -> Dict[str, Any]:
        if voice_tts is None:
            raise HTTPException(status_code=503, detail="语音合成服务未挂载")
        try:
            return await voice_tts.stop_local_server()
        except VoiceTtsError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # 7. Host Local Directory Whitelist (sync endpoints -> FastAPI threadpool)
    # ------------------------------------------------------------------

    @router.get("/modules/local-dirs/status")
    def get_local_dirs_status() -> Dict[str, Any]:
        if local_dirs is None:
            return {
                "ok": True,
                "enabled": False,
                "active": False,
                "allow_sessions": [],
                "enabled_dir_count": 0,
                "writable_dir_count": 0,
                "total_dir_count": 0,
                "directories": [],
            }
        return {"ok": True, **local_dirs.get_status_sync()}

    @router.post("/modules/local-dirs/validate")
    def validate_local_dir(req: ValidateLocalDirRequest) -> Dict[str, Any]:
        if local_dirs is None:
            raise HTTPException(status_code=503, detail="本机目录白名单服务未挂载")
        return local_dirs.validate_directory_sync(req.path)

    @router.get("/modules/local-dirs/browse")
    def browse_local_dirs(path: str = "") -> Dict[str, Any]:
        if local_dirs is None:
            raise HTTPException(status_code=503, detail="本机目录白名单服务未挂载")
        try:
            return {"ok": True, **local_dirs.browse_host_dirs_sync(path)}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
