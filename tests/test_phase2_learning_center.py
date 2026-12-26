"""Tests for Phase 2 MaiBot-aligned Learning Center APIs (Expression, Jargon, Emoji 4-state, Antigravity-queue Text Learning)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

import base64

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import ChatSessionRecord
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.webui.app import create_webui_app


def _make_png_b64(rgb: tuple[int, int, int]) -> str:
    buf = BytesIO()
    Image.new("RGB", (32, 32), rgb).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


async def test_phase2_expression_jargon_emoji_and_antigravity_text_learning_queue(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.memory.enabled = False
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    with db.session() as session:
        session.add(
            ChatSessionRecord(
                session_id="qq:group:9001",
                platform="qq",
                chat_type="group",
                target_id="9001",
                display_name="熟人吹水群",
            )
        )
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    llm = OpenAICompatClient(cm)
    mem = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)
    emoji = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=emoji,
        image_pipeline=img_pipe,
    )
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=emoji,
        learning_service=learning,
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
        emoji_manager=emoji,
        learning_service=learning,
    )

    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})

        # 1. Expression CRUD, star curate, quick card review (approve & delete), export & import
        r_e1 = client.post(
            "/api/learning/expressions",
            json={"situation": "群友发离谱截图时", "style": "简短吐槽一句", "session_id": "qq:group:9001"},
        )
        assert r_e1.status_code == 200
        e1_id = r_e1.json()["item"]["id"]
        assert r_e1.json()["item"]["is_curated"] is False

        r_e2 = client.post(
            "/api/learning/expressions",
            json={"situation": "大家打招呼时", "style": "轻松回一句", "is_global": True},
        )
        assert r_e2.status_code == 200
        assert r_e2.json()["item"]["is_curated"] is True
        assert r_e2.json()["item"]["display_name"] == "全局（所有聊天）"

        # Star curate e1 non-destructively
        r_star = client.patch(f"/api/learning/expressions/{e1_id}/review-status", json={"approved": True})
        assert r_star.status_code == 200
        assert r_star.json()["item"]["is_curated"] is True

        # Create e3 and reject via quick reviewer -> must delete e3
        e3_id = client.post(
            "/api/learning/expressions",
            json={"situation": "无聊刷屏", "style": "水一条", "session_id": "qq:group:9001"},
        ).json()["item"]["id"]
        r_rev = client.post("/api/learning/expressions/review/batch", json={"items": [{"id": e3_id, "approved": False}]})
        assert r_rev.status_code == 200
        assert r_rev.json()["deleted"] == 1

        # Export MaiBot-compatible JSON & re-import skipping duplicates
        r_exp = client.post("/api/learning/expressions/export", json={"session_id": "qq:group:9001"})
        assert r_exp.status_code == 200
        exp_payload = r_exp.json()
        assert exp_payload["type"] == "maibot.expression.export"
        assert len(exp_payload["expressions"]) == 1
        r_imp = client.post(
            "/api/learning/expressions/import",
            json={"expressions": exp_payload["expressions"], "session_ids": ["qq:group:9001"], "is_global": False},
        )
        assert r_imp.status_code == 200
        assert r_imp.json()["skipped"] == 1

        # 2. Jargon CRUD, Pin/Unpin (MANUAL protects against AI overwrite), 6-way classification
        r_j1 = client.post(
            "/api/learning/jargons",
            json={"content": "开摆", "meaning": "决定暂时放弃努力休息一下", "session_id": "qq:group:9001"},
        )
        assert r_j1.status_code == 200
        j1_id = r_j1.json()["item"]["id"]
        assert r_j1.json()["item"]["created_by"] == "MANUAL"

        # AI upsert must NOT overwrite pinned MANUAL meaning
        learning._upsert_jargons_sync("qq:group:9001", [{"content": "开摆", "meaning": "AI猜的新含义"}])
        r_jlist = client.get("/api/learning/jargons?classification=manual_jargon")
        assert r_jlist.status_code == 200
        assert r_jlist.json()["items"][0]["meaning"] == "决定暂时放弃努力休息一下"

        # Unpin -> AI CAN update
        client.patch(f"/api/learning/jargons/{j1_id}", json={"created_by": "AI"})
        learning._upsert_jargons_sync("qq:group:9001", [{"content": "开摆", "meaning": "AI更新的新含义"}])
        r_jlist2 = client.get("/api/learning/jargons?classification=confirmed_jargon")
        assert r_jlist2.json()["items"][0]["meaning"] == "AI更新的新含义"

        # Batch set is_jargon=False -> appears under confirmed_not_jargon
        client.post("/api/learning/jargons/batch/set-jargon", json={"ids": [j1_id], "is_jargon": False})
        r_not = client.get("/api/learning/jargons?classification=confirmed_not_jargon")
        assert r_not.json()["total"] == 1

        # 3. Emoji upload, 4-state transitions (adopted -> discarded -> adopted -> unknown), batch delete
        r_up = client.post(
            "/api/emojis/upload",
            json={"data_base64": _make_png_b64((220, 80, 40)), "description": "开心大笑", "emotion_tags": ["开心", "大笑"]},
        )
        assert r_up.status_code == 200
        ehash = r_up.json()["emoji"]["emoji_hash"]
        assert r_up.json()["emoji"]["status"] == "adopted"

        # Ban -> discarded
        r_ban = client.post(f"/api/emojis/{ehash}/ban")
        assert r_ban.status_code == 200
        assert r_ban.json()["emoji"]["status"] == "discarded"
        assert client.get("/api/emojis?status=discarded").json()["total"] == 1

        # Re-register -> adopted (unban)
        r_reg = client.post(f"/api/emojis/{ehash}/register")
        assert r_reg.status_code == 200
        assert r_reg.json()["emoji"]["status"] == "adopted"

        # Edit to unknown clears description
        r_edit = client.patch(f"/api/emojis/{ehash}", json={"status": "unknown"})
        assert r_edit.status_code == 200
        assert r_edit.json()["emoji"]["status"] == "unknown"
        assert r_edit.json()["emoji"]["description"] == ""

        # Batch delete
        r_bdel = client.post("/api/emojis/batch/delete", json={"emoji_hashes": [ehash]})
        assert r_bdel.status_code == 200
        assert r_bdel.json()["deleted"] == 1

        # 4. Antigravity-queue Text Learning Import full round-trip
        r_sub = client.post(
            "/api/learning/text/submit",
            json={
                "kind": "jargon",
                "mode": "queue",
                "text": "我们群里平时把突然消失叫遁了，把熬夜写代码叫修仙。",
            },
        )
        assert r_sub.status_code == 200
        job_id = r_sub.json()["job"]["job_id"]
        assert r_sub.json()["job"]["status"] == "PENDING"
        assert r_sub.json()["job"]["chunks_total"] == 1

        # Antigravity Worker claims the text_learn task and submits extracted candidates
        claimed_payload, _ = await learning.claim_tasks(grant_id="grant_worker", limit=5, task_types=["text_learn"])
        assert claimed_payload["claimed_count"] == 1
        t_id = claimed_payload["tasks"][0]["task_id"]
        assert claimed_payload["tasks"][0]["payload"]["job_id"] == job_id

        sub_res = await learning.submit_results(
            grant_id="grant_worker",
            results=[
                {
                    "task_id": t_id,
                    "candidates": [
                        {"title": "遁了", "description": "聊天中途突然消失不回消息", "evidence": "把突然消失叫遁了"},
                        {"title": "修仙", "description": "熬夜写代码不睡觉", "evidence": "熬夜写代码叫修仙"},
                    ],
                }
            ],
        )
        assert sub_res["receipts"][0]["ok"] is True

        # WebUI checks job -> READY with 2 candidates -> user imports them to global
        r_job = client.get(f"/api/learning/text/jobs/{job_id}")
        assert r_job.status_code == 200
        job_data = r_job.json()["job"]
        assert job_data["status"] == "READY"
        assert len(job_data["candidates"]) == 2

        r_imp_job = client.post(
            f"/api/learning/text/jobs/{job_id}/import",
            json={"candidates": job_data["candidates"], "is_global": True, "session_ids": []},
        )
        assert r_imp_job.status_code == 200
        assert r_imp_job.json()["imported"] == 2
        assert client.get(f"/api/learning/text/jobs/{job_id}").json()["job"]["status"] == "IMPORTED"
        assert client.get("/api/learning/jargons?classification=global_count").json()["total"] == 2
    finally:
        await emoji.close()
        db.close()
