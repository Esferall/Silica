"""End-to-end tests for Milestone 5: Read-only full MaiBot memory & learning data migration."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import List
from unittest.mock import AsyncMock

from PIL import Image

import httpx
import json
import pytest
import sqlite3

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.data_migrator import MigrationOptions, inspect_maibot_source, migrate_from_maibot_sync
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.a_memorix.core.image.fingerprints import build_image_embedding_fingerprint
from maibot_mcp.memory.host_ports import EmbeddingServiceClient, bind_host_ports, config_manager as port_cm, unbind_host_ports
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.webui.app import create_webui_app


def _make_png(rgb: tuple[int, int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (32, 32), rgb).save(buf, format="PNG")
    return buf.getvalue()


def _build_synthetic_maibot_source(src_root: Path, *, amem_src_dir: Path) -> None:
    """Create a realistic synthetic MaiBot data directory (WAL-enabled SQLite + emojis + vectors)."""
    data_dir = src_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Copy prepared real A_Memorix directory into source
    import shutil

    shutil.copytree(amem_src_dir, data_dir / "a-memorix")

    # Write active vector space metadata (simulating MaiBot 4096-dim SiliconFlow space)
    space_dir = data_dir / "a-memorix" / "vectors" / "spaces" / "testspace4096"
    space_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "a-memorix" / "vectors" / "active.json").write_text(
        json.dumps({"space_id": "testspace4096"}), encoding="utf-8"
    )
    (space_dir / "space.json").write_text(
        json.dumps(
            {
                "space_id": "testspace4096",
                "embedding_fingerprint": {
                    "model": "Qwen/Qwen3-Embedding-8B",
                    "model_identifier": "Qwen/Qwen3-Embedding-8B",
                    "provider": "SiliconFlow",
                    "base_url": "https://api.siliconflow.cn/v1",
                    "dimension": 16,
                    "dimension_request_mode": "explicit",
                },
            }
        ),
        encoding="utf-8",
    )

    # Create MaiBot.db in WAL mode with legacy MD5 hashes
    old_group_sid = "aa75873d5778db9ca48046f6451442fb"
    old_priv_sid = "f6fcf2d5d6c2764e292968f0d64b7530"
    old_pid = "74a34a83e1f3523c31d5a503063cd7f6"

    emoji_dir = data_dir / "emoji"
    emoji_dir.mkdir(parents=True, exist_ok=True)
    emoji_bytes = _make_png((240, 120, 80))
    emoji_hash = sha256(emoji_bytes).hexdigest()
    (emoji_dir / f"{emoji_hash}.png").write_bytes(emoji_bytes)

    db_path = data_dir / "MaiBot.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE chat_sessions (
            id INTEGER PRIMARY KEY,
            session_id TEXT,
            created_timestamp TEXT,
            last_active_timestamp TEXT,
            user_id TEXT,
            user_nickname TEXT,
            user_cardname TEXT,
            group_id TEXT,
            group_name TEXT,
            platform TEXT,
            account_id TEXT,
            scope TEXT
        );
        CREATE TABLE person_info (
            id INTEGER PRIMARY KEY,
            is_known INTEGER,
            person_id TEXT,
            person_name TEXT,
            name_reason TEXT,
            platform TEXT,
            user_id TEXT,
            user_nickname TEXT,
            group_cardname TEXT,
            memory_points TEXT,
            know_counts INTEGER,
            first_known_time TEXT,
            last_known_time TEXT
        );
        CREATE TABLE expressions (
            id INTEGER PRIMARY KEY,
            situation TEXT,
            style TEXT,
            content_list TEXT,
            count REAL,
            last_active_time TEXT,
            create_time TEXT,
            session_id TEXT,
            checked INTEGER,
            modified_by TEXT
        );
        CREATE TABLE jargons (
            id INTEGER PRIMARY KEY,
            content TEXT,
            evidence_messages TEXT,
            meaning TEXT,
            session_id_dict TEXT,
            count INTEGER,
            is_jargon INTEGER,
            is_complete INTEGER,
            is_global INTEGER,
            last_inference_count INTEGER,
            created_by TEXT,
            created_timestamp TEXT,
            updated_timestamp TEXT
        );
        CREATE TABLE images (
            id INTEGER PRIMARY KEY,
            image_hash TEXT,
            description TEXT,
            full_path TEXT,
            image_type TEXT,
            query_count INTEGER,
            is_registered INTEGER,
            is_banned INTEGER,
            no_file_flag INTEGER,
            record_time TEXT,
            register_time TEXT,
            last_used_time TEXT,
            vlm_processed INTEGER
        );
        CREATE TABLE sharing_groups (
            id TEXT PRIMARY KEY,
            name TEXT,
            color TEXT,
            note TEXT,
            enabled INTEGER,
            revision INTEGER,
            created_at REAL,
            updated_at REAL
        );
        CREATE TABLE sharing_group_rules (
            id TEXT PRIMARY KEY,
            group_id TEXT,
            platform TEXT,
            item_id TEXT,
            rule_type TEXT
        );
        CREATE TABLE sharing_group_capabilities (
            group_id TEXT,
            capability TEXT,
            enabled INTEGER
        );
        """
    )
    conn.execute(
        "INSERT INTO chat_sessions VALUES (1, ?, '2026-10-23 21:38:33', '2026-11-22 22:00:00', NULL, NULL, NULL, '2000000001', '观星社（周末组）', 'qq', '3000000001', 'maibot')",
        (old_group_sid,),
    )
    conn.execute(
        "INSERT INTO chat_sessions VALUES (2, ?, '2026-10-24 00:34:14', '2026-11-22 21:24:55', '1000000001', '小舟同学', NULL, NULL, NULL, 'qq', '3000000001', 'maibot')",
        (old_priv_sid,),
    )
    conn.execute(
        "INSERT INTO person_info VALUES (1, 1, ?, '小舟同学', 'nick', 'qq', '1000000001', '小舟同学', ?, '[]', 5, '2026-10-24 00:34:14', '2026-11-22 21:00:00')",
        (old_pid, json.dumps([{"group_id": "2000000001", "group_cardname": "小帆老板"}], ensure_ascii=False)),
    )
    conn.execute(
        "INSERT INTO expressions VALUES (1, '群友起哄时', '复读接龙', '[]', 3, '2026-11-18 01:32:26', '2026-10-23 21:41:38', ?, 1, 'user')",
        (old_group_sid,),
    )
    conn.execute(
        "INSERT INTO jargons VALUES (1, '哈基米', '[]', '对 Gemini AI 的戏称', ?, 12, 1, 1, 0, 10, 'AI', '2026-10-23 21:42:49', '2026-11-17 01:18:48')",
        (json.dumps({old_group_sid: 10, old_priv_sid: 2}),),
    )
    conn.execute(
        "INSERT INTO images VALUES (1, ?, '开心,大笑', ?, 'EMOJI', 4, 1, 0, 0, '2026-10-24 03:06:41', '2026-10-24 03:54:43', '2026-11-15 15:58:11', 1)",
        (emoji_hash, f"data/emoji/{emoji_hash}.png"),
    )
    conn.execute("INSERT INTO sharing_groups VALUES ('sg-mem-1', '记忆相通 1', '#B97132', '同步记忆', 1, 1, 1700000000, 1700000000)")
    conn.execute("INSERT INTO sharing_group_rules VALUES ('r1', 'sg-mem-1', 'qq', '2000000001', 'group')")
    conn.execute("INSERT INTO sharing_group_rules VALUES ('r2', 'sg-mem-1', 'qq', '1000000001', 'private')")
    conn.execute("INSERT INTO sharing_group_rules VALUES ('r3', 'sg-mem-1', '*', '*', 'all')")
    conn.execute("INSERT INTO sharing_group_capabilities VALUES ('sg-mem-1', 'memory', 1)")
    conn.executescript(
        """
        CREATE TABLE mai_messages (
            id INTEGER PRIMARY KEY,
            message_id TEXT,
            timestamp TEXT,
            received_at TEXT,
            platform TEXT,
            account_id TEXT,
            scope TEXT,
            user_id TEXT,
            user_nickname TEXT,
            user_cardname TEXT,
            group_id TEXT,
            group_name TEXT,
            is_mentioned INTEGER,
            is_at INTEGER,
            session_id TEXT,
            reply_to TEXT,
            is_emoji INTEGER,
            is_picture INTEGER,
            is_command INTEGER,
            is_notify INTEGER,
            raw_content TEXT,
            processed_plain_text TEXT,
            additional_config TEXT,
            reply_frequency REAL
        );
        CREATE TABLE file_assets (
            file_ref TEXT PRIMARY KEY,
            name TEXT,
            mime_type TEXT,
            size INTEGER,
            sha256 TEXT,
            created_at REAL
        );
        CREATE TABLE file_bindings (
            id INTEGER PRIMARY KEY,
            file_ref TEXT,
            session_id TEXT,
            message_id TEXT,
            created_at REAL
        );
        """
    )
    conn.execute(
        "INSERT INTO mai_messages VALUES (1, 'msg_101', '2026-11-22 20:00:00', '2026-11-22 20:00:01', 'qq', '3000000001', 'maibot', '1000000001', '小舟同学', NULL, NULL, NULL, 0, 0, ?, NULL, 0, 0, 0, 0, '', '晚上好呀', '{}', 0.0)",
        (old_priv_sid,),
    )
    conn.execute(
        "INSERT INTO mai_messages VALUES (2, 'msg_102', '2026-11-22 20:00:05', '2026-11-22 20:00:05', 'qq', '3000000001', 'maibot', '3000000001', 'echo', NULL, NULL, NULL, 0, 0, ?, 'msg_101', 0, 0, 0, 0, '', '晚上好！刚忙完吗？', '{}', 0.0)",
        (old_priv_sid,),
    )
    file_bytes = b"chapter 1 sample text"
    file_sha = sha256(file_bytes).hexdigest()
    (data_dir / "files").mkdir(parents=True, exist_ok=True)
    (data_dir / "files" / "fref_001.blob").write_bytes(file_bytes)
    conn.execute("INSERT INTO file_assets VALUES ('fref_001', '设定集.txt', 'text/plain', ?, ?, 1700000100.0)", (len(file_bytes), file_sha))
    conn.execute("INSERT INTO file_bindings VALUES (1, 'fref_001', ?, 'msg_101', 1700000100.0)", (old_priv_sid,))
    conn.commit()
    conn.close()

    # Create bot_config.toml
    (src_root / "config").mkdir(parents=True, exist_ok=True)
    (src_root / "config" / "bot_config.toml").write_text(
        '[bot]\nnickname = "echo"\nalias_names = ["bot"]\n[personality]\npersonality = "由小舟同学部署的群友"\n',
        encoding="utf-8",
    )
    # Create emoji_semantic_index.sqlite3 with tags & precomputed 16-dim vector
    ec = sqlite3.connect(str(data_dir / "emoji_semantic_index.sqlite3"))
    ec.executescript(
        """
        CREATE TABLE emoji_tags (image_hash TEXT PRIMARY KEY, tags TEXT);
        CREATE TABLE vectors (config TEXT, description TEXT, space TEXT, vector TEXT);
        """
    )
    ec.execute(
        "INSERT INTO emoji_tags VALUES (?, ?)",
        (emoji_hash, json.dumps({"emotion_tags": ["开心", "大笑"], "content_tags": ["猫咪", "笑脸"]}, ensure_ascii=False)),
    )
    ec.execute(
        "INSERT INTO vectors VALUES ('cfg', '开心、大笑', 'sp', ?)",
        (json.dumps([0.25] * 16),),
    )
    ec.commit()
    ec.close()


