"""End-to-end integration tests for Phase 3 A_Memorix WebUI Admin (real SDKMemoryKernel)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock

from PIL import Image

import base64
import httpx
import pytest
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import ChatSessionRecord, PersonRecord
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.codecs import decode_message_event, decode_notice_event
from maibot_mcp.webui.app import create_webui_app


def _make_png_bytes(rgb: tuple[int, int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (32, 32), rgb).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_phase3_memory_admin_full_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "models": {
                "providers": [{"name": "mock", "base_url": "http://127.0.0.1:9999/v1", "api_key": "k"}],
                "embedding": {"provider": "mock", "model": "mock-text-emb", "dimension": 16},
                "image_embedding": {"provider": "mock", "model": "mock-img-emb", "dimension": 16},
            },
            "memory": {
                "enabled": True,
                "llm_executor": "agent",
                "embedding_dimension": 16,
                "image_memory_enabled": True,
                "person_profile_enabled": True,
                "episode_enabled": True,
                "sparse_only_when_no_embedding": True,
            },
        }
    )

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    with db.session() as session:
        session.add(
            ChatSessionRecord(
                session_id="qq:group:2000000001",
                platform="qq",
                chat_type="group",
                target_id="2000000001",
                display_name="核心研发测试群",
                last_active_at=time.time(),
            )
        )

    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)

    async def _fake_text_emb(_task: str, texts: List[str]) -> List[List[float]]:
        out: List[List[float]] = []
        for t in texts:
            vec = [0.0] * 16
            for ch in t:
                vec[ord(ch) % 16] += 1.0
            norm = sum(v * v for v in vec) ** 0.5 or 1.0
            out.append([v / norm for v in vec])
        return out

    async def _fake_img_emb(_task: str, raw: bytes, mime_type: str = "image/jpeg") -> List[float]:
        _ = mime_type
        seed = sum(raw[:32]) % 16
        vec = [0.05] * 16
        vec[seed] = 1.0
        norm = sum(v * v for v in vec) ** 0.5 or 1.0
        return [v / norm for v in vec]

    monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_fake_text_emb))
    monkeypatch.setattr(llm, "create_image_embedding", AsyncMock(side_effect=_fake_img_emb))

    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    mem = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=emoji_mgr,
        learning_service=learning,
        llm_client=llm,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        memory_service=mem,
        llm_client=llm,
        emoji_manager=emoji_mgr,
        learning_service=learning,
    )

    await mem.start()
    try:
        assert mem.status()["state"] == "ready"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:7999",
            headers={"Authorization": f"Bearer {app.state.webui_auth.token}"},
        ) as client:
            # 1. Runtime status & save
            r_rt = await client.get("/api/memory/runtime/status")
            assert r_rt.status_code == 200
            rt_data = r_rt.json()
            assert rt_data["ready"] is True
            assert rt_data["runtime"]["embedding_dimension"] == 16

            r_save = await client.post("/api/memory/runtime/save")
            assert r_save.status_code == 200
            assert r_save.json().get("saved") is True

            # 2. Direct ingest note + chunked document
            r_note = await client.post(
                "/api/memory/ingest",
                json={
                    "kind": "note",
                    "mode": "direct",
                    "session_id": "qq:group:2000000001",
                    "text": "小舟同学在核心研发测试群里决定采用 SQLite 和 FAISS 构建长期记忆底座。",
                },
            )
            assert r_note.status_code == 200
            assert r_note.json()["ok"] is True

            r_doc = await client.post(
                "/api/memory/ingest",
                json={
                    "kind": "document",
                    "mode": "direct",
                    "session_id": "qq:group:2000000001",
                    "source_name": "design_spec",
                    "chunk_size": 400,
                    "text": "第一段架构说明：支持双向量池检索。\n\n第二段架构说明：支持两阶段安全抹除与恢复。",
                },
            )
            assert r_doc.status_code == 200
            assert r_doc.json()["ingested_chunks"] >= 1

            # 3. Antigravity queue mode for memory_extract
            r_q = await client.post(
                "/api/memory/ingest",
                json={
                    "kind": "document",
                    "mode": "queue",
                    "session_id": "qq:group:2000000001",
                    "source_name": "chat_log_paste",
                    "text": "小明昨天说他最喜欢吃抹茶冰淇淋，周末准备去杭州西湖。",
                },
            )
            assert r_q.status_code == 200
            assert r_q.json()["enqueued_tasks"] == 1

            claimed, _ = await learning.claim_tasks(grant_id="g_worker", task_types=["memory_extract"])
            assert claimed["claimed_count"] == 1
            task_id = claimed["tasks"][0]["task_id"]
            sub = await learning.submit_results(
                grant_id="g_worker",
                results=[
                    {
                        "task_id": task_id,
                        "memories": [{"text": "小明周末计划去杭州西湖旅游", "kind": "note", "tags": ["travel"]}],
                        "person_facts": [{"person_id": "qq:1000000001", "nickname": "小明", "fact": "最喜欢吃抹茶冰淇淋"}],
                    }
                ],
            )
            assert sub["receipts"][0]["memories_stored"] == 1
            assert sub["receipts"][0]["person_facts_stored"] == 1

            # 4. Structured Fact Claims CRUD + retract + restore
            r_fc = await client.post(
                "/api/memory/facts",
                json={
                    "scope_type": "person",
                    "scope_id": "qq:1000000001",
                    "fact_key": "常用语言",
                    "value_text": "Python 与 TypeScript",
                },
            )
            assert r_fc.status_code == 200
            claim_id = r_fc.json()["claim"]["claim_id"]

            r_fl = await client.get("/api/memory/facts?scope_type=person&scope_id=qq:1000000001")
            assert r_fl.status_code == 200
            assert any(c["claim_id"] == claim_id for c in r_fl.json()["items"])

            r_ret = await client.post(f"/api/memory/facts/{claim_id}/retract", json={"reason": "测试撤回"})
            assert r_ret.status_code == 200
            assert r_ret.json()["claim"]["status"] == "retracted"

            r_res = await client.post(f"/api/memory/facts/{claim_id}/restore", json={"reason": "测试恢复"})
            assert r_res.status_code == 200
            assert r_res.json()["claim"]["status"] == "active"

            # 4b. Internal "statement:<hash>" fact_key should not pollute user-facing titles
            r_stmt_fc = await client.post(
                "/api/memory/facts",
                json={
                    "scope_type": "person",
                    "scope_id": "qq:1000000001",
                    "fact_key": "statement:343d94d8c0f7f8d792649304b2c82b77:398411f21b2d4ff03edc8bcffe4d44fb",
                    "value_text": "小舟同学喜欢简洁直观的界面显示。",
                },
            )
            assert r_stmt_fc.status_code == 200
            stmt_claim_id = r_stmt_fc.json()["claim"]["claim_id"]

            r_stmt_det = await client.get(f"/api/memory/records/fact/{stmt_claim_id}")
            assert r_stmt_det.status_code == 200
            stmt_rec = r_stmt_det.json()["record"]
            assert "statement:" not in stmt_rec["title"]
            assert "小舟同学喜欢简洁直观的界面显示" in stmt_rec["title"]
            assert stmt_rec["metadata"]["fact_key"].startswith("statement:")

            r_human_det = await client.get(f"/api/memory/records/fact/{claim_id}")
            assert r_human_det.status_code == 200
            assert "常用语言" in r_human_det.json()["record"]["title"]

            r_stmt_tl = await client.get("/api/memory/timeline?types=fact")
            assert r_stmt_tl.status_code == 200
            stmt_tl_ev = next(ev for ev in r_stmt_tl.json()["items"] if ev["record_id"] == stmt_claim_id)
            assert "statement:" not in stmt_tl_ev["title"]

            # 5. Records Search + Right Drawer Detail (verifying real chat_name)
            r_srch = await client.get("/api/memory/records/search?query=SQLite&types=paragraph,fact")
            assert r_srch.status_code == 200
            srch_items = r_srch.json()["items"]
            assert len(srch_items) >= 1
            p_item = next(it for it in srch_items if it["record_type"] == "paragraph")
            assert p_item["chat_name"] == "核心研发测试群"

            r_det = await client.get(f"/api/memory/records/paragraph/{p_item['record_id']}")
            assert r_det.status_code == 200
            assert r_det.json()["record"]["record_id"] == p_item["record_id"]

            # 6. Profiles list & detail
            r_profs = await client.get("/api/memory/profiles")
            assert r_profs.status_code == 200
            assert any(p["person_id"] == "qq:1000000001" for p in r_profs.json()["items"])

            r_pdet = await client.get("/api/memory/profiles/qq:1000000001")
            assert r_pdet.status_code == 200
            assert "抹茶冰淇淋" in r_pdet.json()["profile"]["summary"]

            # 6b. Force refresh endpoint works + save_person_fact binds source to person_id + delete prunes local summary
            r_prefresh = await client.get("/api/memory/profiles/qq:1000000001?force_refresh=true")
            assert r_prefresh.status_code == 200

            await mem.save_person_fact(
                person_id="qq:1000000001",
                nickname="小舟同学",
                fact="临时待删的私聊测试事实条目",
                session_id="qq:private:1000000001",
            )
            r_pf_srch = await client.get("/api/memory/records/search?query=临时待删的私聊测试事实条目&types=paragraph")
            assert r_pf_srch.status_code == 200
            pf_item = next(it for it in r_pf_srch.json()["items"] if "临时待删的私聊测试事实条目" in it.get("summary", "") or "临时待删的私聊测试事实条目" in it.get("content", ""))
            assert pf_item["source"] == "person_fact:qq:1000000001"

            # Simulate legacy mis-sourced paragraph ("person_fact:qq:private:1000000001") and verify delete never queues session_id as person_id
            assert mem.kernel is not None and mem.kernel.metadata_store is not None
            with mem.kernel.metadata_store.transaction(immediate=True) as conn_meta:
                conn_meta.execute(
                    "UPDATE paragraphs SET source = 'person_fact:qq:private:1000000001' WHERE hash = ?",
                    (pf_item["record_id"],),
                )

            r_pf_del = await client.post(
                "/api/memory/delete/execute",
                json={"mode": "paragraph", "selector": {"hashes": [pf_item["record_id"]]}, "reason": "清理私聊测试事实"},
            )
            assert r_pf_del.status_code == 200
            pf_del_body = r_pf_del.json()
            assert pf_del_body["success"] is True

            bad_queue = mem.kernel.metadata_store.query(
                "SELECT person_id FROM person_profile_refresh_queue WHERE person_id LIKE '%:private:%' OR person_id LIKE '%:group:%'"
            )
            assert bad_queue == []
            r_pdet_after = await client.get("/api/memory/profiles/qq:1000000001")
            assert r_pdet_after.status_code == 200
            assert "临时待删的私聊测试事实条目" not in r_pdet_after.json()["profile"]["summary"]

            # Restore brings the person_fact back into local profile_summary as well
            r_pf_restore = await client.post(
                "/api/memory/delete/restore",
                json={"operation_id": pf_del_body["operation_id"], "reason": "恢复私聊测试事实"},
            )
            assert r_pf_restore.status_code == 200
            assert r_pf_restore.json()["success"] is True
            r_pdet_restored = await client.get("/api/memory/profiles/qq:1000000001")
            assert r_pdet_restored.status_code == 200
            assert "临时待删的私聊测试事实条目" in r_pdet_restored.json()["profile"]["summary"]

            # Reject session_id passed directly as person_id
            bad_save = await mem.save_person_fact(person_id="qq:private:1000000001", fact="不应写入")
            assert bad_save["ok"] is False

            # 6c. Group card clear + cross-person cosplayed alias hygiene (1000000002 vs 1000000003)
            ev_owner = decode_message_event(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 3000000001,
                    "group_id": 2000000001,
                    "user_id": 1000000003,
                    "message_id": 90001,
                    "sender": {"user_id": 1000000003, "nickname": "꧁绿♛叶꧂", "card": ""},
                    "message": [{"type": "text", "data": {"text": "大家好"}}],
                },
                bot_qq="3000000001",
            )
            ev_cosplay = decode_message_event(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 3000000001,
                    "group_id": 2000000001,
                    "user_id": 1000000002,
                    "message_id": 90002,
                    "sender": {"user_id": 1000000002, "nickname": "示例成员乙", "card": "꧁绿♛叶꧂"},
                    "message": [{"type": "text", "data": {"text": "假装是冬夜"}}],
                },
                bot_qq="3000000001",
            )
            assert ev_owner is not None and ev_cosplay is not None
            await fm.ingest_event(ev_owner)
            await fm.ingest_event(ev_cosplay)
            with db.session(auto_commit=False) as s_check:
                p_cos = s_check.get(PersonRecord, "qq:1000000002")
                assert p_cos is not None
                assert p_cos.nickname == "示例成员乙"
                assert p_cos.cardname == "꧁绿♛叶꧂"

            # Even while cosplaying, 1000000002 must not steal 1000000003's primary name as profile title
            await mem.save_person_fact(person_id="qq:1000000003", nickname="꧁绿♛叶꧂", fact="喜欢策略类单机游戏")
            await mem.save_person_fact(person_id="qq:1000000002", nickname="示例成员乙", fact="通关了十三机兵防卫圈")
            r_cos_det = await client.get("/api/memory/profiles/qq:1000000002?force_refresh=true")
            assert r_cos_det.status_code == 200
            assert r_cos_det.json()["profile"]["person_name"] == "示例成员乙"

            # Clearing group card + subsequent recall notice must clear cardname and preserve nickname
            ev_cleared = decode_message_event(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 3000000001,
                    "group_id": 2000000001,
                    "user_id": 1000000002,
                    "message_id": 90003,
                    "sender": {"user_id": 1000000002, "nickname": "示例成员乙", "card": ""},
                    "message": [{"type": "text", "data": {"text": "改回来了"}}],
                },
                bot_qq="3000000001",
            )
            ev_recall = decode_notice_event(
                {
                    "post_type": "notice",
                    "notice_type": "group_recall",
                    "self_id": 3000000001,
                    "group_id": 2000000001,
                    "user_id": 1000000002,
                    "message_id": 90002,
                },
                bot_qq="3000000001",
            )
            assert ev_cleared is not None and ev_recall is not None
            await fm.ingest_event(ev_cleared)
            await fm.ingest_event(ev_recall)
            with db.session(auto_commit=False) as s_check2:
                p_after = s_check2.get(PersonRecord, "qq:1000000002")
                assert p_after is not None
                assert p_after.nickname == "示例成员乙"
                assert p_after.cardname == ""

            # Cross-person alias recorded in metadata_store is pruned by _sanitize_identity_aliases_sync
            mem.kernel.metadata_store.observe_person_identity(
                person_id="qq:1000000003",
                platform="qq",
                user_id="1000000003",
                aliases=["꧁绿♛叶꧂"],
                group_id="2000000001",
                preferred_name="꧁绿♛叶꧂",
            )
            mem.kernel.metadata_store.observe_person_identity(
                person_id="qq:1000000002",
                platform="qq",
                user_id="1000000002",
                aliases=["示例成员乙", "꧁绿♛叶꧂"],
                group_id="2000000001",
                preferred_name="示例成员乙",
            )
            purged_cnt = mem._sanitize_identity_aliases_sync(mem.kernel.metadata_store, db)
            assert purged_cnt >= 1
            assert mem.kernel.metadata_store.get_person_profile_refresh_request("qq:1000000002") is not None
            id_2148 = mem.kernel.metadata_store.get_person_identity("qq:1000000002")
            id_2214 = mem.kernel.metadata_store.get_person_identity("qq:1000000003")
            assert id_2148 is not None and "꧁绿♛叶꧂" not in id_2148["aliases"]
            assert id_2214 is not None and "꧁绿♛叶꧂" in id_2214["aliases"]

            r_profs_after = await client.get("/api/memory/profiles")
            prof_map = {p["person_id"]: p for p in r_profs_after.json()["items"]}
            assert prof_map["qq:1000000002"]["person_name"] == "示例成员乙"
            assert prof_map["qq:1000000003"]["person_name"] == "꧁绿♛叶꧂"

            # 7. Chronological Timeline
            r_tl = await client.get("/api/memory/timeline?chat_id=qq:group:2000000001")
            assert r_tl.status_code == 200
            tl_items = r_tl.json()["items"]
            assert len(tl_items) >= 2
            assert all(ev["chat_name"] == "核心研发测试群" for ev in tl_items)

            # 8. Image Memory Admin (ingest -> list -> content -> observe -> delete_occurrence)
            assert mem.kernel is not None
            png_bytes = _make_png_bytes((220, 80, 40))
            ing_img = await mem.kernel.image_memory(
                action="ingest",
                image_bytes=png_bytes,
                chat_id="qq:group:2000000001",
                external_ref="chat:qq:group:2000000001:img_m1:0",
                message_id="img_m1",
                occurred_at=time.time(),
            )
            asset_id = str(ing_img.get("asset_id") or "")
            occ_id = str(ing_img.get("occurrence_id") or "")
            assert asset_id and occ_id

            r_imgs = await client.get("/api/memory/images")
            assert r_imgs.status_code == 200
            assert any(a["asset_id"] == asset_id for a in r_imgs.json().get("items", []))

            r_img_det = await client.get(f"/api/memory/images/{asset_id}")
            assert r_img_det.status_code == 200
            assert r_img_det.json()["asset"]["asset_id"] == asset_id

            r_img_bin = await client.get(f"/api/memory/images/{asset_id}/content")
            assert r_img_bin.status_code == 200
            assert len(r_img_bin.content) > 20

            r_obs = await client.post(
                "/api/memory/images/observations",
                json={"occurrence_id": occ_id, "text": "一张红色测试方块图片", "confirm_status": "confirmed"},
            )
            assert r_obs.status_code == 200

            r_del_occ = await client.delete(f"/api/memory/images/occurrences/{occ_id}")
            assert r_del_occ.status_code == 200

            # 9. Bundles (.amembundle) export -> download -> inspect
            r_exp = await client.post(
                "/api/memory/bundles/export",
                json={"name": "phase3-test-bundle", "content_level": "knowledge", "selector": {"type": "all"}},
            )
            assert r_exp.status_code == 200
            exp_body: Dict[str, Any] = r_exp.json()
            assert exp_body.get("success") is True
            bundle_file = str(exp_body["file_name"])

            r_dl = await client.get(f"/api/memory/bundles/download/{bundle_file}")
            assert r_dl.status_code == 200
            assert len(r_dl.content) > 50

            r_insp = await client.post(
                "/api/memory/bundles/import",
                json={
                    "file_name": bundle_file,
                    "data_base64": base64.b64encode(r_dl.content).decode("ascii"),
                    "inspect_only": True,
                },
            )
            assert r_insp.status_code == 200
            assert r_insp.json().get("success") is True
            assert r_insp.json().get("staged_file_name")

            # 10. Two-Phase Safe Delete (Preview -> Execute -> Operations -> Restore)
            p_hash = p_item["record_id"]
            r_prev = await client.post(
                "/api/memory/delete/preview",
                json={"mode": "paragraph", "selector": {"hashes": [p_hash]}},
            )
            assert r_prev.status_code == 200
            assert r_prev.json()["success"] is True
            assert r_prev.json()["counts"]["paragraphs"] == 1

            r_exec = await client.post(
                "/api/memory/delete/execute",
                json={"mode": "paragraph", "selector": {"hashes": [p_hash]}, "reason": "单元测试抹除"},
            )
            assert r_exec.status_code == 200
            exec_body = r_exec.json()
            assert exec_body["success"] is True
            op_id = str(exec_body["operation_id"])

            # After execute, active search should NOT return the deleted paragraph
            r_after = await client.get("/api/memory/records/search?query=SQLite&types=paragraph")
            assert all(it["record_id"] != p_hash for it in r_after.json()["items"])

            # Audit log lists the operation
            r_ops = await client.get("/api/memory/delete/operations")
            assert r_ops.status_code == 200
            assert any(op["operation_id"] == op_id for op in r_ops.json()["items"])

            # Restore brings the paragraph back!
            r_restore = await client.post(
                "/api/memory/delete/restore",
                json={"operation_id": op_id, "reason": "单元测试恢复"},
            )
            assert r_restore.status_code == 200
            assert r_restore.json()["success"] is True

            r_restored = await client.get("/api/memory/records/search?query=SQLite&types=paragraph")
            assert any(it["record_id"] == p_hash for it in r_restored.json()["items"])
    finally:
        await mem.stop()
        await fm.stop_all()
        await emoji_mgr.close()
        await img_pipe.close()
        db.close()
