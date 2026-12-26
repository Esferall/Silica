"""FastAPI router for MaiBot-aligned A_Memorix WebUI Admin (Phase 3)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.learning.service import split_learning_text
from maibot_mcp.memory.admin_service import MemoryAdminFacade

if TYPE_CHECKING:
    from maibot_mcp.learning.service import LearningService
    from maibot_mcp.memory.service import MemoryService


class FactCreateBody(BaseModel):
    scope_type: str = "person"
    scope_id: str
    fact_key: str
    value_text: str
    polarity: str = "positive"
    cardinality: str = "set"
    stability: str = "stable"
    profile_section: str = "stable_facts"
    authority: str = "manual"
    confidence: float = 1.0
    reason: str = "webui_fact_create"


class FactUpdateBody(BaseModel):
    fact_key: Optional[str] = None
    value_text: Optional[str] = None
    polarity: Optional[str] = None
    cardinality: Optional[str] = None
    stability: Optional[str] = None
    profile_section: Optional[str] = None
    authority: Optional[str] = None
    confidence: Optional[float] = None
    reason: str = "webui_fact_update"


class FactStatusBody(BaseModel):
    reason: str = ""


class MemoryIngestBody(BaseModel):
    kind: str = "note"  # note | summary | person_fact | document
    mode: str = "direct"  # direct | queue (Antigravity background worker)
    text: str
    session_id: str = ""
    source_name: str = "webui_import"
    person_id: str = ""
    nickname: str = ""
    tags: List[str] = Field(default_factory=list)
    chunk_size: int = Field(default=1600, ge=300, le=6000)


class ImageObservationBody(BaseModel):
    occurrence_id: str
    text: str
    confirm_status: str = "confirmed"


class ImageSimilarSearchBody(BaseModel):
    candidate_limit: int = Field(default=8, ge=1, le=24)
    similarity_threshold: Optional[float] = None


class BundleExportBody(BaseModel):
    name: str = "Silica 记忆导出"
    content_level: str = "knowledge"  # knowledge | full
    selector: Dict[str, Any] = Field(default_factory=lambda: {"type": "all"})
    description: str = ""
    version: str = "1.0.0"


class BundleImportBody(BaseModel):
    file_name: str = ""
    data_base64: str = ""
    staged_file_name: str = ""
    inspect_only: bool = False
    scope_type: str = "global"
    chat_id: str = ""
    mode: str = "merge"


class DeletePlanBody(BaseModel):
    mode: str  # paragraph | relation | entity | source | mixed
    selector: Dict[str, Any] = Field(default_factory=dict)
    reason: str = ""


class DeleteRestoreBody(BaseModel):
    operation_id: str
    reason: str = ""


class GraphNodeCreateBody(BaseModel):
    name: str


class GraphNodeRenameBody(BaseModel):
    name: str
    new_name: str
    reason: str = ""


class GraphEdgeCreateBody(BaseModel):
    subject: str
    predicate: str
    object: str
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)


class GraphEdgeWeightBody(BaseModel):
    hash: str
    weight: float = Field(ge=0.0, le=1.0)


class ProfileAliasesBody(BaseModel):
    aliases: List[str] = Field(default_factory=list)


class ProfileOverrideBody(BaseModel):
    profile_text: str


class ProfileEvidenceCorrectBody(BaseModel):
    evidence_type: str = "paragraph"
    hash: str
    reason: str = ""


class V5RelationActionBody(BaseModel):
    action: str  # reinforce | weaken | remember_forever | forget | freeze | restore
    target: str
    reason: str = ""


class EpisodeRebuildBody(BaseModel):
    sources: List[str] = Field(default_factory=list)
    rebuild_all: bool = False


class FeedbackRollbackBody(BaseModel):
    reason: str = ""


def create_memory_admin_router(
    *,
    memory_service: Optional["MemoryService"],
    db: DatabaseManager,
    learning_service: Optional["LearningService"] = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/memory", tags=["memory-admin"])
    facade = MemoryAdminFacade(memory_service=memory_service, db=db) if memory_service is not None else None

    def _require_facade() -> MemoryAdminFacade:
        if facade is None or memory_service is None:
            raise HTTPException(status_code=503, detail="长期记忆服务未挂载")
        return facade

    def _handle_err(exc: Exception) -> HTTPException:
        if isinstance(exc, HTTPException):
            return exc
        if isinstance(exc, LookupError):
            return HTTPException(status_code=404, detail=str(exc))
        if isinstance(exc, (ValueError, TypeError)):
            return HTTPException(status_code=400, detail=str(exc))
        if isinstance(exc, RuntimeError):
            return HTTPException(status_code=503, detail=str(exc))
        return HTTPException(status_code=500, detail=str(exc))

    # ------------------------------------------------------------------
    # 1. Records Search & Context Detail (Sync def -> threadpool)
    # ------------------------------------------------------------------

    @router.get("/records/search")
    def search_records(
        query: str = "",
        types: str = "",
        chat_id: str = "",
        include_inactive: bool = False,
        limit: int = 60,
    ) -> Dict[str, Any]:
        f = _require_facade()
        parsed_types = [t.strip() for t in types.split(",") if t.strip()]
        try:
            return f.search_records_sync(
                query=query,
                record_types=parsed_types,
                chat_id=chat_id,
                include_inactive=include_inactive,
                limit=limit,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/records/{record_type}/{record_id}")
    def get_record_detail(record_type: str, record_id: str, limit: int = 30) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return f.get_record_detail_sync(record_type, record_id, limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    # ------------------------------------------------------------------
    # 2. Person Profiles & Structured Facts
    # ------------------------------------------------------------------

    @router.get("/profiles")
    async def list_profiles(query: str = "", limit: int = 80) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.list_profiles(query=query, limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/profiles/{person_id}/evidence")
    async def get_profile_evidence(person_id: str, limit: int = 30) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.get_profile_evidence(person_id, limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/profiles/{person_id}/evidence/correct")
    async def correct_profile_evidence(person_id: str, req: ProfileEvidenceCorrectBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.correct_profile_evidence(
                person_id=person_id,
                evidence_type=req.evidence_type,
                hash_value=req.hash,
                reason=req.reason,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/profiles/{person_id}/aliases")
    async def get_profile_aliases(person_id: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.get_profile_aliases(person_id)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.put("/profiles/{person_id}/aliases")
    async def set_profile_aliases(person_id: str, req: ProfileAliasesBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.set_profile_aliases(person_id, req.aliases)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.delete("/profiles/{person_id}/aliases")
    async def delete_profile_aliases(person_id: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.delete_profile_aliases(person_id)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/profiles/{person_id}/override")
    async def set_profile_override(person_id: str, req: ProfileOverrideBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.set_profile_override(person_id, req.profile_text)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.delete("/profiles/{person_id}/override")
    async def delete_profile_override(person_id: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.delete_profile_override(person_id)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/profiles/{person_id:path}")
    async def get_profile_detail(person_id: str, force_refresh: bool = False) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.get_profile_detail(person_id, force_refresh=force_refresh)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/facts")
    async def list_facts(
        scope_type: str = "person",
        scope_id: str = "",
        statuses: str = "active",
        limit: int = 200,
    ) -> Dict[str, Any]:
        f = _require_facade()
        parsed_statuses = [s.strip() for s in statuses.split(",") if s.strip()] or ["active"]
        try:
            return await f.list_facts(
                scope_type=scope_type,
                scope_id=scope_id,
                statuses=parsed_statuses,
                limit=limit,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/facts")
    async def create_fact(req: FactCreateBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            res = await f.create_fact(req.model_dump())
            if not res.get("success", False):
                raise HTTPException(status_code=400, detail=str(res.get("error") or "创建事实失败"))
            return res
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.patch("/facts/{claim_id}")
    async def update_fact(claim_id: str, req: FactUpdateBody) -> Dict[str, Any]:
        f = _require_facade()
        patch = {k: v for k, v in req.model_dump().items() if v is not None}
        try:
            res = await f.update_fact(claim_id, patch)
            if not res.get("success", False):
                raise HTTPException(status_code=400, detail=str(res.get("error") or "更新事实失败"))
            return res
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/facts/{claim_id}/retract")
    async def retract_fact(claim_id: str, req: FactStatusBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.change_fact_status("retract", claim_id, reason=req.reason)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/facts/{claim_id}/restore")
    async def restore_fact(claim_id: str, req: FactStatusBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.change_fact_status("restore", claim_id, reason=req.reason)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/ingest")
    async def ingest_memory(req: MemoryIngestBody) -> Dict[str, Any]:
        _require_facade()
        assert memory_service is not None
        cleaned = req.text.strip()
        if not cleaned:
            raise HTTPException(status_code=400, detail="写入文本不能为空")
        kind = req.kind.strip().lower()
        mode = req.mode.strip().lower()
        target_sid = req.session_id.strip() or "global:webui"
        tags = [t.strip() for t in req.tags if t.strip()]

        if mode == "queue":
            if learning_service is None:
                raise HTTPException(status_code=503, detail="后台学习队列服务未挂载")
            try:
                return await learning_service.enqueue_memory_extract_text(
                    text=cleaned,
                    session_id=target_sid,
                    source_name=req.source_name.strip() or "webui_paste",
                    max_chunk_chars=req.chunk_size,
                )
            except Exception as exc:
                raise _handle_err(exc) from exc

        try:
            if kind == "person_fact":
                if not req.person_id.strip():
                    raise ValueError("写入人物事实时必须提供 person_id")
                return await memory_service.save_person_fact(
                    person_id=req.person_id.strip(),
                    nickname=req.nickname.strip(),
                    fact=cleaned,
                    session_id=target_sid,
                )
            if kind == "summary":
                return await memory_service.ingest_summary(
                    text=cleaned,
                    session_id=target_sid,
                    tags=tags or ["webui_summary"],
                )
            if kind == "document":
                chunks = split_learning_text(cleaned, max_len=req.chunk_size)
                ingested = 0
                for idx, chunk in enumerate(chunks):
                    res = await memory_service.ingest_text(
                        text=chunk,
                        session_id=target_sid,
                        source_type="document",
                        tags=tags or ["document_import", req.source_name.strip() or "paste"],
                        metadata={"source_name": req.source_name.strip() or "paste", "chunk_index": idx, "total_chunks": len(chunks)},
                    )
                    if res.get("ok"):
                        ingested += 1
                return {"ok": True, "mode": "direct", "total_chunks": len(chunks), "ingested_chunks": ingested}
            return await memory_service.ingest_text(
                text=cleaned,
                session_id=target_sid,
                source_type="webui_note",
                tags=tags or ["webui_note"],
                metadata={"source_name": req.source_name.strip() or "webui_note"},
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    # ------------------------------------------------------------------
    # 3. Image Memory
    # ------------------------------------------------------------------

    @router.get("/images/status")
    async def get_image_status() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.image_status()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/images/chats")
    async def get_image_chats() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.list_image_chats()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/images")
    async def list_images(chat_id: str = "", limit: int = 48, offset: int = 0) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.list_images(chat_id=chat_id, limit=limit, offset=offset)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/images/{asset_id}/content")
    def get_image_content(asset_id: str) -> FileResponse:
        f = _require_facade()
        try:
            path, mime = f.resolve_image_content_sync(asset_id)
            return FileResponse(path=path, media_type=mime)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/images/{asset_id}")
    async def get_image_detail(asset_id: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.get_image_detail(asset_id)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/images/observations")
    async def save_image_observation(req: ImageObservationBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.save_image_observation(
                occurrence_id=req.occurrence_id,
                text=req.text,
                confirm_status=req.confirm_status,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/images/{asset_id}/search")
    async def search_similar_images(asset_id: str, req: ImageSimilarSearchBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.search_similar_images(
                asset_id=asset_id,
                candidate_limit=req.candidate_limit,
                similarity_threshold=req.similarity_threshold,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.delete("/images/occurrences/{occurrence_id}")
    async def delete_image_occurrence(occurrence_id: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.delete_image_occurrence(occurrence_id)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.delete("/images/links/{link_id}")
    async def delete_image_link(link_id: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.unlink_image_memory(link_id)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/images/reindex")
    async def reindex_images() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.reindex_images()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/images/retry-jobs")
    async def retry_image_jobs() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.retry_failed_image_jobs()
        except Exception as exc:
            raise _handle_err(exc) from exc

    # ------------------------------------------------------------------
    # 4. Memory Timeline (Sync def -> threadpool)
    # ------------------------------------------------------------------

    @router.get("/timeline")
    def get_timeline(
        chat_id: str = "",
        types: str = "",
        time_start: Optional[float] = None,
        time_end: Optional[float] = None,
        limit: int = 120,
    ) -> Dict[str, Any]:
        f = _require_facade()
        parsed_types = [t.strip() for t in types.split(",") if t.strip()]
        try:
            return f.get_timeline_sync(
                chat_id=chat_id,
                event_types=parsed_types,
                time_start=time_start,
                time_end=time_end,
                limit=limit,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    # ------------------------------------------------------------------
    # 5. Bundles (.amembundle)
    # ------------------------------------------------------------------

    @router.get("/bundles")
    async def list_bundles(limit: int = 50) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.list_bundles(limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/bundles/export")
    async def export_bundle(req: BundleExportBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.export_bundle(
                name=req.name,
                content_level=req.content_level,
                selector=req.selector,
                description=req.description,
                version=req.version,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/bundles/download/{file_name}")
    async def download_bundle(file_name: str) -> FileResponse:
        f = _require_facade()
        try:
            path = await f.resolve_bundle_file(file_name)
            return FileResponse(
                path=path,
                filename=path.name,
                media_type="application/octet-stream",
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/bundles/import")
    async def import_bundle(req: BundleImportBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.import_or_inspect_bundle_base64(
                file_name=req.file_name,
                data_base64=req.data_base64,
                staged_file_name=req.staged_file_name,
                inspect_only=req.inspect_only,
                scope_type=req.scope_type,
                chat_id=req.chat_id,
                mode=req.mode,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.delete("/bundles/{installation_id}")
    async def uninstall_bundle(installation_id: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.uninstall_bundle(installation_id)
        except Exception as exc:
            raise _handle_err(exc) from exc

    # ------------------------------------------------------------------
    # 6. Two-Phase Safe Delete & Sources
    # ------------------------------------------------------------------

    @router.get("/sources")
    async def list_sources(query: str = "", limit: int = 100) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.list_sources(query=query, limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/delete/preview")
    async def preview_delete(req: DeletePlanBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.preview_delete(mode=req.mode, selector=req.selector)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/delete/execute")
    async def execute_delete(req: DeletePlanBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.execute_delete(mode=req.mode, selector=req.selector, reason=req.reason)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/delete/restore")
    async def restore_delete(req: DeleteRestoreBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.restore_delete(operation_id=req.operation_id, reason=req.reason)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/delete/operations")
    async def list_delete_operations(limit: int = 50) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.list_delete_operations(limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    # ------------------------------------------------------------------
    # 7. Runtime Status, Self-Check, Vector Spaces & Rebuild
    # ------------------------------------------------------------------

    @router.get("/runtime/status")
    async def get_runtime_status() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.runtime_status()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/runtime/self-check")
    async def run_self_check() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.runtime_self_check()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/runtime/save")
    async def save_runtime() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.runtime_save()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/runtime/rebuild-vectors")
    async def rebuild_vectors() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.runtime_rebuild_vectors()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/runtime/backfill-once")
    async def backfill_once() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.runtime_backfill_once()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.delete("/runtime/vector-spaces/{space_id}")
    async def delete_vector_space(space_id: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.delete_vector_space(space_id)
        except Exception as exc:
            raise _handle_err(exc) from exc

    # ------------------------------------------------------------------
    # 8. Knowledge Graph Admin (Phase 4A)
    # ------------------------------------------------------------------

    @router.get("/graph")
    async def get_graph(limit: int = 180) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.get_graph(limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/graph/search")
    async def search_graph(query: str, limit: int = 60) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.search_graph(query=query, limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/graph/node-detail")
    async def get_graph_node_detail(node_id: str, relation_limit: int = 25, paragraph_limit: int = 20) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.get_graph_node_detail(
                node_id=node_id,
                relation_limit=relation_limit,
                paragraph_limit=paragraph_limit,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/graph/node")
    async def create_graph_node(req: GraphNodeCreateBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.create_graph_node(name=req.name)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/graph/node/rename")
    async def rename_graph_node(req: GraphNodeRenameBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.rename_graph_node(name=req.name, new_name=req.new_name, reason=req.reason)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.delete("/graph/node")
    async def delete_graph_node(name: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.delete_graph_node(name=name)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/graph/edge")
    async def create_graph_edge(req: GraphEdgeCreateBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.create_graph_edge(
                subject=req.subject,
                predicate=req.predicate,
                obj=req.object,
                confidence=req.confidence,
            )
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.delete("/graph/edge")
    async def delete_graph_edge(hash: str) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.delete_graph_edge(relation_hash=hash)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/graph/edge/weight")
    async def update_graph_edge_weight(req: GraphEdgeWeightBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.update_graph_edge_weight(relation_hash=req.hash, weight=req.weight)
        except Exception as exc:
            raise _handle_err(exc) from exc

    # ------------------------------------------------------------------
    # 9. Maintenance: V5 Relation Lifecycle, Episodes, Feedback Corrections
    # ------------------------------------------------------------------

    @router.get("/v5/status")
    async def get_v5_status(target: str = "", limit: int = 60) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.v5_status(target=target, limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/v5/recycle-bin")
    async def get_v5_recycle_bin(limit: int = 60) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.v5_recycle_bin(limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/v5/action")
    async def run_v5_action(req: V5RelationActionBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.v5_relation_action(action=req.action, target=req.target, reason=req.reason)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/v5/maintain")
    async def run_v5_maintain() -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.v5_maintain_once()
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/episodes")
    async def list_episodes(query: str = "", source: str = "", limit: int = 40) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.list_episodes(query=query, source=source, limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/episodes/status")
    async def get_episodes_status(limit: int = 20) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.episode_status(limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/episodes/rebuild")
    async def rebuild_episodes(req: EpisodeRebuildBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.rebuild_episodes(sources=req.sources, rebuild_all=req.rebuild_all)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/episodes/process-pending")
    async def process_pending_episodes(limit: int = 20) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.process_pending_episodes(limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.get("/corrections")
    async def list_corrections(query: str = "", limit: int = 50) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.list_feedback_corrections(query=query, limit=limit)
        except Exception as exc:
            raise _handle_err(exc) from exc

    @router.post("/corrections/{task_id}/rollback")
    async def rollback_correction(task_id: int, req: FeedbackRollbackBody) -> Dict[str, Any]:
        f = _require_facade()
        try:
            return await f.rollback_feedback_correction(task_id=task_id, reason=req.reason)
        except Exception as exc:
            raise _handle_err(exc) from exc

    return router
