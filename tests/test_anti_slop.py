"""Unit and end-to-end protocol tests for Dynamic Anti-Slop & Pragmatic Jump Expression."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

from sqlmodel import select

import asyncio
import json
import pytest
import time

from maibot_mcp.core.config import AntiSlopConfig, ConfigManager, ModelProviderConfig, ModelTaskConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import ChatSessionRecord, ExpressionRecord, MessageRecord
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.expression_selector import select_mmr_diverse_expressions
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.postprocess.anti_slop import (
    OutboundSlopRadar,
    SessionExpressionTracker,
    analyze_outbound_bubbles,
    classify_batch_gate,
    is_cliche_expression,
)
from maibot_mcp.onebot.models import InboundEvent, InboundFile, make_session_id
from maibot_mcp.webui.app import create_webui_app


class _StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"
        self.sent: List[Dict[str, Any]] = []
        self._seq = 0

    def status(self) -> Dict[str, Any]:
        return {"enabled": True, "ws_connected": True, "bot_qq": self.bot_qq, "bot_nickname": "echo"}

    async def send_message(
        self,
        *,
        chat_type: str,
        target_id: str,
        text: str = "",
        quote_msg_id: str = "",
        mention_user_ids: Optional[List[str]] = None,
        image_bytes: Optional[bytes] = None,
        image_url: str = "",
        is_emoji: bool = False,
    ) -> Dict[str, Any]:
        self._seq += 1
        mid = f"out_{self._seq}"
        self.sent.append({"message_id": mid, "text": text, "chat_type": chat_type, "target_id": target_id})
        return {"message_id": mid, "segments": [{"type": "text", "data": {"text": text}}]}


def _ev(
    text: str,
    *,
    chat_type: str = "private",
    target_id: str = "1000000001",
    msg_id: str = "m1",
    is_at_bot: bool = False,
    files: Optional[List[InboundFile]] = None,
) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=make_session_id(chat_type, target_id),
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name="测试会话",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id="1000000001",
        sender_name="小舟同学",
        sender_card="",
        is_self=False,
        is_at_bot=is_at_bot,
        reply_to_msg_id="",
        plain_text=text,
        pure_text=text,
        files=list(files or []),
        timestamp=now,
        received_at=now,
    )


def test_classify_batch_gate_three_states() -> None:
    # 1. PROTECTED cases
    assert classify_batch_gate([_ev("Traceback (most recent call last): KeyError")], is_group=False)[0] == "PROTECTED"
    assert classify_batch_gate([_ev("帮我画一张白发红瞳少女")], is_group=False)[0] == "PROTECTED"
    assert classify_batch_gate([_ev("不对，你刚才看错了")], is_group=True)[0] == "PROTECTED"
    assert classify_batch_gate([_ev("这两个参数到底有什么区别？")], is_group=False)[0] == "PROTECTED"
    # Unmarked Chinese questions (no '?' / '？') must also be PROTECTED when >= 6 chars
    assert (
        classify_batch_gate([_ev("那周日是让小枫带路吗，还是你准备拿地图自己走")], is_group=False)[0]
        == "PROTECTED"
    )
    assert classify_batch_gate([_ev("明天要不要一起去看看那个展")], is_group=False)[0] == "PROTECTED"
    assert classify_batch_gate([_ev("你觉得是第一张好看还是第二张")], is_group=False)[0] == "PROTECTED"
    assert (
        classify_batch_gate(
            [_ev("发个文档", files=[InboundFile(index=0, file_id="f1", file_name="spec.pdf")])],
            is_group=True,
        )[0]
        == "PROTECTED"
    )

    # 2. LIGHT cases (casual short banter / image sharing / pure question-mark meme / declarative '但是')
    assert classify_batch_gate([_ev("草，笑死")], is_group=False)[0] == "LIGHT"
    assert classify_batch_gate([_ev("看看这张随手拍")], is_group=False)[0] == "LIGHT"
    assert classify_batch_gate([_ev("这次可是轮到你来挑书哦")], is_group=False)[0] == "LIGHT"
    assert classify_batch_gate([_ev("真的假的？")], is_group=True)[0] == "LIGHT"
    assert classify_batch_gate([_ev("？？？")], is_group=False)[0] == "LIGHT"

    # 3. UNKNOWN cases (short real/unmarked question or long narrative > 120 chars)
    assert classify_batch_gate([_ev("几点发车？")], is_group=False)[0] == "UNKNOWN"
    assert classify_batch_gate([_ev("在不在")], is_group=False)[0] == "UNKNOWN"
    assert classify_batch_gate([_ev("睡了吗")], is_group=False)[0] == "UNKNOWN"
    assert classify_batch_gate([_ev("今天出门结果地铁延误了整整半小时，" * 8)], is_group=False)[0] == "UNKNOWN"


def test_outbound_slop_radar_hysteresis_and_protected_deferral() -> None:
    cfg = AntiSlopConfig(
        enabled=True,
        radar_enabled=True,
        radar_inject_enabled=True,
        window_turns=20,
        min_turns_before_inject=8,
        cooldown_turns=6,
        opener_judge_threshold=4,
    )
    radar = OutboundSlopRadar()
    sid = "qq:private:1000000001"

    # First 7 turns (< min_turns_before_inject=8): never triggers even with repeated openers
    for i in range(7):
        obs = analyze_outbound_bubbles(
            turn_key=f"t{i}",
            bubbles=["确实，这配色看着挺顺眼的"] if i < 3 else ["普通短句回应"],
            gate_class="LIGHT",
        )
        radar.record_outbound_turn(sid, obs, cfg)
        assert (
            radar.maybe_issue_turn_posture(
                session_id=sid,
                batch_id=f"b{i}",
                is_group=False,
                gate_class="LIGHT",
                cfg=cfg,
            )
            is None
        )

    # Turn 8 & 9 add two recent opener_judge hits -> total 5 >= 4 and recent6 >= 2 -> arms DETAIL_REACTION
    radar.record_outbound_turn(
        sid,
        analyze_outbound_bubbles(turn_key="t7", bubbles=["有一说一，这个光影挺自然"], gate_class="LIGHT"),
        cfg,
    )
    rec9 = radar.record_outbound_turn(
        sid,
        analyze_outbound_bubbles(turn_key="t8", bubbles=["确实，细节处理得不错"], gate_class="LIGHT"),
        cfg,
    )
    assert rec9["armed_move"] == "DETAIL_REACTION"

    # Next batch is PROTECTED -> MUST NOT inject turn_posture, and MUST preserve pending shot!
    assert (
        radar.maybe_issue_turn_posture(
            session_id=sid,
            batch_id="b_protected",
            is_group=False,
            gate_class="PROTECTED",
            cfg=cfg,
        )
        is None
    )

    # Following batch is LIGHT -> emits single-shot DETAIL_REACTION with private soft_bubble_cap=2
    posture = radar.maybe_issue_turn_posture(
        session_id=sid,
        batch_id="b_light_1",
        is_group=False,
        gate_class="LIGHT",
        cfg=cfg,
    )
    assert posture is not None
    assert posture["only_for_batch"] == "b_light_1"
    assert posture["move"] == "DETAIL_REACTION"
    assert posture["soft_bubble_cap"] == 2

    # Replay with identical batch_id is deterministic
    replay = radar.maybe_issue_turn_posture(
        session_id=sid,
        batch_id="b_light_1",
        is_group=False,
        gate_class="LIGHT",
        cfg=cfg,
    )
    assert replay is not None and replay["move"] == "DETAIL_REACTION"

    # Subsequent LIGHT batch during 6-turn cooldown gets None (0 extra dynamic tokens)
    assert (
        radar.maybe_issue_turn_posture(
            session_id=sid,
            batch_id="b_light_2",
            is_group=False,
            gate_class="LIGHT",
            cfg=cfg,
        )
        is None
    )


def test_partial_sent_and_real_question_do_not_false_trigger_tail_hook() -> None:
    # Real information-seeking question is NOT classified as agreement tail hook
    obs_real_q = analyze_outbound_bubbles(
        turn_key="rq1",
        bubbles=["你说的那个配置是在哪个文件里改的？"],
        gate_class="LIGHT",
    )
    assert obs_real_q is not None
    assert obs_real_q.real_question is True
    assert obs_real_q.tail_hook is False

    # Agreement / rhetorical tail hook IS detected when full turn completes
    obs_hook = analyze_outbound_bubbles(
        turn_key="th1",
        bubbles=["这波还原度够及格了吧"],
        gate_class="LIGHT",
    )
    assert obs_hook is not None
    assert obs_hook.tail_hook is True

    # Stale-aborted partial send does NOT count as tail_hook or triad_hit
    obs_partial = analyze_outbound_bubbles(
        turn_key="pt1",
        bubbles=["确实，这构图挺稳", "原本以为会崩", "这波够及格了吧"],
        submitted_bubbles=4,
        partial_sent=True,
        gate_class="LIGHT",
    )
    assert obs_partial is not None
    assert obs_partial.tail_hook is False
    assert obs_partial.triad_hit is False


def test_expression_cliche_quarantine_and_exposure_decay(tmp_path: Path) -> None:
    assert is_cliche_expression("夸赞画面时", "氛围感拉满") is True
    assert is_cliche_expression("感叹厉害时", "直接封神") is True
    assert is_cliche_expression("接话附和", "确实") is True
    assert is_cliche_expression("朋友深夜发夜宵图", "大半夜投毒是吧") is False

    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=None,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    try:
        # Admission filter blocks uncurated stock clichés while accepting normal expressions
        inserted = learning._upsert_expressions_sync(
            "qq:private:1000000001",
            [
                {"situation": "夸赞好图时", "style": "这波直接封神"},
                {"situation": "评价穿搭时", "style": "一整个拿捏住了"},
                {"situation": "看别人发夜宵", "style": "大半夜发这个多少有点犯规"},
            ],
        )
        assert inserted == 1
        with db.session(auto_commit=False) as s:
            rows = list(s.exec(select(ExpressionRecord)).all())
        assert [r.style for r in rows] == ["大半夜发这个多少有点犯规"]
    finally:
        db.close()

    # Exposure tracker: 3-turn skip + empty-turn progression + MMR similarity floor
    tracker = SessionExpressionTracker()
    sid = "qq:private:1000000001"
    tracker.record_turn(sid, [10], turn_key="b1")
    skip1, counts1 = tracker.get_penalties(sid)
    assert 10 in skip1 and counts1[10] == 1

    # 3 empty turns advance the 3-turn recent-skip window so id=10 is eligible again (with exposure count=1)
    tracker.record_turn(sid, [], turn_key="b2")
    tracker.record_turn(sid, [], turn_key="b3")
    tracker.record_turn(sid, [], turn_key="b4")
    skip4, counts4 = tracker.get_penalties(sid)
    assert 10 not in skip4
    assert counts4[10] == 1

    # MMR enforces min_similarity=0.32 and penalizes over-exposed item 10 in favor of fresh item 11
    candidates = [
        ({"id": 10, "situation": "夜宵A", "style": "风格A"}, [1.0, 0.0]),
        ({"id": 11, "situation": "夜宵B", "style": "风格B"}, [0.96, 0.28]),
        ({"id": 12, "situation": "无关话题", "style": "风格C"}, [0.0, 1.0]),
    ]
    ranked = select_mmr_diverse_expressions(
        [1.0, 0.0],
        candidates,
        limit=4,
        min_similarity=0.32,
        exposure_counts={10: 5},
    )
    assert [r["id"] for r in ranked] == [11, 10]  # 12 dropped by min_similarity=0.32; 11 beats over-exposed 10


@pytest.mark.asyncio
async def test_e2e_protocol_warmup_injection_suppression_and_clear_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.post_process.typing_speed = 0.0
    cfg.learning.use_vector_expression = True
    cfg.models.providers = [
        ModelProviderConfig(name="local", base_url="http://127.0.0.1:9/v1", api_key="k", timeout_seconds=5.0)
    ]
    cfg.models.embedding = ModelTaskConfig(provider="local", model="emb")
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    llm = OpenAICompatClient(cm)
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="priv", focus_group_id="default")

    sid = "qq:private:1000000001"
    now = time.time() - 600.0
    # Seed 9 historical turns in SQLite where 5 turns had triad/tail-hook/opener patterns
    with db.session() as s:
        s.add(
            ChatSessionRecord(
                session_id=sid,
                platform="qq",
                chat_type="private",
                target_id="1000000001",
                display_name="小舟同学的私聊",
                last_active_at=now,
            )
        )
        for i in range(9):
            t_base = now + i * 40.0
            s.add(
                MessageRecord(
                    session_id=sid,
                    platform_msg_id=f"u_hist_{i}",
                    sender_id="1000000001",
                    sender_name="小舟同学",
                    is_self=False,
                    plain_text="看看这张随手拍",
                    timestamp=t_base,
                    received_at=t_base,
                )
            )
            if i >= 4:
                bubbles = [
                    "确实，这构图看着挺舒服",
                    "原本以为逆光会糊成一团",
                    "这波随手拍够及格了吧",
                ]
            else:
                bubbles = ["光线挺柔和的"]
            for b_idx, b_txt in enumerate(bubbles):
                s.add(
                    MessageRecord(
                        session_id=sid,
                        platform_msg_id=f"b_hist_{i}_{b_idx}",
                        sender_id="3000000001",
                        sender_name="echo",
                        is_self=True,
                        plain_text=b_txt,
                        timestamp=t_base + 2.0 + b_idx,
                        received_at=t_base + 2.0 + b_idx,
                    )
                )
        # Seed 1 normal expression + 1 uncurated cliché + 1 user-curated expression
        s.add(
            ExpressionRecord(
                session_id=sid,
                situation="闲聊分享日常照片",
                style="随手一拍还挺有生活气息",
                count=2.0,
            )
        )
        s.add(
            ExpressionRecord(
                session_id=sid,
                situation="闲聊分享日常照片",
                style="这波直接封神",
                count=5.0,
                checked=False,
                modified_by="",
            )
        )
        s.add(
            ExpressionRecord(
                session_id=sid,
                situation="闲聊分享日常照片",
                style="一眼看过去重点全在角落猫猫身上",
                count=2.0,
                checked=True,
                modified_by="user",
            )
        )

    async def _fake_embed(_task: str, texts: List[str]) -> List[List[float]]:
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_fake_embed))

    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        llm_client=llm,
    )
    mcp_srv = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    _app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_srv,
    )
    try:
        warmed = proto.warmup_recent_sessions_sync()
        assert warmed == 9
        st = proto.anti_slop_status()
        assert st["enabled"] is True
        assert st["sessions"][sid]["window_turns"] == 9
        assert st["sessions"][sid]["triad_hits"] == 5

        # 1) First live message is PROTECTED ("怎么调这个报错？") -> NO turn_posture and NO expression_candidates!
        await fm.ingest_event(_ev("这个报错怎么排查？", msg_id="live_1"))
        w_prot = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"timeout_seconds": 2.0},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        s_prot = w_prot["sessions"][0]
        assert "turn_posture" not in s_prot
        assert "expression_candidates" not in s_prot
        assert "turn_posture_rule" in w_prot["chat_prompt"]["post_process"]

        await proto.call_tool(
            grant=grant,
            name="execute_reply",
            arguments={
                "batch_id": w_prot["batch_id"],
                "session_id": sid,
                "text": "先看报错栈最后一行定位模块。",
                "wait_after_send": False,
            },
            cancel_event=asyncio.Event(),
        )

        # 2) Next live message is LIGHT ("笑死") -> historical slop fires LAND_ON_POINT, suppressing expression_candidates!
        await fm.ingest_event(_ev("笑死", msg_id="live_2"))
        w_light1 = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"timeout_seconds": 2.0, "known_prompt_version": "skip"},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        s_light1 = w_light1["sessions"][0]
        assert s_light1["turn_posture"]["only_for_batch"] == w_light1["batch_id"]
        assert s_light1["turn_posture"]["move"] == "LAND_ON_POINT"
        assert s_light1["turn_posture"]["soft_bubble_cap"] == 2
        assert "expression_candidates" not in s_light1

        await proto.call_tool(
            grant=grant,
            name="execute_reply",
            arguments={
                "batch_id": w_light1["batch_id"],
                "session_id": sid,
                "text": "角落那只猫眼神太怨念了",
                "wait_after_send": False,
            },
            cancel_event=asyncio.Event(),
        )

        # 3) Next LIGHT message is in cooldown -> 0 turn_posture tokens, and expression_candidates recalls clean/curated only (no cliché!)
        await fm.ingest_event(_ev("今天天气真好", msg_id="live_3"))
        w_light2 = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"timeout_seconds": 2.0, "known_prompt_version": "skip"},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        s_light2 = w_light2["sessions"][0]
        assert "turn_posture" not in s_light2
        exprs = s_light2.get("expression_candidates") or []
        assert len(exprs) == 2
        assert all("直接封神" not in e for e in exprs)

        # 4) /clear resets both radar and expression exposure state for the session
        proto.on_session_cleared(sid)
        assert sid not in proto.anti_slop_status()["sessions"]
    finally:
        await llm.close()
        await fm.stop_all()
        db.close()


def test_radar_catches_first_bubble_shiba_defensive_snark_and_gang_contrast() -> None:
    # 1. Bubble-0 rhetorical '……是吧' (including trailing punctuation) is caught even when followed by another bubble
    obs_b0 = analyze_outbound_bubbles(
        turn_key="shiba_b0",
        bubbles=["得寸进尺是吧", "已经多给你一块饼干啦"],
        gate_class="LIGHT",
    )
    assert obs_b0 is not None and obs_b0.tail_hook is True

    obs_ellip = analyze_outbound_bubbles(
        turn_key="shiba_ellip",
        bubbles=["你还想多拿一份奖品是吧……", "行了先去泡会儿"],
        gate_class="LIGHT",
    )
    assert obs_ellip is not None and obs_ellip.tail_hook is True

    # Non-accusatory '不是吧？' and bare '是吧' do NOT false-trigger tail_hook
    obs_neg = analyze_outbound_bubbles(turn_key="not_shiba", bubbles=["不是吧？", "真假的"], gate_class="LIGHT")
    assert obs_neg is not None and obs_neg.tail_hook is False
    obs_bare = analyze_outbound_bubbles(turn_key="bare_shiba", bubbles=["是吧"], gate_class="LIGHT")
    assert obs_bare is not None and obs_bare.tail_hook is False

    # 2. Defensive snark ('少…' imperatives, '搁这', '往脸上贴金', '算盘珠') vs benign quantity uses of '少'
    for idx, bubbles in enumerate(
        [
            ["谁说你拿第一了", "少给自己脸上贴金"],
            ["少搁这拉长音"],
            ["又想偷偷改分数了吧", "少拿我当枪使"],
            ["算盘珠都拨到门外了"],
        ]
    ):
        obs_s = analyze_outbound_bubbles(turn_key=f"snark_{idx}", bubbles=bubbles, gate_class="LIGHT")
        assert obs_s is not None and "defensive_snark" in obs_s.frame_keys

    for idx, txt in enumerate(
        [
            "新书的封面少了一张透明护封",
            "以后少走弯路就能早点到家",
            "早点睡少熬夜",
            "总共多少钱来着",
        ]
    ):
        obs_ok = analyze_outbound_bubbles(turn_key=f"benign_shao_{idx}", bubbles=[txt], gate_class="LIGHT")
        assert obs_ok is not None and "defensive_snark" not in obs_ok.frame_keys

    # 3. Opener with leading @mention + '草，' and 'gang_contrast' frame
    obs_op = analyze_outbound_bubbles(
        turn_key="op_at",
        bubbles=["@小舟同学 草，刚说完今天有太阳就开始下雨了"],
        gate_class="LIGHT",
    )
    assert obs_op is not None
    assert obs_op.opener_judge is True
    assert "gang_contrast" in obs_op.frame_keys

    # 4. Radar arms PLAIN_DIRECT when defensive_snark repeats in window
    cfg = AntiSlopConfig(
        enabled=True,
        radar_enabled=True,
        radar_inject_enabled=True,
        window_turns=20,
        min_turns_before_inject=8,
        cooldown_turns=6,
        intensifier_frame_threshold=4,
    )
    radar = OutboundSlopRadar()
    sid = "qq:group:2000000001"
    for i in range(6):
        txt = "少搁这激将" if i == 0 else f"普通短句{i}"
        radar.record_outbound_turn(sid, analyze_outbound_bubbles(turn_key=f"p{i}", bubbles=[txt], gate_class="LIGHT"), cfg)
    radar.record_outbound_turn(sid, analyze_outbound_bubbles(turn_key="p6", bubbles=["少拿我当枪使"], gate_class="LIGHT"), cfg)
    rec8 = radar.record_outbound_turn(
        sid,
        analyze_outbound_bubbles(turn_key="p7", bubbles=["少往自己脸上贴金"], gate_class="LIGHT"),
        cfg,
    )
    assert rec8["newly_armed"] is True
    assert rec8["armed_move"] == "PLAIN_DIRECT"
    assert rec8["armed_family"] == "defensive_snark"
    assert radar.snapshot_status(cfg)["sessions"][sid]["snark_hits"] == 3
