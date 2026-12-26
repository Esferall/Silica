"""FastAPI router for WebUI learning queue, expression/jargon review, text learning, and emoji admin."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlmodel import select

import asyncio
import base64

from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import BackgroundTaskRecord, ChatSessionRecord

if TYPE_CHECKING:
    from maibot_mcp.emoji.manager import EmojiManager
    from maibot_mcp.learning.service import LearningService


class EmojiSearchRequest(BaseModel):
    query: str = ""
    emotion: str = ""
    content: str = ""
    limit: int = 8


class EmojiUploadRequest(BaseModel):
    data_base64: str
    description: str = ""
    emotion_tags: List[str] = Field(default_factory=list)
    content_tags: List[str] = Field(default_factory=list)
    is_locked: bool = False


class EmojiUpdateRequest(BaseModel):
    description: Optional[str] = None
    emotion_tags: Optional[List[str]] = None
    content_tags: Optional[List[str]] = None
    status: Optional[str] = None
    is_locked: Optional[bool] = None


class EmojiLockRequest(BaseModel):
    is_locked: bool = True


class EmojiBatchLockRequest(BaseModel):
    emoji_hashes: List[str] = Field(default_factory=list)
    is_locked: bool = True


class EmojiBatchDeleteRequest(BaseModel):
    emoji_hashes: List[str] = Field(default_factory=list)


class ExpressionCreateRequest(BaseModel):
    situation: str
    style: str
    session_id: str = ""
    is_global: bool = False


class ExpressionUpdateRequest(BaseModel):
    situation: Optional[str] = None
    style: Optional[str] = None
    session_id: Optional[str] = None
    is_global: Optional[bool] = None


class ReviewStatusRequest(BaseModel):
    approved: bool


class ReviewBatchRequest(BaseModel):
    items: List[Dict[str, Any]] = Field(default_factory=list)


class IdBatchRequest(BaseModel):
    ids: List[int] = Field(default_factory=list)


class ClearSessionRequest(BaseModel):
    session_id: str


class ExportScopeRequest(BaseModel):
    ids: Optional[List[int]] = None
    session_id: str = ""
    sharing_group_id: str = ""


class ExpressionImportRequest(BaseModel):
    expressions: List[Dict[str, Any]] = Field(default_factory=list)
    session_ids: List[str] = Field(default_factory=list)
    is_global: bool = False


class JargonCreateRequest(BaseModel):
    content: str
    meaning: str = ""
    session_id: str = ""
    is_global: bool = False
    auto_update_paused: bool = False


class JargonUpdateRequest(BaseModel):
    content: Optional[str] = None
    meaning: Optional[str] = None
    session_id: Optional[str] = None
    is_jargon: Optional[bool] = None
    is_global: Optional[bool] = None
    auto_update_paused: Optional[bool] = None
    created_by: Optional[str] = None


class JargonForkRequest(BaseModel):
    session_id: str = ""
    is_global: bool = False
    meaning: Optional[str] = None
    auto_update_paused: bool = False


class JargonBatchSetRequest(BaseModel):
    ids: List[int] = Field(default_factory=list)
    is_jargon: bool = True


class JargonBatchPauseRequest(BaseModel):
    ids: List[int] = Field(default_factory=list)
    auto_update_paused: bool = True


class JargonImportRequest(BaseModel):
    jargons: List[Dict[str, Any]] = Field(default_factory=list)
    session_ids: List[str] = Field(default_factory=list)
    is_global: bool = False
    conflict_strategy: str = "skip"


class TextLearningSubmitRequest(BaseModel):
    kind: str = "expression"
    text: str
    mode: str = "queue"


class TextLearningImportRequest(BaseModel):
    candidates: List[Dict[str, Any]] = Field(default_factory=list)
    session_ids: List[str] = Field(default_factory=list)
    is_global: bool = False


def create_learning_router(
    *,
    db: DatabaseManager,
    learning_service: Optional["LearningService"] = None,
    emoji_manager: Optional["EmojiManager"] = None,
) -> APIRouter:
    """Create FastAPI router serving /api/learning/* and /api/emojis/* endpoints."""
    router = APIRouter()

    @router.get("/api/learning/status")
    def learning_status() -> Dict[str, Any]:
        if learning_service is None:
            return {"enabled": False}
        return learning_service.status_sync()

    @router.get("/api/learning/tasks")
    def list_learning_tasks(limit: int = 50, status: str = "all") -> Dict[str, Any]:
        bounded = max(1, min(limit, 200))
        with db.session(auto_commit=False) as session:
            stmt = select(BackgroundTaskRecord).order_by(BackgroundTaskRecord.updated_at.desc())  # type: ignore[union-attr]
            if status and status != "all":
                stmt = stmt.where(BackgroundTaskRecord.status == status)
            rows = list(session.exec(stmt.limit(bounded)).all())
            sids = {r.session_id for r in rows if r.session_id}
            name_map: Dict[str, str] = {}
            if sids:
                for chat in session.exec(
                    select(ChatSessionRecord).where(ChatSessionRecord.session_id.in_(sids))  # type: ignore[union-attr]
                ).all():
                    name_map[chat.session_id] = chat.display_name or chat.session_id
        return {
            "tasks": [
                {
                    "task_id": r.task_id,
                    "task_type": r.task_type,
                    "session_id": r.session_id,
                    "display_name": name_map.get(r.session_id, r.session_id or "全局"),
                    "status": r.status,
                    "claimed_by": r.claimed_by,
                    "error_message": r.error_message,
                    "created_at": r.created_at,
                    "updated_at": r.updated_at,
                }
                for r in rows
            ]
        }

    @router.post("/api/learning/scan-now")
    async def learning_scan_now() -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        enqueued = await learning_service.scan_and_enqueue_chat_windows()
        return {"ok": True, "enqueued_tasks": enqueued}

    @router.get("/api/learning/expressions")
    def list_expressions(
        session_id: str = "",
        sharing_group_id: str = "",
        only_global: bool = False,
        review_filter: str = "all",
        search: str = "",
        sort_by: str = "time",
        page: int = 1,
        page_size: int = 30,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        if learning_service is None:
            return {"expressions": [], "items": [], "total": 0, "summary": {}, "chat_counts": []}
        res = learning_service.query_expressions_sync(
            session_id=session_id,
            sharing_group_id=sharing_group_id,
            only_global=only_global,
            review_filter=review_filter,
            search=search,
            sort_by=sort_by,
            page=page,
            page_size=limit if limit is not None else page_size,
        )
        return {"expressions": res["items"], **res}

    @router.post("/api/learning/expressions")
    async def create_expression(req: ExpressionCreateRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            item = await asyncio.to_thread(
                learning_service.create_expression_sync,
                situation=req.situation,
                style=req.style,
                session_id=req.session_id,
                is_global=req.is_global,
            )
            return {"ok": True, "item": item}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.patch("/api/learning/expressions/{expr_id}")
    async def update_expression(expr_id: int, req: ExpressionUpdateRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        item = await asyncio.to_thread(
            learning_service.update_expression_sync,
            expr_id,
            situation=req.situation,
            style=req.style,
            session_id=req.session_id,
            is_global=req.is_global,
        )
        if item is None:
            raise HTTPException(status_code=404, detail="表达记录不存在")
        return {"ok": True, "item": item}

    @router.patch("/api/learning/expressions/{expr_id}/review-status")
    async def set_expression_review_status(expr_id: int, req: ReviewStatusRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        item = await asyncio.to_thread(
            learning_service.set_expression_review_status_sync, expr_id, approved=req.approved
        )
        if item is None:
            raise HTTPException(status_code=404, detail="表达记录不存在")
        return {"ok": True, "item": item}

    @router.post("/api/learning/expressions/review/batch")
    async def review_expressions_batch(req: ReviewBatchRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        res = await asyncio.to_thread(learning_service.review_expressions_batch_sync, req.items)
        return {"ok": True, **res}

    @router.post("/api/learning/expressions/batch/delete")
    async def batch_delete_expressions(req: IdBatchRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        deleted = await asyncio.to_thread(learning_service.batch_delete_expressions_sync, req.ids)
        return {"ok": True, "deleted": deleted}

    @router.post("/api/learning/expressions/clear")
    async def clear_session_expressions(req: ClearSessionRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        deleted = await asyncio.to_thread(learning_service.clear_session_expressions_sync, req.session_id)
        return {"ok": True, "deleted": deleted}

    @router.post("/api/learning/expressions/export")
    def export_expressions(req: ExportScopeRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        return learning_service.export_expressions_sync(
            ids=req.ids, session_id=req.session_id, sharing_group_id=req.sharing_group_id
        )

    @router.post("/api/learning/expressions/import")
    async def import_expressions(req: ExpressionImportRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            res = await asyncio.to_thread(
                learning_service.import_expressions_sync,
                expressions=req.expressions,
                session_ids=req.session_ids,
                is_global=req.is_global,
            )
            return {"ok": True, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/learning/expressions/{expr_id}")
    async def delete_expression(expr_id: int) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        ok = await asyncio.to_thread(learning_service.delete_expression_sync, expr_id)
        if not ok:
            raise HTTPException(status_code=404, detail="表达记录不存在")
        return {"ok": True}

    @router.get("/api/learning/jargons")
    def list_jargons(
        session_id: str = "",
        sharing_group_id: str = "",
        classification: str = "total",
        search: str = "",
        sort_by: str = "time",
        page: int = 1,
        page_size: int = 30,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        if learning_service is None:
            return {"jargons": [], "items": [], "total": 0, "summary": {}, "chat_counts": []}
        res = learning_service.query_jargons_sync(
            session_id=session_id,
            sharing_group_id=sharing_group_id,
            classification=classification,
            search=search,
            sort_by=sort_by,
            page=page,
            page_size=limit if limit is not None else page_size,
        )
        return {"jargons": res["items"], **res}

    @router.post("/api/learning/jargons")
    def create_jargon(req: JargonCreateRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            item = learning_service.create_jargon_sync(
                content=req.content,
                meaning=req.meaning,
                session_id=req.session_id,
                is_global=req.is_global,
                auto_update_paused=req.auto_update_paused,
            )
            return {"ok": True, "item": item}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.patch("/api/learning/jargons/{jargon_id}")
    def update_jargon(jargon_id: int, req: JargonUpdateRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            item = learning_service.update_jargon_sync(
                jargon_id,
                content=req.content,
                meaning=req.meaning,
                session_id=req.session_id,
                is_jargon=req.is_jargon,
                is_global=req.is_global,
                auto_update_paused=req.auto_update_paused,
                created_by=req.created_by,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="黑话记录不存在")
        return {"ok": True, "item": item}

    @router.post("/api/learning/jargons/{jargon_id}/fork")
    def fork_jargon(jargon_id: int, req: JargonForkRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            item = learning_service.fork_jargon_sync(
                jargon_id,
                target_session_id=req.session_id,
                is_global=req.is_global,
                meaning=req.meaning,
                auto_update_paused=req.auto_update_paused,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="黑话记录不存在")
        return {"ok": True, "item": item}

    @router.post("/api/learning/jargons/batch/set-jargon")
    def batch_set_jargon(req: JargonBatchSetRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        updated = learning_service.batch_set_jargon_sync(req.ids, is_jargon=req.is_jargon)
        return {"ok": True, "updated": updated}

    @router.post("/api/learning/jargons/batch/set-paused")
    def batch_set_jargon_paused(req: JargonBatchPauseRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        updated = learning_service.batch_set_jargon_paused_sync(
            req.ids,
            auto_update_paused=req.auto_update_paused,
        )
        return {"ok": True, "updated": updated}

    @router.post("/api/learning/jargons/batch/delete")
    async def batch_delete_jargons(req: IdBatchRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        deleted = await asyncio.to_thread(learning_service.batch_delete_jargons_sync, req.ids)
        return {"ok": True, "deleted": deleted}

    @router.post("/api/learning/jargons/export")
    def export_jargons(req: ExportScopeRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        return learning_service.export_jargons_sync(
            ids=req.ids, session_id=req.session_id, sharing_group_id=req.sharing_group_id
        )

    @router.post("/api/learning/jargons/import")
    async def import_jargons(req: JargonImportRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            res = await asyncio.to_thread(
                learning_service.import_jargons_sync,
                jargons=req.jargons,
                session_ids=req.session_ids,
                is_global=req.is_global,
                conflict_strategy=req.conflict_strategy,
            )
            return {"ok": True, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/learning/jargons/{jargon_id}")
    async def delete_jargon(jargon_id: int) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        ok = await asyncio.to_thread(learning_service.delete_jargon_sync, jargon_id)
        if not ok:
            raise HTTPException(status_code=404, detail="黑话记录不存在")
        return {"ok": True}

    @router.post("/api/learning/text/submit")
    async def submit_text_learning(req: TextLearningSubmitRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            job = await learning_service.submit_text_learning_job(
                kind=req.kind, text=req.text, mode=req.mode
            )
            return {"ok": True, "job": job}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/learning/text/jobs")
    def list_text_learning_jobs(limit: int = 20) -> Dict[str, Any]:
        if learning_service is None:
            return {"jobs": []}
        return {"jobs": learning_service.list_text_learning_jobs_sync(limit=limit)}

    @router.get("/api/learning/text/jobs/{job_id}")
    def get_text_learning_job(job_id: str) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        job = learning_service.get_text_learning_job_sync(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="文本学习任务不存在")
        return {"job": job}

    @router.post("/api/learning/text/jobs/{job_id}/import")
    async def import_text_learning_candidates(job_id: str, req: TextLearningImportRequest) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        try:
            return await asyncio.to_thread(
                learning_service.import_text_learning_candidates_sync,
                job_id=job_id,
                candidates=req.candidates,
                session_ids=req.session_ids,
                is_global=req.is_global,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/learning/text/jobs/{job_id}")
    async def delete_text_learning_job(job_id: str) -> Dict[str, Any]:
        if learning_service is None:
            raise HTTPException(status_code=503, detail="后台学习服务未挂载")
        ok = await asyncio.to_thread(learning_service.delete_text_learning_job_sync, job_id)
        if not ok:
            raise HTTPException(status_code=404, detail="文本学习任务不存在")
        return {"ok": True}

    @router.get("/api/emojis")
    def list_emojis(
        status: str = "all",
        fmt: str = "all",
        locked: str = "all",
        search: str = "",
        sort_by: str = "created",
        sort_order: str = "desc",
        page: int = 1,
        page_size: int = 48,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        if emoji_manager is None:
            return {"emojis": [], "items": [], "total": 0, "stats": {}}
        res = emoji_manager.query_emojis_sync(
            status=status,
            fmt=fmt,
            locked=locked,
            search=search,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=limit if limit is not None else page_size,
        )
        return {
            "emojis": res["items"],
            **res,
            "stats": emoji_manager.stats_sync(),
        }

    @router.post("/api/emojis/upload")
    async def upload_emoji_api(req: EmojiUploadRequest) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        raw_b64 = req.data_base64.strip()
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Base64 图片解码失败: {exc}") from exc
        res = await emoji_manager.upload_emoji(
            raw_bytes=raw_bytes,
            description=req.description,
            emotion_tags=req.emotion_tags,
            content_tags=req.content_tags,
            is_locked=req.is_locked,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "上传失败"))
        return res

    @router.post("/api/emojis/{emoji_hash}/register")
    async def register_emoji_api(emoji_hash: str) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        res = await emoji_manager.approve_register_emoji(emoji_hash)
        if not res.get("ok"):
            err_msg = str(res.get("error") or "表情包不存在")
            code = 400 if ("上限" in err_msg or "锁定" in err_msg) else 404
            raise HTTPException(status_code=code, detail=err_msg)
        return res

    @router.post("/api/emojis/{emoji_hash}/ban")
    async def ban_emoji_api(emoji_hash: str) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        res = await emoji_manager.ban_emoji(emoji_hash)
        if not res.get("ok"):
            err_msg = str(res.get("error") or "表情包不存在")
            code = 400 if ("上限" in err_msg or "锁定" in err_msg) else 404
            raise HTTPException(status_code=code, detail=err_msg)
        return res

    @router.post("/api/emojis/{emoji_hash}/lock")
    def lock_emoji_api(emoji_hash: str, req: EmojiLockRequest) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        res = emoji_manager.set_emoji_locked_sync(emoji_hash, req.is_locked)
        if not res.get("ok"):
            code = 404 if res.get("not_found") else 400
            raise HTTPException(status_code=code, detail=str(res.get("error") or "操作失败"))
        return res

    @router.post("/api/emojis/batch/lock")
    def batch_lock_emojis_api(req: EmojiBatchLockRequest) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        return emoji_manager.batch_set_locked_sync(req.emoji_hashes, req.is_locked)

    @router.patch("/api/emojis/{emoji_hash}")
    async def update_emoji_api(emoji_hash: str, req: EmojiUpdateRequest) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        res = await emoji_manager.update_emoji(
            emoji_hash,
            description=req.description,
            emotion_tags=req.emotion_tags,
            content_tags=req.content_tags,
            status=req.status,
            is_locked=req.is_locked,
        )
        if not res.get("ok"):
            err_msg = str(res.get("error") or "表情包不存在")
            code = 400 if ("上限" in err_msg or "锁定" in err_msg or "禁用" in err_msg) else 404
            raise HTTPException(status_code=code, detail=err_msg)
        return res

    @router.post("/api/emojis/batch/delete")
    def batch_delete_emojis_api(req: EmojiBatchDeleteRequest) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        summary = emoji_manager.batch_delete_emojis_detailed_sync(req.emoji_hashes)
        return {"ok": True, **summary}

    @router.get("/api/emojis/{emoji_hash}/file")
    def get_emoji_file(emoji_hash: str) -> FileResponse:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        path = emoji_manager.get_emoji_file_path_sync(emoji_hash)
        if path is None:
            raise HTTPException(status_code=404, detail="表情包文件不存在")
        return FileResponse(path)

    @router.post("/api/emojis/search")
    async def search_emojis_api(req: EmojiSearchRequest) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        return await emoji_manager.search_emoji(
            req.query,
            emotion=req.emotion,
            content=req.content,
            limit=req.limit,
        )

    @router.post("/api/emojis/rebuild-index")
    async def rebuild_emoji_index() -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        return await emoji_manager.rebuild_index()

    @router.delete("/api/emojis/{emoji_hash}")
    def delete_emoji(emoji_hash: str) -> Dict[str, Any]:
        if emoji_manager is None:
            raise HTTPException(status_code=503, detail="表情包模块未挂载")
        res = emoji_manager.delete_emoji_detailed_sync(emoji_hash)
        if not res.get("ok"):
            code = 404 if res.get("not_found") else 400
            raise HTTPException(status_code=code, detail=str(res.get("error") or "表情包不存在"))
        return {"ok": True}

    return router
