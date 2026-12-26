"""Deterministic TTS emotion/scene routing matrix, sticky session state machine, and intra-bucket clip selector."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from uuid import uuid4

import json
import os
import re
import threading
import time

from maibot_mcp.core.logging import get_logger
from maibot_mcp.onebot.models import parse_session_id

logger = get_logger("media.tts_router")

TTS_TONES: Tuple[str, ...] = (
    "tease",
    "sulk",
    "pout",
    "coax",
    "laugh",
    "cheer",
    "scold",
    "worry",
    "apologize",
    "sad",
    "plead",
    "cry",
    "shy",
    "affection",
    "comfort",
    "care",
    "ask",
    "explain",
    "sleepy",
    "lull",
    "plain",
)
TTS_TONE_SET = frozenset(TTS_TONES)

TTS_INTENSITIES: Tuple[str, ...] = ("soft", "normal", "strong")
TTS_INTENSITY_SET = frozenset(TTS_INTENSITIES)

TTS_SCENES: Tuple[str, ...] = ("daily", "bedtime", "intimate")
TTS_SCENE_SET = frozenset(TTS_SCENES)

TTS_HEATS: Tuple[str, ...] = ("L0", "L1", "L2", "L3", "L4")
HEAT_TO_INT: Dict[str, int] = {h: i for i, h in enumerate(TTS_HEATS)}
INT_TO_HEAT: Dict[int, str] = {i: h for i, h in enumerate(TTS_HEATS)}

SESSION_MODES: Tuple[str, ...] = ("auto", "lock_scene", "lock_bucket", "lock_ref")
SESSION_MODE_SET = frozenset(SESSION_MODES)

BEDTIME_IDLE_SECONDS = 90.0 * 60.0
INTIMATE_IDLE_SECONDS = 20.0 * 60.0
_MAX_RECENT_TRACES = 30
_RECENT_REFS_WINDOW = 2
_SPOKEN_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ffA-Za-z0-9]")

HEAT_BUCKETS: Dict[int, str] = {
    0: "intimate_L0_clean_whisper",
    1: "intimate_L1_soft_plea",
    2: "intimate_L2_breath_light",
    3: "intimate_L3_breath_medheavy",
    4: "intimate_L4_breath_climax",
}

BUCKET_BREATH_LEVEL: Dict[str, int] = {
    "intimate_L1_soft_plea": 1,
    "intimate_L2_breath_light": 2,
    "intimate_L3_breath_medheavy": 3,
    "intimate_L4_breath_climax": 4,
}

SCENE_LABELS: Dict[str, str] = {
    "daily": "日常对话",
    "bedtime": "睡前轻语",
    "intimate": "亲密氛围",
}

MACRO_GROUP_ORDER: Tuple[str, ...] = (
    "日常对话",
    "轻快玩闹",
    "锋芒冲突",
    "睡前轻语",
    "脆弱哭腔",
    "亲密梯度",
)


class TtsRoutingError(ValueError):
    """Explicit routing or parameter validation error (fail-loudly, no silent fallback)."""

    def __init__(self, message: str, *, error_type: str = "invalid_routing", status_code: int = 400) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.status_code = status_code


@dataclass
class RefEntry:
    id: str
    bucket: str
    macro_group: str
    emotion: str
    breath_level: int
    contour: str
    duration: float
    priority: int
    energy: str = "mid"
    zh_note: str = ""
    infer_overrides: Dict[str, Any] = field(default_factory=dict)


@dataclass
class VoiceCatalog:
    id: str
    display_name: str
    version: str
    catalog_mode: str
    default_ref: str
    refs: Dict[str, RefEntry]
    buckets: Dict[str, List[RefEntry]]


@dataclass
class SessionRoutingPolicy:
    mode: str = "auto"
    locked_scene: str = ""
    locked_bucket: str = ""
    locked_ref_id: str = ""
    lock_expires_at: Optional[float] = None
    max_heat: str = "L1"
    allow_L4: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "locked_scene": self.locked_scene,
            "locked_bucket": self.locked_bucket,
            "locked_ref_id": self.locked_ref_id,
            "lock_expires_at": self.lock_expires_at,
            "max_heat": self.max_heat,
            "allow_L4": self.allow_L4,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "SessionRoutingPolicy":
        mode = str(raw.get("mode") or "auto").strip()
        if mode not in SESSION_MODE_SET:
            mode = "auto"
        locked_scene = str(raw.get("locked_scene") or "").strip()
        if locked_scene not in TTS_SCENE_SET:
            locked_scene = ""
        max_heat = str(raw.get("max_heat") or "L1").strip().upper()
        if max_heat not in HEAT_TO_INT:
            max_heat = "L1"
        raw_exp = raw.get("lock_expires_at")
        lock_expires_at = float(raw_exp) if isinstance(raw_exp, (int, float)) else None
        return cls(
            mode=mode,
            locked_scene=locked_scene,
            locked_bucket=str(raw.get("locked_bucket") or "").strip(),
            locked_ref_id=str(raw.get("locked_ref_id") or "").strip(),
            lock_expires_at=lock_expires_at,
            max_heat=max_heat,
            allow_L4=bool(raw.get("allow_L4", False)),
        )


@dataclass
class SessionRoutingRuntime:
    sticky_scene: str = "daily"
    prev_scene: str = "daily"
    sticky_updated_at: float = 0.0
    current_heat: int = 0
    recent_refs: Dict[str, List[str]] = field(default_factory=dict)
    tone_counts: Dict[str, int] = field(default_factory=dict)

    def clone(self) -> "SessionRoutingRuntime":
        return SessionRoutingRuntime(
            sticky_scene=self.sticky_scene,
            prev_scene=self.prev_scene,
            sticky_updated_at=self.sticky_updated_at,
            current_heat=self.current_heat,
            recent_refs={k: list(v) for k, v in self.recent_refs.items()},
            tone_counts=dict(self.tone_counts),
        )


def advance_routing_runtime(
    base: SessionRoutingRuntime,
    decision: "RoutingDecision",
    *,
    actual_ref_id: str = "",
) -> SessionRoutingRuntime:
    """Return a pure next runtime snapshot matching commit_decision without mutating live router state."""
    nxt = base.clone()
    nxt.sticky_scene = decision.next_sticky_scene
    nxt.prev_scene = decision.next_prev_scene
    nxt.sticky_updated_at = decision.decided_at
    nxt.current_heat = decision.next_heat if decision.next_sticky_scene == "intimate" else 0
    nxt.tone_counts[decision.raw_tone] = nxt.tone_counts.get(decision.raw_tone, 0) + 1
    used_ref = actual_ref_id or decision.ref_id
    if used_ref:
        hist = nxt.recent_refs.setdefault(decision.bucket, [])
        hist.append(used_ref)
        if len(hist) > _RECENT_REFS_WINDOW:
            del hist[:-_RECENT_REFS_WINDOW]
    return nxt


@dataclass
class RoutingDecision:
    session_id: str
    chat_type: str
    voice_id: str
    text: str
    raw_tone: str
    raw_intensity: str
    raw_scene: str
    raw_heat: str
    effective_scene: str
    scene_source: str
    heat_eff: int
    next_heat: int
    clamp_reason: str
    bucket: str
    ref_id: str
    breath_level: int
    infer_overrides: Dict[str, Any]
    rule_note: str
    next_sticky_scene: str
    next_prev_scene: str
    decided_at: float
    allow_same_bucket_fallback: bool = True


def compute_tonight_expiry(now: Optional[float] = None) -> float:
    """Return local 08:00 AM of the upcoming morning (same day if before 08:00, else next day)."""
    dt = datetime.now() if now is None else datetime.fromtimestamp(now)
    target = dt.replace(hour=8, minute=0, second=0, microsecond=0)
    if target <= dt:
        target = target + timedelta(days=1)
    return target.timestamp()


def count_spoken_chars(text: str) -> int:
    return len(_SPOKEN_CHAR_RE.findall(text))


def resolve_tone_bucket(scene: str, tone: str, intensity: str, heat_eff: int) -> Tuple[str, int, str]:
    """Core deterministic 2D matrix mapping (scene, tone, intensity, heat_eff) -> (bucket, next_heat, rule_note)."""
    if scene not in TTS_SCENE_SET:
        raise TtsRoutingError(f"非法场景 scene={scene!r}")
    if tone not in TTS_TONE_SET:
        raise TtsRoutingError(f"非法动作 tone={tone!r}")
    if intensity not in TTS_INTENSITY_SET:
        raise TtsRoutingError(f"非法强度 intensity={intensity!r}")

    # Cross-scene universal emotional actions
    if tone == "comfort":
        return "healing_comfort", (heat_eff if scene == "intimate" else 0), "matrix:comfort"
    if tone == "apologize":
        return "helpless_apology", (heat_eff if scene == "intimate" else 0), "matrix:apologize"
    if tone == "sad":
        bucket = "melancholy_soft" if intensity == "soft" else "fragile_whisper"
        return bucket, (heat_eff if scene == "intimate" else 0), f"matrix:sad({intensity})"
    if tone == "plead":
        return "choked_plea", (heat_eff if scene == "intimate" else 0), "matrix:plead"
    if tone == "sleepy":
        return "bedtime_sleepy", 0, "matrix:sleepy"
    if tone == "lull":
        # Lull acts as aftercare cool-down in intimate scene
        return "bedtime_lull_safe", 0, "matrix:lull_cooldown"

    if scene == "daily":
        if tone == "plain":
            return "daily_gentle", 0, "matrix:daily.plain"
        if tone == "explain":
            return "daily_calm_narrative", 0, "matrix:daily.explain"
        if tone == "ask":
            return "daily_curious_ask", 0, "matrix:daily.ask"
        if tone in ("care", "affection"):
            return "daily_warm_care", 0, f"matrix:daily.{tone}"
        if tone == "tease":
            return "playful_tease", 0, "matrix:daily.tease"
        if tone == "laugh":
            return "warm_chuckle", 0, "matrix:daily.laugh"
        if tone == "cheer":
            return "happy_bright", 0, "matrix:daily.cheer"
        if tone == "pout":
            return "pout_urge", 0, "matrix:daily.pout"
        if tone == "coax":
            return "sweet_coax", 0, "matrix:daily.coax"
        if tone == "sulk":
            return "tsundere_sharp", 0, "matrix:daily.sulk"
        if tone == "scold":
            return "stern_upset", 0, "matrix:daily.scold"
        if tone == "worry":
            return "worried_tense", 0, "matrix:daily.worry"
        if tone == "cry":
            return "crying_sob", 0, "matrix:daily.cry"
        if tone == "shy":
            return "shy_flustered", 0, "matrix:daily.shy"

    if scene == "bedtime":
        if tone in ("plain", "explain", "ask", "care", "cheer"):
            return "bedtime_soft_chat", 0, f"matrix:bedtime.{tone}"
        if tone == "affection":
            return "intimate_L0_clean_whisper", 0, "matrix:bedtime.affection_L0"
        if tone in ("tease", "laugh", "pout", "sulk"):
            return "bedtime_soft_tease", 0, f"matrix:bedtime.{tone}_soft"
        if tone == "coax":
            return "bedtime_sleepy", 0, "matrix:bedtime.coax"
        if tone == "scold":
            if intensity == "strong":
                return "stern_upset", 0, "matrix:bedtime.scold_breakthrough"
            return "bedtime_soft_tease", 0, f"matrix:bedtime.scold({intensity})"
        if tone == "worry":
            if intensity == "soft":
                return "bedtime_soft_chat", 0, "matrix:bedtime.worry(soft)"
            return "worried_tense", 0, f"matrix:bedtime.worry({intensity})"
        if tone == "cry":
            if intensity == "strong":
                return "crying_sob", 0, "matrix:bedtime.cry(strong)"
            return "fragile_whisper", 0, f"matrix:bedtime.cry({intensity})"
        if tone == "shy":
            if intensity == "strong":
                return "shy_flustered", 0, "matrix:bedtime.shy_breakthrough"
            return "intimate_L0_clean_whisper", 0, f"matrix:bedtime.shy({intensity})"

    if scene == "intimate":
        if tone == "scold":
            return "stern_upset", 0, "matrix:intimate.scold_cooldown"
        if tone == "worry":
            if intensity == "soft":
                return "bedtime_soft_chat", heat_eff, "matrix:intimate.worry(soft)"
            return "worried_tense", heat_eff, f"matrix:intimate.worry({intensity})"
        if tone == "cry":
            if intensity == "strong":
                return "crying_sob", heat_eff, "matrix:intimate.cry(strong)"
            return "fragile_whisper", heat_eff, f"matrix:intimate.cry({intensity})"
        bucket = HEAT_BUCKETS[max(0, min(4, heat_eff))]
        return bucket, heat_eff, f"matrix:intimate.L{heat_eff}"

    raise RuntimeError(f"Unreachable routing state: scene={scene!r}, tone={tone!r}, intensity={intensity!r}")


def map_legacy_ref(catalog: VoiceCatalog, scene: str, tone: str, intensity: str) -> str:
    """Map structured (scene, tone, intensity) cleanly onto legacy voice catalogs."""
    refs = catalog.refs

    def _pick(*candidates: str) -> str:
        for cid in candidates:
            if cid in refs:
                return cid
        return catalog.default_ref

    if tone in ("sleepy", "lull"):
        return _pick("07_sleepy_soft", "06_cozy_whisper", "08_warm_affection", "09_shy_breathy")
    if scene == "bedtime":
        if tone in ("affection", "comfort", "care"):
            return _pick("08_warm_affection", "06_cozy_whisper", "07_sleepy_soft")
        return _pick("06_cozy_whisper", "07_sleepy_soft", "08_warm_affection", "09_shy_breathy")
    if scene == "intimate" or tone == "shy":
        return _pick("09_shy_breathy", "07_sleepy_soft", "08_warm_affection")
    if tone in ("sulk", "scold"):
        return _pick("03_tsundere_sharp")
    if tone in ("pout", "coax", "plead"):
        return _pick("04_cute_pout", "04_cute_lively")
    if tone == "cheer":
        return _pick("05_happy_bright")
    if tone in ("tease", "laugh"):
        return _pick("02_playful_tease")
    if tone in ("affection", "comfort", "care"):
        return _pick("08_warm_affection", "08_sweet_relaxed")
    if tone in ("sad", "cry", "apologize", "worry"):
        return _pick("09_shy_breathy", "08_warm_affection")
    return catalog.default_ref


def select_ref_in_bucket(
    candidates: List[RefEntry],
    *,
    text: str,
    recent_ids: List[str],
) -> Tuple[RefEntry, str]:
    """Deterministic intra-bucket selector: dur_fit + contour_match - recently_used, tie-break by priority."""
    if not candidates:
        raise TtsRoutingError("目标情绪桶内没有可用参考素材。", error_type="empty_bucket", status_code=500)
    if len(candidates) == 1:
        return candidates[0], "single_ref"

    spoken_len = count_spoken_chars(text)
    is_question = text.strip().endswith(("？", "?"))
    recent_set = set(recent_ids[-_RECENT_REFS_WINDOW:])

    scored: List[Tuple[int, int, str, RefEntry, str]] = []
    for ref in candidates:
        dur_fit = 1 if ((spoken_len <= 14 and ref.duration <= 4.55) or (spoken_len > 14 and ref.duration >= 4.8)) else 0
        contour_match = 1 if (is_question and ref.contour == "question") else 0
        recently_used = 1 if ref.id in recent_set else 0
        score = 2 * dur_fit + 1 * contour_match - 3 * recently_used
        note = f"score={score}(dur={dur_fit},q={contour_match},rec={recently_used})"
        scored.append((-score, ref.priority, ref.id, ref, note))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    chosen = scored[0][3]
    return chosen, scored[0][4]


class TtsRouter:
    """Manages per-session TTS policies, sticky scene/heat runtime, deterministic 28-bucket routing, and traces."""

    def __init__(self, *, data_dir: Path, voices_config_path: Optional[Path] = None) -> None:
        self._store_path = data_dir / "tts_routing.json"
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._policies: Dict[str, SessionRoutingPolicy] = self._load_policies_sync()
        self._runtimes: Dict[str, SessionRoutingRuntime] = {}
        self._traces: Deque[Dict[str, Any]] = deque(maxlen=_MAX_RECENT_TRACES)
        self._catalogs: Dict[str, VoiceCatalog] = {}
        self._aliases: Dict[str, str] = {}
        if voices_config_path is not None and voices_config_path.is_file():
            self.load_catalogs_from_voices_config(voices_config_path)

    def _load_policies_sync(self) -> Dict[str, SessionRoutingPolicy]:
        if not self._store_path.is_file():
            return {}
        try:
            raw = json.loads(self._store_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("读取 TTS 路由会话配置失败，使用空策略: %s", exc)
            return {}
        sessions_raw = raw.get("sessions") if isinstance(raw, dict) else None
        if not isinstance(sessions_raw, dict):
            return {}
        out: Dict[str, SessionRoutingPolicy] = {}
        for sid, val in sessions_raw.items():
            if isinstance(val, dict):
                out[str(sid)] = SessionRoutingPolicy.from_dict(val)
        return out

    def _flush_policies_sync(self) -> None:
        with self._io_lock:
            with self._lock:
                payload = {
                    "sessions": {sid: pol.to_dict() for sid, pol in self._policies.items()},
                }
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._store_path.with_name(f"{self._store_path.name}.{uuid4().hex[:8]}.tmp")
            try:
                tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp_path, self._store_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def load_catalogs_from_voices_config(self, voices_config_path: Path) -> None:
        """Bootstrap voice catalogs from local voices.json & manifests when server.py is offline or cold."""
        try:
            raw_cfg = json.loads(voices_config_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("读取本地 voices.json 失败: %s", exc)
            return
        voices_raw = raw_cfg.get("voices")
        if not isinstance(voices_raw, dict):
            return
        loaded: Dict[str, VoiceCatalog] = {}
        alias_map: Dict[str, str] = {}
        for vid, vcfg in voices_raw.items():
            if not isinstance(vcfg, dict):
                continue
            manifest_path = Path(str(vcfg.get("refs_manifest") or ""))
            if not manifest_path.is_file():
                continue
            try:
                items = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("读取音色 %s 的素材清单失败: %s", vid, exc)
                continue
            cat = self._build_catalog(
                voice_id=str(vcfg.get("id") or vid),
                display_name=str(vcfg.get("display_name") or vid),
                version=str(vcfg.get("version") or ""),
                catalog_mode=str(vcfg.get("catalog_mode") or "legacy"),
                default_ref=str(vcfg.get("default_ref") or ""),
                raw_refs=items if isinstance(items, list) else [],
            )
            loaded[cat.id] = cat
            if str(vid).strip() and str(vid).strip() != cat.id:
                alias_map[str(vid).strip().lower()] = cat.id
            raw_aliases = vcfg.get("aliases")
            if isinstance(raw_aliases, list):
                for a in raw_aliases:
                    akey = str(a or "").strip().lower()
                    if akey:
                        alias_map[akey] = cat.id
        if loaded:
            with self._lock:
                self._catalogs.update(loaded)
                self._aliases.update(alias_map)

    def sync_catalogs_from_server_voices(self, voices_payload: List[Dict[str, Any]]) -> None:
        """Refresh live voice catalogs from server.py /health or /v1/voices response."""
        updated: Dict[str, VoiceCatalog] = {}
        alias_map: Dict[str, str] = {}
        for item in voices_payload:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "").strip()
            raw_refs = item.get("refs")
            if not vid or not isinstance(raw_refs, list) or not raw_refs:
                continue
            cat = self._build_catalog(
                voice_id=vid,
                display_name=str(item.get("display_name") or vid),
                version=str(item.get("version") or ""),
                catalog_mode=str(item.get("catalog_mode") or ("v3_buckets" if item.get("buckets") else "legacy")),
                default_ref=str(item.get("default_ref") or ""),
                raw_refs=raw_refs,
            )
            updated[vid] = cat
            raw_aliases = item.get("aliases")
            if isinstance(raw_aliases, list):
                for a in raw_aliases:
                    akey = str(a or "").strip().lower()
                    if akey:
                        alias_map[akey] = vid
        if updated:
            with self._lock:
                self._catalogs.update(updated)
                self._aliases.update(alias_map)

    def _build_catalog(
        self,
        *,
        voice_id: str,
        display_name: str,
        version: str,
        catalog_mode: str,
        default_ref: str,
        raw_refs: List[Dict[str, Any]],
    ) -> VoiceCatalog:
        refs: Dict[str, RefEntry] = {}
        buckets: Dict[str, List[RefEntry]] = {}
        for idx, item in enumerate(raw_refs, 1):
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or item.get("clip_id") or "").strip()
            if not rid:
                continue
            bucket = str(item.get("bucket") or item.get("category") or rid).strip()
            bl = int(item.get("breath_level", BUCKET_BREATH_LEVEL.get(bucket, 0)))
            overrides = item.get("infer_overrides")
            clean_overrides = (
                {k: v for k, v in overrides.items() if k != "text_split_method"}
                if isinstance(overrides, dict)
                else {}
            )
            entry = RefEntry(
                id=rid,
                bucket=bucket,
                macro_group=str(item.get("macro_group") or "默认"),
                emotion=str(item.get("emotion") or bucket),
                breath_level=max(0, min(4, bl)),
                contour=str(item.get("contour") or "statement"),
                duration=float(item.get("duration") or item.get("dur") or 0.0),
                priority=int(item.get("priority", idx)),
                energy=str(item.get("energy") or "mid"),
                zh_note=str(item.get("zh_note") or item.get("zh_hint") or ""),
                infer_overrides=clean_overrides,
            )
            refs[rid] = entry
            buckets.setdefault(bucket, []).append(entry)
        for b_refs in buckets.values():
            b_refs.sort(key=lambda r: (r.priority, r.id))
        eff_default = default_ref if default_ref in refs else (next(iter(refs.keys()), ""))
        return VoiceCatalog(
            id=voice_id,
            display_name=display_name,
            version=version,
            catalog_mode=catalog_mode,
            default_ref=eff_default,
            refs=refs,
            buckets=buckets,
        )

    def _get_catalog_locked(self, voice_id: str) -> Optional[VoiceCatalog]:
        key = voice_id.strip()
        cat = self._catalogs.get(key)
        if cat is not None:
            return cat
        canonical = self._aliases.get(key.lower())
        if canonical:
            return self._catalogs.get(canonical)
        return None

    def get_catalog(self, voice_id: str) -> Optional[VoiceCatalog]:
        with self._lock:
            return self._get_catalog_locked(voice_id)

    def _effective_policy_locked(self, session_id: str, chat_type: str, ts_now: float) -> SessionRoutingPolicy:
        raw = self._policies.get(session_id)
        pol = SessionRoutingPolicy(**raw.to_dict()) if raw is not None else SessionRoutingPolicy()
        # Expire time-limited lock automatically
        if pol.mode != "auto" and pol.lock_expires_at is not None and ts_now >= pol.lock_expires_at:
            pol.mode = "auto"
            pol.locked_scene = ""
            pol.locked_bucket = ""
            pol.locked_ref_id = ""
            pol.lock_expires_at = None
            if raw is not None:
                self._policies[session_id] = SessionRoutingPolicy(**pol.to_dict())
        # Hard group-chat safety cap
        if chat_type == "group":
            pol.max_heat = "L0"
            pol.allow_L4 = False
            if pol.mode == "lock_scene" and pol.locked_scene == "intimate":
                pol.mode = "auto"
                pol.locked_scene = ""
        return pol

    def _resolve_sticky_scene_locked(self, rt: SessionRoutingRuntime, chat_type: str, ts_now: float) -> str:
        scene = rt.sticky_scene
        if chat_type == "group" and scene == "intimate":
            rt.sticky_scene = "daily"
            rt.current_heat = 0
            return "daily"
        if rt.sticky_updated_at > 0:
            idle = ts_now - rt.sticky_updated_at
            if scene == "intimate" and idle >= INTIMATE_IDLE_SECONDS:
                fallback = rt.prev_scene if rt.prev_scene in ("daily", "bedtime") else "daily"
                rt.sticky_scene = fallback
                rt.current_heat = 0
                return fallback
            if scene == "bedtime" and idle >= BEDTIME_IDLE_SECONDS:
                rt.sticky_scene = "daily"
                rt.current_heat = 0
                return "daily"
        return scene

    def snapshot_runtime(self, session_id: str) -> SessionRoutingRuntime:
        """Return a defensive copy of the session's currently committed routing runtime."""
        with self._lock:
            rt = self._runtimes.get(session_id)
            return rt.clone() if rt is not None else SessionRoutingRuntime()

    def plan_route(
        self,
        *,
        session_id: str,
        voice_id: str,
        text: str,
        tone: str,
        intensity: str = "normal",
        scene: str = "",
        heat: str = "",
        now: Optional[float] = None,
        runtime_override: Optional[SessionRoutingRuntime] = None,
    ) -> RoutingDecision:
        """Compute deterministic routing decision without mutating sticky/recency state until commit."""
        cleaned_tone = tone.strip().lower()
        if cleaned_tone not in TTS_TONE_SET:
            raise TtsRoutingError(
                f"不支持的 tone={tone!r}，可选：{', '.join(TTS_TONES)}。",
                error_type="invalid_tone",
            )
        cleaned_intensity = (intensity or "normal").strip().lower()
        if cleaned_intensity not in TTS_INTENSITY_SET:
            raise TtsRoutingError(
                f"不支持的 intensity={intensity!r}，可选：{', '.join(TTS_INTENSITIES)}。",
                error_type="invalid_intensity",
            )
        cleaned_scene = (scene or "").strip().lower()
        if cleaned_scene and cleaned_scene not in TTS_SCENE_SET:
            raise TtsRoutingError(
                f"不支持的 scene={scene!r}，可选：{', '.join(TTS_SCENES)}。",
                error_type="invalid_scene",
            )
        cleaned_heat = (heat or "").strip().upper()
        if cleaned_heat and cleaned_heat not in HEAT_TO_INT:
            raise TtsRoutingError(
                f"不支持的 heat={heat!r}，可选：{', '.join(TTS_HEATS)}。",
                error_type="invalid_heat",
            )

        _, chat_type, _ = parse_session_id(session_id)
        ts_now = time.time() if now is None else float(now)

        with self._lock:
            catalog = self._get_catalog_locked(voice_id)
            policy = self._effective_policy_locked(session_id, chat_type, ts_now)
            if runtime_override is not None:
                rt = runtime_override.clone()
            else:
                existing_rt = self._runtimes.get(session_id)
                if existing_rt is None:
                    existing_rt = SessionRoutingRuntime()
                    self._runtimes[session_id] = existing_rt
                rt = existing_rt

            sticky_scene = self._resolve_sticky_scene_locked(rt, chat_type, ts_now)
            prev_heat = rt.current_heat if sticky_scene == "intimate" else 0
            recent_refs_copy = {k: list(v) for k, v in rt.recent_refs.items()}
            prev_scene_saved = rt.prev_scene

        max_heat_int = HEAT_TO_INT.get(policy.max_heat, 1)
        clamp_reasons: List[str] = []

        # 1. Resolve effective scene
        scene_source = "default"
        if policy.mode == "lock_scene" and policy.locked_scene:
            eff_scene = policy.locked_scene
            scene_source = "webui_lock"
        elif cleaned_scene:
            if chat_type == "group" and cleaned_scene == "intimate":
                eff_scene = "daily"
                scene_source = "group_clamped"
                clamp_reasons.append("group_chat_intimate_blocked")
            else:
                eff_scene = cleaned_scene
                scene_source = "llm_param"
        elif sticky_scene != "daily" and rt.sticky_updated_at > 0:
            eff_scene = sticky_scene
            scene_source = "sticky"
        else:
            eff_scene = "daily"
            scene_source = "default"

        # Determine next sticky / prev scene
        next_prev_scene = prev_scene_saved
        if eff_scene == "intimate" and sticky_scene in ("daily", "bedtime"):
            next_prev_scene = sticky_scene
        elif eff_scene in ("daily", "bedtime"):
            next_prev_scene = eff_scene
        next_sticky_scene = eff_scene

        # 2. Resolve effective heat (ONLY inside intimate scene on private chat)
        heat_eff = 0
        if eff_scene == "intimate" and chat_type == "private":
            if cleaned_heat:
                req_heat = HEAT_TO_INT[cleaned_heat]
            else:
                # L4 is a peak climax state: omitting heat on the next turn eases back to L3
                # so regular follow-up dialogue does not stay trapped in climax intensity.
                req_heat = min(prev_heat, 3)
            step_cap = min(4, prev_heat + 1)
            eff = min(req_heat, max_heat_int, step_cap)
            if req_heat > max_heat_int:
                clamp_reasons.append(f"clamped_by_max_heat({policy.max_heat})")
            if req_heat > step_cap and eff == step_cap:
                clamp_reasons.append(f"step_up_cap(L{prev_heat}->L{step_cap})")
            if eff >= 4 and (not policy.allow_L4 or prev_heat < 3):
                eff = min(3, max_heat_int)
                if not policy.allow_L4:
                    clamp_reasons.append("L4_disabled_by_policy")
                elif prev_heat < 3:
                    clamp_reasons.append("L4_requires_prev_L3")
            heat_eff = eff
        else:
            if cleaned_heat and HEAT_TO_INT[cleaned_heat] > 0:
                clamp_reasons.append("heat_ignored_outside_intimate")
            heat_eff = 0

        # 3. Handle explicit WebUI lock_ref / lock_bucket overrides (private safety still enforced!)
        if policy.mode == "lock_ref" and policy.locked_ref_id:
            if catalog is None:
                raise TtsRoutingError(
                    f"音色 {voice_id!r} 的参考素材目录未加载，无法执行 lock_ref={policy.locked_ref_id!r}。",
                    error_type="catalog_not_loaded",
                    status_code=503,
                )
            locked_ref = catalog.refs.get(policy.locked_ref_id)
            if locked_ref is None:
                raise TtsRoutingError(
                    f"会话锁定的参考音频 {policy.locked_ref_id!r} 在音色 {voice_id!r} 中不存在。",
                    error_type="invalid_lock_ref",
                )
            if locked_ref.breath_level > max_heat_int or (locked_ref.breath_level >= 4 and not policy.allow_L4):
                raise TtsRoutingError(
                    f"会话锁定的参考音频 {locked_ref.id!r} 超过当前允许的亲密上限 ({policy.max_heat})。",
                    error_type="lock_exceeds_policy",
                    status_code=403,
                )
            return RoutingDecision(
                session_id=session_id,
                chat_type=chat_type,
                voice_id=voice_id,
                text=text,
                raw_tone=cleaned_tone,
                raw_intensity=cleaned_intensity,
                raw_scene=cleaned_scene,
                raw_heat=cleaned_heat,
                effective_scene=eff_scene,
                scene_source="webui_lock_ref",
                heat_eff=locked_ref.breath_level,
                next_heat=locked_ref.breath_level if eff_scene == "intimate" else 0,
                clamp_reason=";".join(clamp_reasons),
                bucket=locked_ref.bucket,
                ref_id=locked_ref.id,
                breath_level=locked_ref.breath_level,
                infer_overrides=dict(locked_ref.infer_overrides),
                rule_note="webui_lock_ref",
                next_sticky_scene=next_sticky_scene,
                next_prev_scene=next_prev_scene,
                decided_at=ts_now,
                allow_same_bucket_fallback=False,
            )

        if policy.mode == "lock_bucket" and policy.locked_bucket:
            if catalog is None:
                raise TtsRoutingError(
                    f"音色 {voice_id!r} 的情绪桶目录未加载，无法执行 lock_bucket={policy.locked_bucket!r}。",
                    error_type="catalog_not_loaded",
                    status_code=503,
                )
            b_refs = catalog.buckets.get(policy.locked_bucket)
            if not b_refs:
                raise TtsRoutingError(
                    f"会话锁定的情绪桶 {policy.locked_bucket!r} 在音色 {voice_id!r} 中不存在。",
                    error_type="invalid_lock_bucket",
                )
            b_level = max(r.breath_level for r in b_refs)
            if b_level > max_heat_int or (b_level >= 4 and not policy.allow_L4):
                raise TtsRoutingError(
                    f"会话锁定的情绪桶 {policy.locked_bucket!r} 超过当前允许的亲密上限 ({policy.max_heat})。",
                    error_type="lock_exceeds_policy",
                    status_code=403,
                )
            chosen, sel_note = select_ref_in_bucket(
                b_refs,
                text=text,
                recent_ids=recent_refs_copy.get(policy.locked_bucket, []),
            )
            return RoutingDecision(
                session_id=session_id,
                chat_type=chat_type,
                voice_id=voice_id,
                text=text,
                raw_tone=cleaned_tone,
                raw_intensity=cleaned_intensity,
                raw_scene=cleaned_scene,
                raw_heat=cleaned_heat,
                effective_scene=eff_scene,
                scene_source="webui_lock_bucket",
                heat_eff=chosen.breath_level,
                next_heat=chosen.breath_level if eff_scene == "intimate" else 0,
                clamp_reason=";".join(clamp_reasons),
                bucket=chosen.bucket,
                ref_id=chosen.id,
                breath_level=chosen.breath_level,
                infer_overrides=dict(chosen.infer_overrides),
                rule_note=f"webui_lock_bucket|{sel_note}",
                next_sticky_scene=next_sticky_scene,
                next_prev_scene=next_prev_scene,
                decided_at=ts_now,
                allow_same_bucket_fallback=True,
            )

        # 4. 2D matrix resolution
        bucket, next_heat, rule_note = resolve_tone_bucket(eff_scene, cleaned_tone, cleaned_intensity, heat_eff)
        bucket_breath = BUCKET_BREATH_LEVEL.get(bucket, 0)

        # Hard structural safety gate (fail loudly if matrix ever breaches isolation)
        if bucket_breath >= 1 and eff_scene != "intimate":
            raise RuntimeError(
                f"Safety gate breached: non-intimate scene {eff_scene!r} resolved to breath_level={bucket_breath} ({bucket!r})"
            )
        if bucket_breath >= 1 and chat_type == "group":
            raise RuntimeError(
                f"Safety gate breached: group chat resolved to breath_level={bucket_breath} ({bucket!r})"
            )

        # 5. Select exact reference audio from catalog (supports both v3_buckets and legacy voices)
        chosen_ref_id = ""
        chosen_breath = bucket_breath
        chosen_overrides: Dict[str, Any] = {}
        sel_note = "no_catalog"

        if catalog is not None:
            if catalog.catalog_mode == "v3_buckets":
                b_refs = catalog.buckets.get(bucket)
                if not b_refs:
                    raise TtsRoutingError(
                        f"v3 音色 {catalog.id!r} 缺少目标情绪桶 {bucket!r} 的参考素材。",
                        error_type="empty_bucket",
                        status_code=500,
                    )
                chosen, sel_note = select_ref_in_bucket(
                    b_refs,
                    text=text,
                    recent_ids=recent_refs_copy.get(bucket, []),
                )
                chosen_ref_id = chosen.id
                chosen_breath = chosen.breath_level
                chosen_overrides = dict(chosen.infer_overrides)
                if chosen_breath > max_heat_int or (chosen_breath >= 4 and not policy.allow_L4):
                    raise RuntimeError(
                        f"Safety gate breached: ref {chosen.id!r} breath_level={chosen_breath} > policy max={policy.max_heat}"
                    )
            else:
                # Legacy voice: map structured tone to legacy ref_id cleanly
                chosen_ref_id = map_legacy_ref(catalog, eff_scene, cleaned_tone, cleaned_intensity)
                ref_obj = catalog.refs.get(chosen_ref_id)
                chosen_breath = ref_obj.breath_level if ref_obj is not None else 0
                chosen_overrides = dict(ref_obj.infer_overrides) if ref_obj is not None else {}
                sel_note = f"legacy_map:{chosen_ref_id}"

        return RoutingDecision(
            session_id=session_id,
            chat_type=chat_type,
            voice_id=voice_id,
            text=text,
            raw_tone=cleaned_tone,
            raw_intensity=cleaned_intensity,
            raw_scene=cleaned_scene,
            raw_heat=cleaned_heat,
            effective_scene=eff_scene,
            scene_source=scene_source,
            heat_eff=heat_eff,
            next_heat=next_heat,
            clamp_reason=";".join(clamp_reasons),
            bucket=bucket,
            ref_id=chosen_ref_id,
            breath_level=chosen_breath,
            infer_overrides=chosen_overrides,
            rule_note=f"{rule_note}|{sel_note}",
            next_sticky_scene=next_sticky_scene,
            next_prev_scene=next_prev_scene,
            decided_at=ts_now,
        )

    def commit_decision(
        self,
        decision: RoutingDecision,
        *,
        display_name: str = "",
        actual_ref_id: str = "",
    ) -> None:
        """Commit sticky scene, heat progression, recency anti-repetition, tone histogram, and trace after send."""
        used_ref = actual_ref_id or decision.ref_id
        with self._lock:
            rt = self._runtimes.get(decision.session_id)
            if rt is None:
                rt = SessionRoutingRuntime()
                self._runtimes[decision.session_id] = rt

            rt.sticky_scene = decision.next_sticky_scene
            rt.prev_scene = decision.next_prev_scene
            rt.sticky_updated_at = decision.decided_at
            rt.current_heat = decision.next_heat if decision.next_sticky_scene == "intimate" else 0
            rt.tone_counts[decision.raw_tone] = rt.tone_counts.get(decision.raw_tone, 0) + 1

            if used_ref:
                hist = rt.recent_refs.setdefault(decision.bucket, [])
                hist.append(used_ref)
                if len(hist) > _RECENT_REFS_WINDOW:
                    del hist[:-_RECENT_REFS_WINDOW]

            self._traces.append(
                {
                    "timestamp": decision.decided_at,
                    "session_id": decision.session_id,
                    "display_name": display_name or decision.session_id,
                    "voice": decision.voice_id,
                    "text": decision.text[:100],
                    "raw_tone": decision.raw_tone,
                    "raw_intensity": decision.raw_intensity,
                    "raw_scene": decision.raw_scene,
                    "raw_heat": decision.raw_heat,
                    "effective_scene": decision.effective_scene,
                    "scene_source": decision.scene_source,
                    "heat_eff": INT_TO_HEAT.get(decision.heat_eff, "L0"),
                    "clamp_reason": decision.clamp_reason,
                    "bucket": decision.bucket,
                    "ref_id": used_ref,
                    "breath_level": decision.breath_level,
                    "rule_note": decision.rule_note,
                }
            )

    def update_session_policy(
        self,
        session_id: str,
        *,
        mode: str = "auto",
        locked_scene: str = "",
        locked_bucket: str = "",
        locked_ref_id: str = "",
        expire_preset: str = "none",
        max_heat: str = "L1",
        allow_L4: bool = False,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Validate and persist WebUI session-level routing lock & intimacy ceiling."""
        _, chat_type, _ = parse_session_id(session_id)
        cleaned_mode = mode.strip()
        if cleaned_mode not in SESSION_MODE_SET:
            raise TtsRoutingError(f"非法模式 mode={mode!r}")

        cleaned_scene = locked_scene.strip().lower()
        if cleaned_mode == "lock_scene" and cleaned_scene not in TTS_SCENE_SET:
            raise TtsRoutingError(f"锁定场景必须指定合法 scene ({', '.join(TTS_SCENES)})")
        if cleaned_mode != "lock_scene":
            cleaned_scene = ""

        cleaned_bucket = locked_bucket.strip() if cleaned_mode == "lock_bucket" else ""
        if cleaned_mode == "lock_bucket" and not cleaned_bucket:
            raise TtsRoutingError("锁定细分桶必须指定 locked_bucket")

        cleaned_ref = locked_ref_id.strip() if cleaned_mode == "lock_ref" else ""
        if cleaned_mode == "lock_ref" and not cleaned_ref:
            raise TtsRoutingError("锁定参考必须指定 locked_ref_id")

        cleaned_heat = max_heat.strip().upper()
        if cleaned_heat not in HEAT_TO_INT:
            raise TtsRoutingError(f"非法亲密上限 max_heat={max_heat!r}")

        eff_allow_l4 = bool(allow_L4)
        if chat_type == "group":
            if cleaned_scene == "intimate":
                raise TtsRoutingError("群聊禁止锁定亲密氛围 (intimate)。", status_code=400)
            cleaned_heat = "L0"
            eff_allow_l4 = False
        if cleaned_heat != "L4":
            eff_allow_l4 = False
        eff_max_heat_int = HEAT_TO_INT[cleaned_heat]

        if cleaned_mode == "lock_bucket":
            with self._lock:
                cats = list(self._catalogs.values())
            matched_levels = [
                max(r.breath_level for r in c.buckets[cleaned_bucket])
                for c in cats
                if cleaned_bucket in c.buckets and c.buckets[cleaned_bucket]
            ]
            if cats and not matched_levels and cleaned_bucket not in BUCKET_BREATH_LEVEL:
                raise TtsRoutingError(
                    f"目标情绪桶 {cleaned_bucket!r} 在当前已加载音色目录中不存在。",
                    error_type="invalid_lock_bucket",
                    status_code=400,
                )
            b_level = max(matched_levels) if matched_levels else BUCKET_BREATH_LEVEL.get(cleaned_bucket, 0)
            if b_level > eff_max_heat_int or (b_level >= 4 and not eff_allow_l4):
                raise TtsRoutingError(
                    f"锁定的情绪桶 {cleaned_bucket!r} (L{b_level}) 超过当前允许的亲密上限 ({cleaned_heat})。",
                    error_type="lock_exceeds_policy",
                    status_code=400,
                )
        elif cleaned_mode == "lock_ref":
            with self._lock:
                cats = list(self._catalogs.values())
            matched_refs = [c.refs[cleaned_ref] for c in cats if cleaned_ref in c.refs]
            if cats and not matched_refs:
                raise TtsRoutingError(
                    f"目标参考音频 {cleaned_ref!r} 在当前已加载音色目录中不存在。",
                    error_type="invalid_lock_ref",
                    status_code=400,
                )
            if matched_refs:
                r_level = max(r.breath_level for r in matched_refs)
                if r_level > eff_max_heat_int or (r_level >= 4 and not eff_allow_l4):
                    raise TtsRoutingError(
                        f"锁定的参考音频 {cleaned_ref!r} (L{r_level}) 超过当前允许的亲密上限 ({cleaned_heat})。",
                        error_type="lock_exceeds_policy",
                        status_code=400,
                    )

        ts_now = time.time() if now is None else float(now)
        expires_at: Optional[float] = None
        if cleaned_mode != "auto":
            preset = expire_preset.strip().lower()
            if preset == "tonight":
                expires_at = compute_tonight_expiry(ts_now)
            elif preset == "2h":
                expires_at = ts_now + 2 * 3600.0
            elif preset == "4h":
                expires_at = ts_now + 4 * 3600.0
            elif preset in ("none", "", "manual"):
                expires_at = None
            else:
                raise TtsRoutingError(f"不支持的过期预设 expire_preset={expire_preset!r}")

        pol = SessionRoutingPolicy(
            mode=cleaned_mode,
            locked_scene=cleaned_scene,
            locked_bucket=cleaned_bucket,
            locked_ref_id=cleaned_ref,
            lock_expires_at=expires_at,
            max_heat=cleaned_heat,
            allow_L4=eff_allow_l4,
        )
        with self._lock:
            self._policies[session_id] = pol
            # Clamp live heat immediately if max_heat was lowered
            rt = self._runtimes.get(session_id)
            if rt is not None:
                rt.current_heat = min(rt.current_heat, HEAT_TO_INT[cleaned_heat])
                if cleaned_mode == "lock_scene" and cleaned_scene != "intimate":
                    rt.current_heat = 0
        self._flush_policies_sync()
        return self.session_snapshot_sync(session_id, now=ts_now)

    def reset_session(self, session_id: str) -> Dict[str, Any]:
        """Reset a session's lock, sticky scene, and live heat back to default Auto."""
        _, chat_type, _ = parse_session_id(session_id)
        with self._lock:
            self._policies.pop(session_id, None)
            rt = self._runtimes.get(session_id)
            if rt is not None:
                rt.sticky_scene = "daily"
                rt.prev_scene = "daily"
                rt.sticky_updated_at = 0.0
                rt.current_heat = 0
                rt.recent_refs.clear()
        self._flush_policies_sync()
        return self.session_snapshot_sync(session_id)

    def session_snapshot_sync(self, session_id: str, *, now: Optional[float] = None) -> Dict[str, Any]:
        _, chat_type, _ = parse_session_id(session_id)
        ts_now = time.time() if now is None else float(now)
        with self._lock:
            pol = self._effective_policy_locked(session_id, chat_type, ts_now)
            rt = self._runtimes.get(session_id)
            sticky_scene = self._resolve_sticky_scene_locked(rt, chat_type, ts_now) if rt is not None else "daily"
            sticky_rem = 0
            if rt is not None and rt.sticky_updated_at > 0:
                if sticky_scene == "intimate":
                    sticky_rem = max(0, int(INTIMATE_IDLE_SECONDS - (ts_now - rt.sticky_updated_at)))
                elif sticky_scene == "bedtime":
                    sticky_rem = max(0, int(BEDTIME_IDLE_SECONDS - (ts_now - rt.sticky_updated_at)))
            return {
                "session_id": session_id,
                "chat_type": chat_type,
                "policy": pol.to_dict(),
                "runtime": {
                    "sticky_scene": sticky_scene,
                    "current_heat": INT_TO_HEAT.get(rt.current_heat if rt is not None else 0, "L0"),
                    "sticky_remaining_seconds": sticky_rem,
                    "tone_counts": dict(rt.tone_counts) if rt is not None else {},
                },
            }

    def snapshot_sync(self, *, active_voice_id: str = "", now: Optional[float] = None) -> Dict[str, Any]:
        """Return full routing overview for WebUI (session states, global tone histogram, traces, bucket groups)."""
        ts_now = time.time() if now is None else float(now)
        with self._lock:
            all_sids = sorted(set(self._policies.keys()) | set(self._runtimes.keys()))
            sessions_out: Dict[str, Dict[str, Any]] = {}
            global_tones: Dict[str, int] = {}
            for sid in all_sids:
                try:
                    _, chat_type, _ = parse_session_id(sid)
                except ValueError:
                    continue
                pol = self._effective_policy_locked(sid, chat_type, ts_now)
                rt = self._runtimes.get(sid)
                sticky_scene = self._resolve_sticky_scene_locked(rt, chat_type, ts_now) if rt is not None else "daily"
                sticky_rem = 0
                if rt is not None and rt.sticky_updated_at > 0:
                    if sticky_scene == "intimate":
                        sticky_rem = max(0, int(INTIMATE_IDLE_SECONDS - (ts_now - rt.sticky_updated_at)))
                    elif sticky_scene == "bedtime":
                        sticky_rem = max(0, int(BEDTIME_IDLE_SECONDS - (ts_now - rt.sticky_updated_at)))
                if rt is not None:
                    for t_name, cnt in rt.tone_counts.items():
                        global_tones[t_name] = global_tones.get(t_name, 0) + cnt
                sessions_out[sid] = {
                    "session_id": sid,
                    "chat_type": chat_type,
                    "policy": pol.to_dict(),
                    "runtime": {
                        "sticky_scene": sticky_scene,
                        "current_heat": INT_TO_HEAT.get(rt.current_heat if rt is not None else 0, "L0"),
                        "sticky_remaining_seconds": sticky_rem,
                        "tone_counts": dict(rt.tone_counts) if rt is not None else {},
                    },
                }

            traces_out = list(reversed(self._traces))
            cat = self._catalogs.get(active_voice_id) if active_voice_id else None
            grouped_buckets: List[Dict[str, Any]] = []
            if cat is not None:
                by_group: Dict[str, List[Dict[str, Any]]] = {}
                for b_id, b_refs in cat.buckets.items():
                    head = b_refs[0]
                    by_group.setdefault(head.macro_group, []).append(
                        {
                            "bucket": b_id,
                            "label": head.emotion,
                            "macro_group": head.macro_group,
                            "breath_level": max(r.breath_level for r in b_refs),
                            "refs": [
                                {
                                    "id": r.id,
                                    "duration": r.duration,
                                    "contour": r.contour,
                                    "priority": r.priority,
                                    "breath_level": r.breath_level,
                                    "zh_note": r.zh_note,
                                    "infer_overrides": r.infer_overrides,
                                }
                                for r in b_refs
                            ],
                        }
                    )
                ordered_groups = list(MACRO_GROUP_ORDER) + [g for g in by_group.keys() if g not in MACRO_GROUP_ORDER]
                for g in ordered_groups:
                    if g in by_group:
                        grouped_buckets.append({"group": g, "buckets": by_group[g]})

        return {
            "tones": list(TTS_TONES),
            "intensities": list(TTS_INTENSITIES),
            "scenes": list(TTS_SCENES),
            "heats": list(TTS_HEATS),
            "sessions": sessions_out,
            "global_tone_counts": global_tones,
            "recent_traces": traces_out,
            "catalog_mode": cat.catalog_mode if cat is not None else "unknown",
            "grouped_buckets": grouped_buckets,
        }