@pytest.mark.asyncio
async def test_fingerprint_alignment_matches_maibot_siliconflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify host_ports produces bit-identical text and image fingerprints to MaiBot SiliconFlow spaces."""
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "models": {
                "providers": [{"name": "SiliconFlow", "base_url": "https://api.siliconflow.cn/v1", "api_key": "sk-x"}],
                "embedding": {"provider": "SiliconFlow", "model": "Qwen/Qwen3-Embedding-8B", "dimension": 0},
                "image_embedding": {"provider": "SiliconFlow", "model": "Qwen/Qwen3-VL-Embedding-8B", "dimension": 0},
            },
            "memory": {
                "embedding_dimension": 4096,
                "embedding_dimension_request_mode": "explicit",
            },
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    llm = OpenAICompatClient(cm)
    monkeypatch.setattr(llm, "create_image_embedding", AsyncMock(return_value=[0.01] * 4096))
    bind_host_ports(config_manager=cm, db=db, llm_client=llm)
    try:
        mcfg = port_cm.get_model_config()
        assert mcfg.model_task_config.embedding.model_list == ["Qwen/Qwen3-Embedding-8B"]
        emb_info = mcfg.models_dict["Qwen/Qwen3-Embedding-8B"]
        assert emb_info.name == "Qwen/Qwen3-Embedding-8B"
        assert emb_info.api_provider == "SiliconFlow"

        img_client = EmbeddingServiceClient()
        res = await img_client.embed_image(b"fake-img", mime_type="image/png")
        assert res.request_protocol_hash == "0566db713b7638db93dd6313ccc1928e2e2e87cfd1103320ccbdd5a6fd01b412"
        fp = build_image_embedding_fingerprint(
            model=res.model_identifier,
            provider=res.api_provider,
            request_protocol_hash=res.request_protocol_hash,
            dimension=4096,
            preprocess_version="identity_v1",
        )
        assert fp["hash"] == "sha256:167c2fa8ef639374cada14365c8482c7c6747aca1171df09411448e21588d79c"
    finally:
        unbind_host_ports()
        db.close()


@pytest.mark.asyncio
async def test_milestone5_full_migration_end_to_end_and_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Seed a real A_Memorix v26 database in a temporary staging root using legacy MD5 IDs
    seed_root = tmp_path / "seed_runtime"
    seed_cm = ConfigManager(seed_root)
    await seed_cm.update(
        {
            "models": {
                "providers": [{"name": "SiliconFlow", "base_url": "https://api.siliconflow.cn/v1", "api_key": "k"}],
                "embedding": {"provider": "SiliconFlow", "model": "Qwen/Qwen3-Embedding-8B", "dimension": 16},
            },
            "memory": {
                "enabled": True,
                "llm_executor": "agent",
                "embedding_dimension": 16,
                "sparse_only_when_no_embedding": True,
            },
        }
    )
    seed_db = DatabaseManager(seed_root / "data" / "app.sqlite3")
    seed_fm = FocusManager(seed_cm, seed_db)
    seed_llm = OpenAICompatClient(seed_cm)

    async def _fake_emb(_task: str, texts: List[str]) -> List[List[float]]:
        out: List[List[float]] = []
        for t in texts:
            vec = [0.0] * 16
            for ch in t:
                vec[ord(ch) % 16] += 1.0
            norm = sum(v * v for v in vec) ** 0.5 or 1.0
            out.append([v / norm for v in vec])
        return out

    monkeypatch.setattr(seed_llm, "create_embeddings", AsyncMock(side_effect=_fake_emb))
    seed_img = ImagePipeline(seed_cm, cache_dir=seed_root / "data" / "media_cache")
    seed_mem = MemoryService(
        config_manager=seed_cm,
        db=seed_db,
        llm_client=seed_llm,
        focus_manager=seed_fm,
        image_pipeline=seed_img,
    )
    await seed_mem.start()
    try:
        old_group_sid = "aa75873d5778db9ca48046f6451442fb"
        old_pid = "74a34a83e1f3523c31d5a503063cd7f6"
        assert seed_mem.kernel is not None
        await seed_mem.ingest_summary(
            session_id=old_group_sid,
            text="群2000000001讨论手冲咖啡豆烘焙工艺。",
            participants=["小舟同学"],
        )
        res_fc = await seed_mem.kernel.memory_fact_admin(
            action="create",
            scope_type="person",
            scope_id=old_pid,
            fact_key="hobby",
            value_text="小舟同学热爱手冲浅烘咖啡。",
            authority="manual",
        )
        assert res_fc.get("success") is True, res_fc
        await seed_mem.kernel.memory_profile_admin(
            action="set_override",
            person_id=old_pid,
            override_text=f"# 人物画像\n人物ID: {old_pid}\n热爱咖啡与游戏",
            updated_by="seed",
        )
    finally:
        await seed_mem.stop()
        await seed_img.close()
        seed_db.close()

    # Build full synthetic MaiBot source tree
    src_maibot = tmp_path / "src_maibot"
    _build_synthetic_maibot_source(src_maibot, amem_src_dir=seed_root / "data" / "a-memorix")

    _verify_readonly_inspection(src_maibot)

    # 2. Boot target Silica runtime and execute migration via WebUI API
    tgt_root = tmp_path / "tgt_mcp"
    cm = ConfigManager(tgt_root)
    await cm.update(
        {
            "models": {
                "providers": [{"name": "SiliconFlow", "base_url": "https://api.siliconflow.cn/v1", "api_key": "k"}],
                "embedding": {"provider": "SiliconFlow", "model": "Qwen/Qwen3-Embedding-8B", "dimension": 0},
            },
            "memory": {
                "enabled": True,
                "llm_executor": "agent",
                "embedding_dimension": 1024,
                "sparse_only_when_no_embedding": True,
            },
        }
    )
    db = DatabaseManager(tgt_root / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_fake_emb))
    sl = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, cache_dir=tgt_root / "data" / "media_cache")
    mem = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=sl,
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=emoji_mgr,
        llm_client=llm,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=sl,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        memory_service=mem,
        llm_client=llm,
        emoji_manager=emoji_mgr,
    )
    await mem.start()
    try:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 18780))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:18780",
            headers={"Authorization": f"Bearer {app.state.webui_auth.token}"},
        ) as client:
            # Preview inspect
            r_insp = await client.post("/api/migration/maibot/inspect", json={"source_root": str(src_maibot)})
            assert r_insp.status_code == 200
            insp = r_insp.json()
            assert insp["has_a_memorix"] is True
            assert insp["maibot_db_counts"]["expressions"] == 1
            assert insp["maibot_db_counts"]["jargons"] == 1
            assert insp["maibot_db_counts"]["emojis_total"] == 1
            assert insp["active_vector_space"]["dimension"] == 16

            # Execute full migration (automatically stops & restarts memory_service!)
            r_exec = await client.post("/api/migration/maibot/execute", json={"source_root": str(src_maibot)})
            assert r_exec.status_code == 200, r_exec.text
            rep = r_exec.json()
            assert rep["ok"] is True
            assert rep["sessions_migrated"] == 2
            assert rep["persons_migrated"] >= 1
            assert rep["messages_added"] == 2
            assert rep["expressions_added"] == 1
            assert rep["jargons_added"] == 1
            assert rep["emojis_upserted"] == 1
            assert rep["emoji_files_copied"] == 1
            assert rep["emoji_vectors_indexed"] == 1
            assert rep["sharing_groups_merged"] == 1
            assert rep["chat_files_upserted"] == 1
            assert rep["chat_file_blobs_copied"] == 1
            assert cm.config.personality.nickname == "echo"
            assert rep["a_memorix_files_copied"] >= 1
            assert rep["config_updates"].get("memory.embedding_dimension") == 16
            assert rep["memory_status"]["state"] == "ready"

            # Verify remapped chat_id & person_id work directly in Memory Admin & WebUI!
            r_recs = await client.get("/api/memory/records/search?record_type=paragraph&chat_id=qq:group:2000000001")
            assert r_recs.status_code == 200
            items = r_recs.json()["items"]
            assert len(items) >= 1
            assert items[0]["chat_name"] == "观星社（周末组）"
            assert "手冲咖啡豆" in items[0]["content"]

            r_facts = await client.get("/api/memory/facts?scope_type=person&scope_id=qq:1000000001")
            assert r_facts.status_code == 200
            assert any("手冲浅烘咖啡" in str(c.get("value_text", "")) for c in r_facts.json().get("items", []))

            r_ev = await client.get("/api/memory/profiles/qq:1000000001/evidence")
            assert r_ev.status_code == 200
            assert r_ev.json()["has_manual_override"] is True
            assert "qq:1000000001" in r_ev.json()["manual_override_text"]

            # Verify Emoji FAISS index was loaded from migrated vectors
            assert emoji_mgr._index is not None and emoji_mgr._index.ntotal == 1

            # Verify idempotency when re-running learning/emoji/sharing migration
            rep2 = migrate_from_maibot_sync(
                source_root=src_maibot,
                config_manager=cm,
                db=db,
                options=MigrationOptions(
                    include_a_memorix=False,
                    include_learning=True,
                    include_emojis=True,
                    include_sharing_groups=True,
                ),
            )
            assert rep2.messages_added == 0 and rep2.messages_skipped == 2
            assert rep2.expressions_added == 0 and rep2.expressions_skipped == 1
            assert rep2.jargons_added == 0 and rep2.jargons_skipped == 1
            assert rep2.sharing_groups_merged == 0
    finally:
        await mem.stop()
        await emoji_mgr.close()
        await img_pipe.close()
        await fm.stop_all()
        db.close()


def _verify_readonly_inspection(real_root: Path) -> None:
    before = {p.relative_to(real_root): p.read_bytes() for p in real_root.rglob("*") if p.is_file()}
    info = inspect_maibot_source(real_root)
    assert before == {p.relative_to(real_root): p.read_bytes() for p in real_root.rglob("*") if p.is_file()}
    assert info["ok"] is True
    assert info["has_a_memorix"] is True
    assert info["a_memorix_counts"]["paragraphs"] > 0
    assert info["session_mapping_count"] > 0
    assert info["person_mapping_count"] > 0
