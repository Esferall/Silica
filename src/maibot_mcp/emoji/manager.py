"""Emoji manager with offline stealing, MaiBot dual-axis semantic index, and Softmax sampling."""

from __future__ import annotations

from collections import deque
from hashlib import sha256
from io import BytesIO
from math import exp, isfinite
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from PIL import Image
from rapidfuzz.distance import Levenshtein
from sqlmodel import select

import aiohttp
import asyncio
import faiss
import json
import numpy as np
import os
import random
import re
import threading
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import EmojiRecord
from maibot_mcp.onebot.models import InboundImage

logger = get_logger("emoji.manager")

# Exact defaults preserved for direct select_emoji_match callers + calibrated per-tag thresholds
RECENT_EMOJI_WINDOW = 2
_COOLDOWN_SECONDS = 600.0
_RECENT_USE_WEIGHT = 0.2
_MATCH_SCORE_WINDOW = 0.1
_MATCH_TEMPERATURE = 0.05
_MATCH_CANDIDATE_LIMIT = 10
_CALIBRATED_SCORE_WINDOW = 0.12
_CALIBRATED_TEMPERATURE = 0.06
_MIN_CALIBRATED_SCORE = 0.56
_MIN_RAW_COSINE_SCORE = 0.50
_MIN_LEXICAL_SCORE = 0.50
_AFFINE_MIN_VOCAB = 8
_TAG_INDEX_VERSION = 2
_AXES: Tuple[str, str] = ("emotion", "content")


_QUERY_TAG_SPLIT_RE = re.compile(r"[,，、;；/／|\r\n\t\s]+")
_QUOTE_OPEN_TO_CLOSE = {"“": "”", '"': '"', "「": "」", "『": "』"}
_STORED_TAG_DELIMS = frozenset(",，、;；\r\n\t")


def _split_stored_tags_respecting_quotes(raw_text: str) -> List[str]:
    """Split delimiter-separated stored tag text while keeping commas inside quoted captions intact."""
    text = raw_text.strip()
    if not text:
        return []
    parts: List[str] = []
    buf: List[str] = []
    expected_close = ""
    for ch in text:
        if expected_close:
            buf.append(ch)
            if ch == expected_close:
                expected_close = ""
            continue
        if ch in _QUOTE_OPEN_TO_CLOSE:
            expected_close = _QUOTE_OPEN_TO_CLOSE[ch]
            buf.append(ch)
            continue
        if ch in _STORED_TAG_DELIMS:
            token = "".join(buf).strip()
            if token:
                parts.append(token)
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _normalize_tag_list(raw_values: Any) -> List[str]:
    if isinstance(raw_values, str):
        if not raw_values.strip():
            return []
        raw_list = _split_stored_tags_respecting_quotes(raw_values)
    elif isinstance(raw_values, list):
        raw_list = []
        for item in raw_values:
            raw_list.extend(_normalize_tag_list(item))
    else:
        return []
    deduped: List[str] = []
    seen: set[str] = set()
    for tag in raw_list:
        low = tag.lower()
        if low in seen:
            continue
        seen.add(low)
        deduped.append(tag)
    return deduped


def _split_query_tags(raw_text: str) -> List[str]:
    """Split user/LLM emoji search queries on commas, spaces, slashes, and pipes."""
    text = str(raw_text or "").strip()
    if not text:
        return []
    deduped: List[str] = []
    seen: set[str] = set()
    for piece in _QUERY_TAG_SPLIT_RE.split(text):
        tok = piece.strip()
        low = tok.lower()
        if tok and low not in seen:
            seen.add(low)
            deduped.append(tok)
    return deduped


def _emoji_status_of(rec: EmojiRecord) -> str:
    if rec.is_banned:
        return "discarded"
    if rec.is_registered:
        return "adopted"
    has_desc = bool((rec.description or "").strip()) or bool(json.loads(rec.emotion_tags_json or "[]"))
    return "known" if has_desc else "unknown"


def _emoji_format_of(rec: EmojiRecord) -> str:
    if not rec.file_path:
        return "unknown"
    ext = Path(rec.file_path).suffix.lstrip(".").lower()
    return ext or "unknown"


def _serialize_emoji(r: EmojiRecord) -> Dict[str, Any]:
    return {
        "emoji_hash": r.emoji_hash,
        "file_path": r.file_path,
        "format": _emoji_format_of(r),
        "description": r.description,
        "emotion_tags": json.loads(r.emotion_tags_json or "[]"),
        "content_tags": json.loads(r.content_tags_json or "[]"),
        "is_registered": r.is_registered,
        "is_banned": r.is_banned,
        "is_locked": bool(r.is_locked),
        "status": _emoji_status_of(r),
        "usage_count": r.usage_count,
        "last_used_at": r.last_used_at,
        "registered_at": r.registered_at,
        "created_at": r.created_at,
    }


def _detect_extension(raw: bytes) -> str:
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    if raw[:3] == b"\xff\xd8\xff":
        return ".jpg"
    try:
        with Image.open(BytesIO(raw)) as img:
            fmt = (img.format or "PNG").lower()
            return ".jpg" if fmt == "jpeg" else f".{fmt}"
    except Exception:
        return ".png"


def select_emoji_match(
    scores: Dict[str, float],
    emojis_by_hash: Dict[str, EmojiRecord],
    now_ts: float,
    recent_hashes: List[str],
    *,
    score_window: float = _MATCH_SCORE_WINDOW,
    temperature: float = _MATCH_TEMPERATURE,
    rng: Optional[random.Random] = None,
) -> str:
    """Score-window Softmax + dual cooldown sampling over eligible emoji candidates."""
    ranked = sorted(scores, key=scores.__getitem__, reverse=True)[:_MATCH_CANDIDATE_LIMIT]
    best_score = scores[ranked[0]]
    candidates = [key for key in ranked if best_score - scores[key] <= score_window]
    weights: List[float] = []
    # Older -> newer overwrite so each hash maps to sends elapsed since its most recent send.
    sends_since_use = {key: len(recent_hashes) - index - 1 for index, key in enumerate(recent_hashes)}
    safe_temp = max(1e-4, float(temperature))
    for key in candidates:
        last_used = emojis_by_hash[key].last_used_at
        recovery = 1.0 if last_used is None else min(1.0, max(0.0, now_ts - float(last_used)) / _COOLDOWN_SECONDS)
        count_recovery = min(1.0, sends_since_use.get(key, RECENT_EMOJI_WINDOW) / RECENT_EMOJI_WINDOW)
        cooldown_weight = _RECENT_USE_WEIGHT + (1.0 - _RECENT_USE_WEIGHT) * min(recovery, count_recovery)
        weights.append(exp((scores[key] - best_score) / safe_temp) * cooldown_weight)
    picker = rng if rng is not None else random
    return picker.choices(candidates, weights=weights, k=1)[0]


def _levenshtein_axis_scores(
    query_text: str,
    records: Dict[str, EmojiRecord],
    axis: str,
) -> Tuple[Dict[str, float], set[str]]:
    """Offline tag similarity with multi-token coverage ranking and single-best eligibility."""
    q_tokens = _split_query_tags(query_text)
    if not q_tokens:
        return {}, set()
    scores: Dict[str, float] = {}
    admitted: set[str] = set()
    m = len(q_tokens)
    for h, rec in records.items():
        tags = _extract_axis_tags(rec, axis)
        if not tags:
            continue
        per_tok_best: List[float] = []
        for q_tok in q_tokens:
            q_low = q_tok.lower()
            best_for_tok = 0.0
            for tag in tags:
                t_low = tag.lower()
                denom = max(len(q_low), len(t_low))
                if denom <= 0:
                    continue
                sim = 1.0 - Levenshtein.distance(q_low, t_low) / denom
                if sim > best_for_tok:
                    best_for_tok = sim
            per_tok_best.append(best_for_tok)
        best_overall = max(per_tok_best)
        if best_overall > 0.0:
            if m == 1:
                scores[h] = best_overall
            else:
                mean_tok = sum(per_tok_best) / m
                scores[h] = 0.60 * best_overall + 0.40 * mean_tok
            if best_overall >= _MIN_LEXICAL_SCORE:
                admitted.add(h)
    return scores, admitted


def _extract_axis_tags(rec: EmojiRecord, axis: str) -> List[str]:
    if axis == "emotion":
        emo = _normalize_tag_list(json.loads(rec.emotion_tags_json or "[]"))
        if emo:
            return emo
        return _normalize_tag_list(rec.description)
    cnt = _normalize_tag_list(json.loads(rec.content_tags_json or "[]"))
    return cnt


def _axis_embedding_text(rec: EmojiRecord, axis: str) -> str:
    tags = _extract_axis_tags(rec, axis)
    return "、".join(tags)


class EmojiManager:
    """Manages stolen/registered emojis and their MaiBot-aligned dual-axis FAISS semantic indices."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        db: DatabaseManager,
        llm_client: OpenAICompatClient,
    ) -> None:
        self._config_manager = config_manager
        self._db = db
        self._llm = llm_client
        self._emoji_dir = (config_manager.data_dir / "emojis").resolve()
        self._emoji_dir.mkdir(parents=True, exist_ok=True)
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._index_lock = threading.RLock()
        self._backfill_lock = asyncio.Lock()
        self._axis_indices: Dict[str, Optional[faiss.IndexFlatIP]] = {"emotion": None, "content": None}
        self._axis_tags: Dict[str, List[str]] = {"emotion": [], "content": []}
        self._axis_dims: Dict[str, int] = {"emotion": 0, "content": 0}
        self._axis_model_sigs: Dict[str, str] = {"emotion": "", "content": ""}
        self._axis_versions: Dict[str, int] = {"emotion": 0, "content": 0}
        # Track recent real sends in order, mirroring MaiBot emoji_manager.recent_emoji_hashes.
        self.recent_emoji_hashes: Deque[str] = deque(maxlen=RECENT_EMOJI_WINDOW)
        self._load_indices_sync()

    @property
    def emoji_dir(self) -> Path:
        return self._emoji_dir

    def reload_indices_sync(self) -> None:
        """Reload dual-axis FAISS indices from disk after external migration or rebuild."""
        self._load_indices_sync()

    @property
    def _index(self) -> Optional[faiss.IndexFlatIP]:
        return self._axis_indices["emotion"]

    @property
    def _index_hashes(self) -> List[str]:
        return self._axis_tags["emotion"]

    @property
    def _index_dim(self) -> int:
        return self._axis_dims["emotion"]

    def _embedding_model_signature(self) -> str:
        cfg = self._config_manager.config
        emb = cfg.models.embedding
        prov_name = emb.provider.strip()
        base_url = ""
        for p in cfg.models.providers:
            if p.name.strip() == prov_name:
                base_url = p.base_url.strip().rstrip("/")
                break
        return f"{prov_name}|{base_url}|{emb.model.strip()}|{int(emb.dimension)}"

    def _axis_index_path(self, axis: str) -> Path:
        return self._emoji_dir / f"emoji_{axis}_index.faiss"

    def _axis_meta_path(self, axis: str) -> Path:
        return self._emoji_dir / f"emoji_{axis}_meta.json"

    async def close(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    def _load_indices_sync(self) -> None:
        with self._index_lock:
            for axis in _AXES:
                candidates = [(self._axis_index_path(axis), self._axis_meta_path(axis))]
                if axis == "emotion":
                    candidates.append((self._emoji_dir / "emoji_index.faiss", self._emoji_dir / "emoji_index_meta.json"))
                loaded = False
                for idx_path, meta_path in candidates:
                    if not (idx_path.is_file() and meta_path.is_file()):
                        continue
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        version = int(meta.get("version") or 1)
                        dim = int(meta.get("dimension") or 0)
                        index = faiss.read_index(str(idx_path))
                        if version == _TAG_INDEX_VERSION:
                            tags = [str(t) for t in (meta.get("tags") or [])]
                            model_sig = str(meta.get("model_sig") or "")
                            if dim > 0 and index.d == dim and index.ntotal == len(tags):
                                self._axis_indices[axis] = index
                                self._axis_tags[axis] = tags
                                self._axis_dims[axis] = dim
                                self._axis_model_sigs[axis] = model_sig
                                self._axis_versions[axis] = _TAG_INDEX_VERSION
                                loaded = True
                                break
                        else:
                            # Legacy v1 hash-level index (e.g. freshly migrated); kept readable until lazy v2 upgrade.
                            hashes = list(meta.get("hashes") or [])
                            if dim > 0 and index.d == dim and index.ntotal == len(hashes):
                                self._axis_indices[axis] = index
                                self._axis_tags[axis] = hashes
                                self._axis_dims[axis] = dim
                                self._axis_model_sigs[axis] = ""
                                self._axis_versions[axis] = 1
                                loaded = True
                                break
                    except Exception as exc:
                        logger.warning("加载表情包 %s 轴 FAISS 索引失败，将按需重建: %s", axis, exc)
                if not loaded:
                    self._axis_indices[axis] = None
                    self._axis_tags[axis] = []
                    self._axis_dims[axis] = 0
                    self._axis_model_sigs[axis] = ""
                    self._axis_versions[axis] = 0

    def _save_axis_index_sync(self, axis: str) -> None:
        with self._index_lock:
            idx = self._axis_indices[axis]
            dim = self._axis_dims[axis]
            idx_path = self._axis_index_path(axis)
            meta_path = self._axis_meta_path(axis)
            if idx is None or dim <= 0 or not self._axis_tags[axis]:
                idx_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                return
            self._emoji_dir.mkdir(parents=True, exist_ok=True)
            idx_tmp = idx_path.with_suffix(".faiss.tmp")
            meta_tmp = meta_path.with_suffix(".json.tmp")
            faiss.write_index(idx, str(idx_tmp))
            meta_tmp.write_text(
                json.dumps(
                    {
                        "version": _TAG_INDEX_VERSION,
                        "model_sig": self._axis_model_sigs[axis],
                        "dimension": dim,
                        "tags": self._axis_tags[axis],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            os.replace(idx_tmp, idx_path)
            os.replace(meta_tmp, meta_path)

    async def _download_bytes(self, img: InboundImage) -> Optional[bytes]:
        if img.local_path and Path(img.local_path).is_file():
            return await asyncio.to_thread(Path(img.local_path).read_bytes)
        if not img.url:
            return None
        parsed = urlparse(img.url)
        if parsed.scheme not in ("http", "https"):
            return None
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession()
        max_bytes = int(max(0.5, self._config_manager.config.learning.max_emoji_size_mb) * 1024 * 1024)
        timeout = aiohttp.ClientTimeout(total=15.0)
        async with self._http_session.get(img.url, timeout=timeout) as resp:
            if resp.status >= 400:
                return None
            chunks = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                chunks.extend(chunk)
                if len(chunks) > max_bytes:
                    return None
            return bytes(chunks)

    async def steal_emoji(self, img: InboundImage) -> Optional[Tuple[EmojiRecord, bool]]:
        """Download and cache an inbound emoji; returns (record, is_newly_cached)."""
        cfg = self._config_manager.config.learning
        if not cfg.emoji_steal_enabled:
            return None
        raw = await self._download_bytes(img)
        if not raw:
            return None
        digest = sha256(raw).hexdigest()
        return await asyncio.to_thread(self._store_stolen_sync, digest, raw)

    def _store_stolen_sync(self, digest: str, raw: bytes) -> Optional[Tuple[EmojiRecord, bool]]:
        with self._db.session() as session:
            existing = session.get(EmojiRecord, digest)
            if existing is not None:
                return existing, False
            ext = _detect_extension(raw)
            file_path = self._emoji_dir / f"{digest}{ext}"
            tmp = file_path.with_suffix(f"{ext}.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, file_path)
            record = EmojiRecord(
                emoji_hash=digest,
                file_path=str(file_path),
                description="",
                emotion_tags_json="[]",
                content_tags_json="[]",
                is_registered=False,
                usage_count=0,
                created_at=time.time(),
            )
            session.add(record)
            session.flush()
            session.refresh(record)
            return record, True

    def _enforce_registration_limit_detailed_sync(
        self,
        session: Any,
        incoming_hash: str,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """Enforce max_reg_num with MaiBot 1/(usage_count+1) weighted eviction while protecting locked emojis."""
        cfg = self._config_manager.config.learning
        stmt = select(EmojiRecord).where(
            EmojiRecord.is_registered == True,  # noqa: E712
            EmojiRecord.is_banned == False,  # noqa: E712
            EmojiRecord.emoji_hash != incoming_hash,
        )
        registered = list(session.exec(stmt).all())
        if len(registered) < cfg.emoji_max_count:
            return True, None, None
        if not cfg.emoji_do_replace:
            return False, None, "已注册表情包数量达到上限且未开启自动替换 (emoji_do_replace=false)"
        replaceable = [rec for rec in registered if not rec.is_locked]
        if not replaceable:
            return (
                False,
                None,
                f"已注册表情包数量已达上限 ({cfg.emoji_max_count}) 且全部处于锁定保护状态，无法自动替换",
            )
        # Mirror MaiBot emoji_manager.replace_an_emoji_by_llm weighting: 1 / (usage_count + 1)
        weights = [1.0 / (max(0, int(rec.usage_count)) + 1) for rec in replaceable]
        victim = random.choices(replaceable, weights=weights, k=1)[0]
        victim.is_registered = False
        session.add(victim)
        session.flush()
        logger.info(
            "表情包注册已达上限 %d，按 1/(usage+1) 权重取消注册未锁定旧表情: %s (usage=%d)",
            cfg.emoji_max_count,
            victim.emoji_hash[:10],
            victim.usage_count,
        )
        return True, victim.emoji_hash, None

    def _enforce_registration_limit_sync(self, session: Any, incoming_hash: str) -> Tuple[bool, Optional[str]]:
        """Backward-compatible wrapper returning (allowed, evicted_hash)."""
        allowed, evicted_hash, _reason = self._enforce_registration_limit_detailed_sync(session, incoming_hash)
        return allowed, evicted_hash

    async def _index_record_axes(self, rec: EmojiRecord) -> bool:
        """Ensure all per-tag vectors for `rec` exist in the current-model v2 tag indices and prune stale tags."""
        if not self._llm.is_task_configured("embedding"):
            return False
        records = await asyncio.to_thread(self._list_registered_sync)
        indexed_any = False
        for axis in _AXES:
            rec_tags = _extract_axis_tags(rec, axis)
            if rec_tags:
                ok = await self._ensure_axis_indexed(axis, records)
                indexed_any = indexed_any or ok
            else:
                await asyncio.to_thread(self._prune_axis_tags_sync, axis, records)
        return indexed_any

    async def register_emoji(
        self,
        *,
        emoji_hash: str,
        description: str,
        emotion_tags: List[str],
        content_tags: List[str],
    ) -> Dict[str, Any]:
        """Mark a stolen emoji as registered with tags and upsert its dual-axis FAISS embeddings."""
        cleaned_desc = description.strip()
        clean_emotions = _normalize_tag_list(emotion_tags)[:12]
        clean_contents = _normalize_tag_list(content_tags)[:12]
        if not cleaned_desc and not clean_emotions:
            return {"ok": False, "error": "description 或 emotion_tags 至少需填写一项"}

        def _update_db_sync() -> Tuple[Optional[EmojiRecord], Optional[str], Optional[str]]:
            with self._db.session() as session:
                rec = session.get(EmojiRecord, emoji_hash)
                if rec is None:
                    return None, None, f"表情包 {emoji_hash!r} 不存在"
                allowed, evicted_hash, reject_reason = self._enforce_registration_limit_detailed_sync(
                    session, emoji_hash
                )
                if not allowed:
                    return None, None, reject_reason or "已注册表情包数量达到上限且无法自动替换"
                rec.description = cleaned_desc
                rec.emotion_tags_json = json.dumps(clean_emotions, ensure_ascii=False)
                rec.content_tags_json = json.dumps(clean_contents, ensure_ascii=False)
                rec.is_registered = True
                rec.is_banned = False
                rec.registered_at = time.time()
                session.add(rec)
                session.flush()
                session.refresh(rec)
                return rec, evicted_hash, None

        record, evicted_hash, err = await asyncio.to_thread(_update_db_sync)
        if err is not None or record is None:
            return {"ok": False, "error": err or "注册表情包失败"}
        if evicted_hash:
            await asyncio.to_thread(self._remove_vector_sync, evicted_hash)

        indexed = await self._index_record_axes(record)
        return {
            "ok": True,
            "emoji_hash": emoji_hash,
            "indexed": indexed,
            "evicted_hash": evicted_hash,
            "description": cleaned_desc,
            "emotion_tags": clean_emotions,
            "content_tags": clean_contents,
        }

    @staticmethod
    def _collect_live_axis_tags(records: List[EmojiRecord], axis: str) -> List[str]:
        seen: set[str] = set()
        out: List[str] = []
        for rec in records:
            for tag in _extract_axis_tags(rec, axis):
                if tag not in seen:
                    seen.add(tag)
                    out.append(tag)
        return out

    def _prune_axis_tags_sync(self, axis: str, records: List[EmojiRecord]) -> None:
        """Drop indexed tags no longer used by any currently registered emoji (handles tag edits/clearing/eviction)."""
        live_set = set(self._collect_live_axis_tags(records, axis))
        with self._index_lock:
            if self._axis_versions[axis] != _TAG_INDEX_VERSION:
                return
            idx = self._axis_indices[axis]
            tags = self._axis_tags[axis]
            if idx is None or not tags:
                return
            keep_positions = [i for i, tag in enumerate(tags) if tag in live_set]
            if len(keep_positions) == len(tags):
                return
            if not keep_positions:
                self._axis_indices[axis] = None
                self._axis_tags[axis] = []
                self._axis_dims[axis] = 0
                self._save_axis_index_sync(axis)
                return
            dim = self._axis_dims[axis]
            vecs = np.vstack([idx.reconstruct(i) for i in keep_positions])
            new_idx = faiss.IndexFlatIP(dim)
            new_idx.add(vecs)
            self._axis_indices[axis] = new_idx
            self._axis_tags[axis] = [tags[i] for i in keep_positions]
            self._save_axis_index_sync(axis)

    async def _ensure_axis_indexed(
        self,
        axis: str,
        records: List[EmojiRecord],
        *,
        force_rebuild: bool = False,
    ) -> bool:
        """Lazily build or incrementally backfill per-tag FAISS vectors for `axis` under current model signature."""
        if not self._llm.is_task_configured("embedding"):
            return False
        live_tags = self._collect_live_axis_tags(records, axis)
        if not live_tags:
            await asyncio.to_thread(self._clear_axis_index_sync, axis)
            return False

        cur_sig = self._embedding_model_signature()
        with self._index_lock:
            need_full = (
                force_rebuild
                or self._axis_versions[axis] != _TAG_INDEX_VERSION
                or self._axis_model_sigs[axis] != cur_sig
                or self._axis_indices[axis] is None
            )
            existing_set = set() if need_full else set(self._axis_tags[axis])
        if not need_full and all(t in existing_set for t in live_tags):
            if len(existing_set) > len(live_tags):
                await asyncio.to_thread(self._prune_axis_tags_sync, axis, records)
            return True

        async with self._backfill_lock:
            cur_sig = self._embedding_model_signature()
            with self._index_lock:
                need_full = (
                    force_rebuild
                    or self._axis_versions[axis] != _TAG_INDEX_VERSION
                    or self._axis_model_sigs[axis] != cur_sig
                    or self._axis_indices[axis] is None
                )
                existing_set = set() if need_full else set(self._axis_tags[axis])
            missing = live_tags if need_full else [t for t in live_tags if t not in existing_set]
            if not missing:
                if len(existing_set) > len(live_tags):
                    await asyncio.to_thread(self._prune_axis_tags_sync, axis, records)
                return True

            batch_size = max(1, min(int(self._config_manager.config.memory.embedding_batch_size), 64))
            logger.info(
                "%s表情包 %s 轴逐标签向量索引: 待计算 %d 个标签",
                "重建" if need_full else "补算",
                axis,
                len(missing),
            )
            collected_tags: List[str] = []
            collected_vecs: List[List[float]] = []
            for start in range(0, len(missing), batch_size):
                chunk = missing[start : start + batch_size]
                try:
                    vecs = await self._llm.create_embeddings("embedding", chunk)
                except Exception as exc:
                    logger.warning("计算表情包 %s 轴标签向量失败: %s", axis, exc)
                    return False
                if len(vecs) != len(chunk):
                    return False
                collected_tags.extend(chunk)
                collected_vecs.extend(vecs)

            dim_mismatch = await asyncio.to_thread(
                self._commit_axis_tag_vectors_sync,
                axis,
                collected_tags,
                collected_vecs,
                model_sig=cur_sig,
                replace_all=need_full,
            )
            if dim_mismatch and not need_full:
                # Dimension changed under the same config signature: rebuild the full live vocabulary cleanly.
                full_vecs: List[List[float]] = []
                for start in range(0, len(live_tags), batch_size):
                    chunk = live_tags[start : start + batch_size]
                    try:
                        vecs = await self._llm.create_embeddings("embedding", chunk)
                    except Exception as exc:
                        logger.warning("维度变化后重建表情包 %s 轴向量失败: %s", axis, exc)
                        return False
                    if len(vecs) != len(chunk):
                        return False
                    full_vecs.extend(vecs)
                await asyncio.to_thread(
                    self._commit_axis_tag_vectors_sync,
                    axis,
                    live_tags,
                    full_vecs,
                    model_sig=cur_sig,
                    replace_all=True,
                )
            else:
                await asyncio.to_thread(self._prune_axis_tags_sync, axis, records)
            return True

    def _clear_axis_index_sync(self, axis: str) -> None:
        with self._index_lock:
            self._axis_indices[axis] = None
            self._axis_tags[axis] = []
            self._axis_dims[axis] = 0
            self._axis_model_sigs[axis] = self._embedding_model_signature()
            self._axis_versions[axis] = _TAG_INDEX_VERSION
            self._save_axis_index_sync(axis)

    def _commit_axis_tag_vectors_sync(
        self,
        axis: str,
        tags: List[str],
        vectors: List[List[float]],
        *,
        model_sig: str,
        replace_all: bool,
    ) -> bool:
        """Persist normalized per-tag vectors; returns True if incremental append hit a dimension mismatch."""
        if not tags or len(tags) != len(vectors):
            return False
        mat = np.asarray(vectors, dtype=np.float32)
        if mat.ndim != 2 or mat.shape[1] <= 0:
            return False
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        valid_mask = np.isfinite(mat).all(axis=1) & np.isfinite(norms[:, 0]) & (norms[:, 0] > 1e-12)
        if not valid_mask.any():
            return False
        mat = mat[valid_mask] / norms[valid_mask]
        valid_tags = [t for t, ok in zip(tags, valid_mask, strict=True) if ok]
        dim = int(mat.shape[1])

        with self._index_lock:
            if replace_all or self._axis_indices[axis] is None or self._axis_versions[axis] != _TAG_INDEX_VERSION:
                new_idx = faiss.IndexFlatIP(dim)
                new_idx.add(mat)
                self._axis_indices[axis] = new_idx
                self._axis_tags[axis] = list(valid_tags)
                self._axis_dims[axis] = dim
                self._axis_model_sigs[axis] = model_sig
                self._axis_versions[axis] = _TAG_INDEX_VERSION
                self._save_axis_index_sync(axis)
                return False

            if self._axis_dims[axis] != dim:
                return True

            idx = self._axis_indices[axis]
            assert idx is not None
            existing_tags = self._axis_tags[axis]
            existing_pos = {t: i for i, t in enumerate(existing_tags)}
            to_append_vecs: List[np.ndarray] = []
            to_append_tags: List[str] = []
            replaced = False
            reconstructed: Optional[np.ndarray] = None
            for t, row in zip(valid_tags, mat, strict=True):
                if t in existing_pos:
                    if reconstructed is None:
                        reconstructed = np.vstack([idx.reconstruct(i) for i in range(idx.ntotal)])
                    reconstructed[existing_pos[t]] = row
                    replaced = True
                else:
                    existing_pos[t] = len(existing_tags) + len(to_append_tags)
                    to_append_vecs.append(row)
                    to_append_tags.append(t)
            if replaced and reconstructed is not None:
                all_vecs = np.vstack([reconstructed, *to_append_vecs]) if to_append_vecs else reconstructed
                new_idx = faiss.IndexFlatIP(dim)
                new_idx.add(all_vecs)
                self._axis_indices[axis] = new_idx
                existing_tags.extend(to_append_tags)
            elif to_append_vecs:
                idx.add(np.vstack(to_append_vecs))
                existing_tags.extend(to_append_tags)
            self._axis_model_sigs[axis] = model_sig
            self._axis_versions[axis] = _TAG_INDEX_VERSION
            self._save_axis_index_sync(axis)
            return False

    async def rebuild_index(self) -> Dict[str, Any]:
        """Rebuild both emotion and content per-tag FAISS semantic indices for all registered emojis."""
        if not self._llm.is_task_configured("embedding"):
            return {"ok": False, "error": "尚未配置 embedding 模型"}
        records = await asyncio.to_thread(self._list_registered_sync)
        if not records:
            for axis in _AXES:
                await asyncio.to_thread(self._clear_axis_index_sync, axis)
            return {"ok": True, "indexed_count": 0, "emotion_count": 0, "content_count": 0}

        counts: Dict[str, int] = {}
        for axis in _AXES:
            live_tags = self._collect_live_axis_tags(records, axis)
            if not live_tags:
                await asyncio.to_thread(self._clear_axis_index_sync, axis)
                counts[axis] = 0
                continue
            ok = await self._ensure_axis_indexed(axis, records, force_rebuild=True)
            if not ok:
                return {"ok": False, "error": f"{axis} 轴标签向量索引重建失败"}
            with self._index_lock:
                counts[axis] = len(self._axis_tags[axis])

        return {
            "ok": True,
            "indexed_count": counts.get("emotion", 0),
            "emotion_count": counts.get("emotion", 0),
            "content_count": counts.get("content", 0),
        }

    def _remove_vector_sync(self, emoji_hash: str) -> None:
        """Prune any tags that became orphaned after banning, deleting, or evicting an emoji."""
        _ = emoji_hash
        records = self._list_registered_sync()
        for axis in _AXES:
            self._prune_axis_tags_sync(axis, records)

    async def upload_emoji(
        self,
        *,
        raw_bytes: bytes,
        description: str = "",
        emotion_tags: Optional[List[str]] = None,
        content_tags: Optional[List[str]] = None,
        is_locked: bool = False,
    ) -> Dict[str, Any]:
        """Upload a local emoji image, deduplicate by SHA-256, register, and index both axes."""
        if not raw_bytes:
            return {"ok": False, "error": "图片内容为空"}
        if len(raw_bytes) > 10 * 1024 * 1024:
            return {"ok": False, "error": "单张表情包不能超过 10 MiB"}
        digest = sha256(raw_bytes).hexdigest()
        clean_emotions = _normalize_tag_list(emotion_tags or [])[:12]
        clean_contents = _normalize_tag_list(content_tags or [])[:12]
        cleaned_desc = description.strip() or "、".join(clean_emotions)

        def _store_sync() -> Tuple[Optional[EmojiRecord], Optional[str], Optional[str]]:
            ext = _detect_extension(raw_bytes)
            file_path = self._emoji_dir / f"{digest}{ext}"
            if not file_path.is_file():
                tmp = file_path.with_suffix(f"{ext}.tmp")
                tmp.write_bytes(raw_bytes)
                os.replace(tmp, file_path)
            now = time.time()
            with self._db.session() as session:
                allowed, evicted_hash, reject_reason = self._enforce_registration_limit_detailed_sync(session, digest)
                if not allowed:
                    return None, None, reject_reason or "已注册表情包数量达到上限且无法自动替换"
                rec = session.get(EmojiRecord, digest)
                if rec is None:
                    rec = EmojiRecord(
                        emoji_hash=digest,
                        file_path=str(file_path),
                        description=cleaned_desc,
                        emotion_tags_json=json.dumps(clean_emotions, ensure_ascii=False),
                        content_tags_json=json.dumps(clean_contents, ensure_ascii=False),
                        is_registered=True,
                        is_banned=False,
                        is_locked=bool(is_locked),
                        usage_count=0,
                        registered_at=now,
                        created_at=now,
                    )
                else:
                    rec.file_path = str(file_path)
                    if cleaned_desc:
                        rec.description = cleaned_desc
                    if clean_emotions:
                        rec.emotion_tags_json = json.dumps(clean_emotions, ensure_ascii=False)
                    if clean_contents:
                        rec.content_tags_json = json.dumps(clean_contents, ensure_ascii=False)
                    rec.is_registered = True
                    rec.is_banned = False
                    if is_locked:
                        rec.is_locked = True
                    rec.registered_at = now
                session.add(rec)
                session.flush()
                session.refresh(rec)
                return rec, evicted_hash, None

        rec, evicted_hash, err = await asyncio.to_thread(_store_sync)
        if err is not None or rec is None:
            return {"ok": False, "error": err or "上传表情包失败"}
        if evicted_hash:
            await asyncio.to_thread(self._remove_vector_sync, evicted_hash)
        indexed = await self._index_record_axes(rec)
        return {"ok": True, "emoji": _serialize_emoji(rec), "indexed": indexed, "evicted_hash": evicted_hash}

    async def approve_register_emoji(self, emoji_hash: str) -> Dict[str, Any]:
        """Approve/register (or unban) an existing emoji and update dual-axis FAISS indices."""
        def _approve_sync() -> Tuple[Optional[EmojiRecord], Optional[str], Optional[str]]:
            with self._db.session() as session:
                rec = session.get(EmojiRecord, emoji_hash)
                if rec is None:
                    return None, None, "表情包不存在"
                allowed, evicted_hash, reject_reason = self._enforce_registration_limit_detailed_sync(
                    session, emoji_hash
                )
                if not allowed:
                    return None, None, reject_reason or "已注册表情包数量达到上限且无法自动替换"
                rec.is_registered = True
                rec.is_banned = False
                rec.registered_at = time.time()
                session.add(rec)
                session.flush()
                session.refresh(rec)
                return rec, evicted_hash, None

        rec, evicted_hash, err = await asyncio.to_thread(_approve_sync)
        if err is not None or rec is None:
            return {"ok": False, "error": err or "表情包不存在"}
        if evicted_hash:
            await asyncio.to_thread(self._remove_vector_sync, evicted_hash)
        await self._index_record_axes(rec)
        return {"ok": True, "emoji": _serialize_emoji(rec), "evicted_hash": evicted_hash}

    async def ban_emoji(self, emoji_hash: str) -> Dict[str, Any]:
        """Mark an unlocked emoji as banned/discarded and evict it from semantic indices."""
        def _ban_sync() -> Tuple[Optional[EmojiRecord], Optional[str]]:
            with self._db.session() as session:
                rec = session.get(EmojiRecord, emoji_hash)
                if rec is None:
                    return None, "表情包不存在"
                if rec.is_locked:
                    return None, "该表情包已锁定保护，请先解锁后再禁用"
                rec.is_banned = True
                rec.is_registered = False
                session.add(rec)
                session.flush()
                session.refresh(rec)
                return rec, None

        rec, err = await asyncio.to_thread(_ban_sync)
        if err is not None or rec is None:
            return {"ok": False, "error": err or "表情包不存在"}
        await asyncio.to_thread(self._remove_vector_sync, emoji_hash)
        return {"ok": True, "emoji": _serialize_emoji(rec)}

    async def update_emoji(
        self,
        emoji_hash: str,
        *,
        description: Optional[str] = None,
        emotion_tags: Optional[List[str]] = None,
        content_tags: Optional[List[str]] = None,
        status: Optional[str] = None,
        is_locked: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update description, emotion/content tags, lock protection, and 4-state status."""

        def _patch_sync() -> Tuple[Optional[EmojiRecord], Optional[str], Optional[str]]:
            with self._db.session() as session:
                rec = session.get(EmojiRecord, emoji_hash)
                if rec is None:
                    return None, None, "表情包不存在"
                next_locked = rec.is_locked if is_locked is None else bool(is_locked)
                next_is_banned = (
                    True
                    if status == "discarded"
                    else False
                    if status in ("adopted", "known", "unknown")
                    else rec.is_banned
                )
                if status == "discarded" and rec.is_locked and is_locked is None:
                    return None, None, "该表情包已锁定保护，请先解锁后再禁用"
                if next_locked and next_is_banned:
                    return None, None, "已禁用的表情包不能启用锁定保护"
                evicted_hash: Optional[str] = None
                if status == "adopted" and (not rec.is_registered or rec.is_banned):
                    allowed, evicted_hash, reject_reason = self._enforce_registration_limit_detailed_sync(
                        session, emoji_hash
                    )
                    if not allowed:
                        return None, None, reject_reason or "已注册表情包数量达到上限且无法自动替换"
                if description is not None:
                    rec.description = description.strip()
                if emotion_tags is not None:
                    rec.emotion_tags_json = json.dumps(_normalize_tag_list(emotion_tags)[:12], ensure_ascii=False)
                if content_tags is not None:
                    rec.content_tags_json = json.dumps(_normalize_tag_list(content_tags)[:12], ensure_ascii=False)
                if status == "adopted":
                    rec.is_registered = True
                    rec.is_banned = False
                    if not rec.registered_at:
                        rec.registered_at = time.time()
                elif status == "discarded":
                    rec.is_banned = True
                    rec.is_registered = False
                elif status == "known":
                    rec.is_registered = False
                    rec.is_banned = False
                elif status == "unknown":
                    rec.is_registered = False
                    rec.is_banned = False
                    rec.description = ""
                    rec.emotion_tags_json = "[]"
                if is_locked is not None:
                    rec.is_locked = bool(is_locked)
                session.add(rec)
                session.flush()
                session.refresh(rec)
                return rec, evicted_hash, None

        rec, evicted_hash, err = await asyncio.to_thread(_patch_sync)
        if err is not None or rec is None:
            return {"ok": False, "error": err or "表情包不存在"}
        if evicted_hash:
            await asyncio.to_thread(self._remove_vector_sync, evicted_hash)
        if rec.is_registered and not rec.is_banned:
            await self._index_record_axes(rec)
        else:
            await asyncio.to_thread(self._remove_vector_sync, emoji_hash)
        return {"ok": True, "emoji": _serialize_emoji(rec), "evicted_hash": evicted_hash}

    def set_emoji_locked_sync(self, emoji_hash: str, is_locked: bool) -> Dict[str, Any]:
        """Toggle lock protection on a single emoji."""
        with self._db.session() as session:
            rec = session.get(EmojiRecord, emoji_hash)
            if rec is None:
                return {"ok": False, "error": "表情包不存在", "not_found": True}
            if is_locked and rec.is_banned:
                return {"ok": False, "error": "已禁用的表情包不能启用锁定保护"}
            rec.is_locked = bool(is_locked)
            session.add(rec)
            session.flush()
            session.refresh(rec)
            return {"ok": True, "emoji": _serialize_emoji(rec)}

    def batch_set_locked_sync(self, emoji_hashes: List[str], is_locked: bool) -> Dict[str, Any]:
        """Batch lock or unlock emojis; banned emojis are skipped when locking."""
        updated = 0
        skipped_banned = 0
        seen: set[str] = set()
        with self._db.session() as session:
            for raw_hash in emoji_hashes:
                h = str(raw_hash or "").strip()
                if not h or h in seen:
                    continue
                seen.add(h)
                rec = session.get(EmojiRecord, h)
                if rec is None:
                    continue
                if is_locked and rec.is_banned:
                    skipped_banned += 1
                    continue
                rec.is_locked = bool(is_locked)
                session.add(rec)
                updated += 1
        return {"ok": True, "updated": updated, "skipped_banned": skipped_banned, "is_locked": bool(is_locked)}

    def _list_registered_sync(self) -> List[EmojiRecord]:
        with self._db.session(auto_commit=False) as session:
            stmt = select(EmojiRecord).where(
                EmojiRecord.is_registered == True,  # noqa: E712
                EmojiRecord.is_banned == False,  # noqa: E712
            )
            return list(session.exec(stmt).all())

    def get_known_descriptions_by_hashes_sync(self, emoji_hashes: List[str]) -> Dict[str, str]:
        """Return known non-empty descriptions for inbound emoji hashes (used to avoid re-sending images)."""
        cleaned = [h.strip() for h in emoji_hashes if h and h.strip()]
        if not cleaned:
            return {}
        with self._db.session(auto_commit=False) as session:
            stmt = select(EmojiRecord).where(EmojiRecord.emoji_hash.in_(cleaned))  # type: ignore[union-attr]
            out: Dict[str, str] = {}
            for rec in session.exec(stmt).all():
                desc = (rec.description or "").strip()
                if not desc:
                    emo = _normalize_tag_list(json.loads(rec.emotion_tags_json or "[]"))
                    cnt = _normalize_tag_list(json.loads(rec.content_tags_json or "[]"))
                    parts = [p for p in ("、".join(emo), "、".join(cnt)) if p]
                    desc = "；".join(parts)
                if desc:
                    out[rec.emoji_hash] = desc
            return out

    def _score_axis_tags_sync(
        self,
        axis: str,
        query_tokens: List[str],
        query_vecs: List[List[float]],
        records: List[EmojiRecord],
    ) -> Tuple[Optional[Dict[str, float]], set[str], bool]:
        """Score registered emojis on one axis via per-query-token affine calibration and coverage ranking.

        Returns (emoji_scores, admitted_hashes, dim_mismatch).
        """
        valid_queries: List[Tuple[str, np.ndarray]] = []
        for q_tok, qv in zip(query_tokens, query_vecs, strict=True):
            arr = np.asarray(qv, dtype=np.float32).reshape(1, -1)
            norm = float(np.linalg.norm(arr))
            if not isfinite(norm) or norm <= 1e-12:
                continue
            valid_queries.append((q_tok, arr / norm))
        if not valid_queries:
            return None, set(), False

        q_dim = int(valid_queries[0][1].shape[1])
        per_tok_raw_maps: List[Tuple[str, Dict[str, float]]] = []
        with self._index_lock:
            idx = self._axis_indices[axis]
            tags = list(self._axis_tags[axis])
            idx_dim = self._axis_dims[axis]
            idx_ver = self._axis_versions[axis]
            if idx is None or idx.ntotal == 0 or idx_ver != _TAG_INDEX_VERSION:
                return None, set(), False
            if idx_dim != q_dim:
                return None, set(), True
            for q_tok, q_arr in valid_queries:
                raw_s, raw_i = idx.search(q_arr, idx.ntotal)
                tok_raw: Dict[str, float] = {}
                for score, pos in zip(raw_s[0], raw_i[0], strict=True):
                    p = int(pos)
                    if 0 <= p < len(tags):
                        tok_raw[tags[p]] = float(score)
                if tok_raw:
                    per_tok_raw_maps.append((q_tok, tok_raw))

        if not per_tok_raw_maps:
            return None, set(), False

        # Restrict background distribution strictly to tags present on live registered emojis.
        indexed_tag_set = set(per_tok_raw_maps[0][1].keys())
        live_tag_set: set[str] = set()
        emoji_tags_map: Dict[str, List[str]] = {}
        for rec in records:
            rtags = [t for t in _extract_axis_tags(rec, axis) if t in indexed_tag_set]
            if rtags:
                emoji_tags_map[rec.emoji_hash] = rtags
                live_tag_set.update(rtags)
        if not emoji_tags_map:
            return None, set(), False

        m = len(per_tok_raw_maps)
        per_emoji_cals: Dict[str, List[float]] = {h: [] for h in emoji_tags_map}
        per_emoji_raws: Dict[str, List[float]] = {h: [] for h in emoji_tags_map}
        single_tok_cal_map: Optional[Dict[str, float]] = None

        for q_tok, tok_raw in per_tok_raw_maps:
            live_sims = [tok_raw[t] for t in live_tag_set if t in tok_raw]
            if len(live_sims) >= _AFFINE_MIN_VOCAB:
                bg_med = float(np.median(np.asarray(live_sims, dtype=np.float32)))
                bg_med = max(0.0, min(bg_med, 0.85))
            else:
                bg_med = 0.0
            denom = max(1.0 - bg_med, 1e-6)
            q_low = q_tok.lower()
            cal_map: Dict[str, float] = {}
            for t in live_tag_set:
                raw_s = tok_raw[t]
                if t.lower() == q_low or raw_s >= 0.995:
                    cal_map[t] = 1.0
                else:
                    cal_map[t] = (raw_s - bg_med) / denom
            if m == 1:
                single_tok_cal_map = cal_map
            for h, rtags in emoji_tags_map.items():
                best_tag = max(rtags, key=lambda t: (cal_map[t], tok_raw[t]))
                per_emoji_cals[h].append(cal_map[best_tag])
                per_emoji_raws[h].append(tok_raw[best_tag])

        axis_scores: Dict[str, float] = {}
        admitted: set[str] = set()
        for h, rtags in emoji_tags_map.items():
            cals = per_emoji_cals[h]
            raws = per_emoji_raws[h]
            best_idx = max(range(m), key=lambda k: (cals[k], raws[k]))
            best_cal = cals[best_idx]
            best_raw = raws[best_idx]
            if m == 1 and single_tok_cal_map is not None:
                best_tag = max(rtags, key=lambda t: (single_tok_cal_map[t], per_tok_raw_maps[0][1][t]))
                other_cals = [max(0.0, single_tok_cal_map[t]) for t in rtags if t != best_tag]
                tie_bonus = (0.02 * (sum(other_cals) / len(other_cals))) if other_cals else 0.0
                axis_scores[h] = min(1.0, best_cal + tie_bonus)
            else:
                mean_cal = sum(max(0.0, c) for c in cals) / m
                axis_scores[h] = min(1.0, 0.60 * best_cal + 0.40 * mean_cal)
            if best_cal >= _MIN_CALIBRATED_SCORE and best_raw >= _MIN_RAW_COSINE_SCORE:
                admitted.add(h)
        return axis_scores, admitted, False

    async def _score_registered_emojis(
        self,
        *,
        emotion: str = "",
        content: str = "",
    ) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, EmojiRecord], str]:
        """Score registered emojis via affine-calibrated per-tag cosine (or strict-intersection Levenshtein).

        Returns (all_scores, eligible_scores, by_hash, mode).
        """
        queries = {axis: text.strip() for axis, text in (("emotion", emotion), ("content", content)) if text.strip()}
        if not queries:
            return {}, {}, {}, "empty"
        records = await asyncio.to_thread(self._list_registered_sync)
        if not records:
            return {}, {}, {}, "empty"
        by_hash = {rec.emoji_hash: rec for rec in records}

        if self._llm.is_task_configured("embedding"):
            axes_ready = True
            for axis in queries:
                if not await self._ensure_axis_indexed(axis, records):
                    axes_ready = False
                    break
            if axes_ready:
                try:
                    axis_tokens: Dict[str, List[str]] = {}
                    flat_texts: List[str] = []
                    for axis, q_text in queries.items():
                        toks = _split_query_tags(q_text) or [q_text]
                        axis_tokens[axis] = toks
                        flat_texts.extend(toks)
                    flat_vecs = await self._llm.create_embeddings("embedding", flat_texts)
                    if len(flat_vecs) == len(flat_texts):
                        axis_q_vecs: Dict[str, List[List[float]]] = {}
                        cursor = 0
                        for axis in queries:
                            cnt = len(axis_tokens[axis])
                            axis_q_vecs[axis] = flat_vecs[cursor : cursor + cnt]
                            cursor += cnt

                        for attempt in range(2):
                            totals: Optional[Dict[str, float]] = None
                            eligible_set: Optional[set[str]] = None
                            rebuild_needed: List[str] = []
                            valid_axes = True
                            for axis in queries:
                                ax_scores, ax_admitted, dim_mismatch = await asyncio.to_thread(
                                    self._score_axis_tags_sync,
                                    axis,
                                    axis_tokens[axis],
                                    axis_q_vecs[axis],
                                    records,
                                )
                                if dim_mismatch:
                                    rebuild_needed.append(axis)
                                    valid_axes = False
                                    continue
                                if not ax_scores:
                                    valid_axes = False
                                    break
                                if totals is None:
                                    totals = dict(ax_scores)
                                    eligible_set = set(ax_admitted)
                                else:
                                    totals = {h: totals[h] + ax_scores[h] for h in totals if h in ax_scores}
                                    assert eligible_set is not None
                                    eligible_set &= ax_admitted
                            if rebuild_needed and attempt == 0:
                                for ax_rb in rebuild_needed:
                                    await self._ensure_axis_indexed(ax_rb, records, force_rebuild=True)
                                continue
                            if valid_axes and totals:
                                avg_scores = {h: total / len(queries) for h, total in totals.items()}
                                eligible_scores = {
                                    h: avg_scores[h] for h in (eligible_set or set()) if h in avg_scores
                                }
                                return avg_scores, eligible_scores, by_hash, "dual_axis_cosine"
                            break
                except Exception as exc:
                    logger.warning("表情包双轴语义向量检索失败，回退标签编辑距离匹配: %s", exc)

        # Offline fallback: strict intersection across every requested axis (empty first axis stays empty).
        totals_lex: Optional[Dict[str, float]] = None
        eligible_lex: Optional[set[str]] = None
        for axis, text in queries.items():
            axis_lex, axis_admitted = await asyncio.to_thread(_levenshtein_axis_scores, text, by_hash, axis)
            if not axis_lex:
                return {}, {}, by_hash, "lexical_empty"
            if totals_lex is None:
                totals_lex = dict(axis_lex)
                eligible_lex = axis_admitted
            else:
                totals_lex = {h: totals_lex[h] + axis_lex[h] for h in totals_lex if h in axis_lex}
                assert eligible_lex is not None
                eligible_lex &= axis_admitted
                if not totals_lex:
                    return {}, {}, by_hash, "lexical_empty"
        if not totals_lex:
            return {}, {}, by_hash, "lexical_empty"
        avg_lex = {h: total / len(queries) for h, total in totals_lex.items()}
        eligible_lex_scores = {h: avg_lex[h] for h in (eligible_lex or set()) if h in avg_lex}
        return avg_lex, eligible_lex_scores, by_hash, "levenshtein"

    async def match_emoji(
        self,
        *,
        emotion: str = "",
        content: str = "",
        rng: Optional[random.Random] = None,
    ) -> Optional[Dict[str, Any]]:
        """Select one registered emoji from calibrated eligible candidates, or None if no confident match exists."""
        _all_scores, eligible_scores, by_hash, mode = await self._score_registered_emojis(
            emotion=emotion,
            content=content,
        )
        if not eligible_scores:
            return None
        selected_hash = select_emoji_match(
            eligible_scores,
            by_hash,
            time.time(),
            list(self.recent_emoji_hashes),
            score_window=_CALIBRATED_SCORE_WINDOW,
            temperature=_CALIBRATED_TEMPERATURE,
            rng=rng,
        )
        rec = by_hash[selected_hash]
        return {
            "emoji_hash": rec.emoji_hash,
            "description": rec.description,
            "emotion_tags": json.loads(rec.emotion_tags_json or "[]"),
            "content_tags": json.loads(rec.content_tags_json or "[]"),
            "score": round(eligible_scores[selected_hash], 4),
            "usage_count": rec.usage_count,
            "mode": mode,
        }

    async def search_emoji(
        self,
        query: str = "",
        *,
        emotion: str = "",
        content: str = "",
        limit: int = 5,
        rng: Optional[random.Random] = None,
    ) -> Dict[str, Any]:
        """Dual-axis semantic search returning top candidates plus calibrated selected_hash (empty if below floor)."""
        merged_emo_tokens: List[str] = []
        seen_emo: set[str] = set()
        for src_text in (emotion, query):
            for tok in _split_query_tags(src_text):
                low = tok.lower()
                if low not in seen_emo:
                    seen_emo.add(low)
                    merged_emo_tokens.append(tok)
        eff_emotion = " ".join(merged_emo_tokens).strip()
        eff_content = content.strip()
        if not eff_emotion and not eff_content:
            return {"ok": False, "error": "query / emotion / content 至少填写一项", "hits": []}
        bounded = max(1, min(int(limit), 20))
        all_scores, eligible_scores, by_hash, mode = await self._score_registered_emojis(
            emotion=eff_emotion,
            content=eff_content,
        )
        if not all_scores:
            return {
                "ok": True,
                "query": eff_emotion or eff_content,
                "emotion": eff_emotion,
                "content": eff_content,
                "mode": mode,
                "matched": False,
                "selected_hash": "",
                "hits": [],
            }
        selected_hash = (
            select_emoji_match(
                eligible_scores,
                by_hash,
                time.time(),
                list(self.recent_emoji_hashes),
                score_window=_CALIBRATED_SCORE_WINDOW,
                temperature=_CALIBRATED_TEMPERATURE,
                rng=rng,
            )
            if eligible_scores
            else ""
        )
        ranked = sorted(all_scores.items(), key=lambda item: item[1], reverse=True)
        hits = [
            {
                "emoji_hash": by_hash[h].emoji_hash,
                "description": by_hash[h].description,
                "emotion_tags": json.loads(by_hash[h].emotion_tags_json or "[]"),
                "content_tags": json.loads(by_hash[h].content_tags_json or "[]"),
                "score": round(score, 4),
                "eligible": h in eligible_scores,
                "usage_count": by_hash[h].usage_count,
            }
            for h, score in ranked[:bounded]
        ]
        return {
            "ok": True,
            "query": eff_emotion or eff_content,
            "emotion": eff_emotion,
            "content": eff_content,
            "mode": mode,
            "matched": bool(selected_hash),
            "selected_hash": selected_hash,
            "hits": hits,
        }

    def load_emoji_bytes_sync(
        self,
        emoji_hash: str,
        *,
        require_registered: bool = False,
    ) -> Optional[Tuple[EmojiRecord, bytes]]:
        """Read-only load of emoji bytes; does not mutate usage_count or recent cooldown until transport ack."""
        with self._db.session(auto_commit=False) as session:
            rec = session.get(EmojiRecord, emoji_hash)
            if rec is None or not rec.file_path:
                return None
            if require_registered and (not rec.is_registered or rec.is_banned):
                return None
            path = Path(rec.file_path)
            if not path.is_file():
                return None
            raw = path.read_bytes()
            return EmojiRecord.model_validate(rec.model_dump()), raw

    def record_emoji_sent_sync(self, emoji_hash: str) -> None:
        """Update usage_count, last_used_at, and recent cooldown window strictly after confirmed send."""
        with self._db.session() as session:
            rec = session.get(EmojiRecord, emoji_hash)
            if rec is None:
                return
            rec.usage_count += 1
            rec.last_used_at = time.time()
            session.add(rec)
        self.recent_emoji_hashes.append(emoji_hash)

    def get_emoji_file_path_sync(self, emoji_hash: str) -> Optional[Path]:
        with self._db.session(auto_commit=False) as session:
            rec = session.get(EmojiRecord, emoji_hash)
            if rec is None or not rec.file_path:
                return None
            path = Path(rec.file_path)
            return path if path.is_file() else None

    def list_emojis_sync(
        self,
        *,
        status: str = "all",
        fmt: str = "all",
        locked: str = "all",
        search: str = "",
        sort_by: str = "created",
        sort_order: str = "desc",
        page: int = 1,
        page_size: int = 100,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        res = self.query_emojis_sync(
            status=status,
            fmt=fmt,
            locked=locked,
            search=search,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=limit if limit is not None else page_size,
        )
        return res["items"]

    def query_emojis_sync(
        self,
        *,
        status: str = "all",
        fmt: str = "all",
        locked: str = "all",
        search: str = "",
        sort_by: str = "created",
        sort_order: str = "desc",
        page: int = 1,
        page_size: int = 48,
    ) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            rows = list(session.exec(select(EmojiRecord)).all())

        kw = search.strip().lower()
        fmt_clean = fmt.strip().lower()
        locked_clean = locked.strip().lower()
        filtered: List[EmojiRecord] = []
        for r in rows:
            st = _emoji_status_of(r)
            if status in ("adopted", "registered") and st != "adopted":
                continue
            elif status == "known" and st != "known":
                continue
            elif status == "unknown" and st != "unknown":
                continue
            elif status == "pending" and st not in ("known", "unknown"):
                continue
            elif status == "discarded" and st != "discarded":
                continue
            if locked_clean == "locked" and not r.is_locked:
                continue
            elif locked_clean == "unlocked" and r.is_locked:
                continue
            if fmt_clean and fmt_clean != "all" and _emoji_format_of(r) != fmt_clean:
                continue
            if kw:
                hay = f"{r.description} {r.emotion_tags_json} {r.content_tags_json} {r.emoji_hash}".lower()
                if kw not in hay:
                    continue
            filtered.append(r)

        reverse = sort_order.lower() != "asc"
        if sort_by == "usage":
            filtered.sort(key=lambda r: (r.usage_count, r.created_at), reverse=reverse)
        elif sort_by == "last_used":
            filtered.sort(key=lambda r: (r.last_used_at or 0.0, r.created_at), reverse=reverse)
        elif sort_by == "registered":
            filtered.sort(key=lambda r: (r.registered_at or r.created_at, r.created_at), reverse=reverse)
        else:
            filtered.sort(key=lambda r: r.created_at, reverse=reverse)

        total = len(filtered)
        bounded_size = max(1, min(int(page_size), 500))
        bounded_page = max(1, int(page))
        start = (bounded_page - 1) * bounded_size
        page_rows = filtered[start : start + bounded_size]
        return {
            "items": [_serialize_emoji(r) for r in page_rows],
            "total": total,
            "page": bounded_page,
            "page_size": bounded_size,
        }

    def delete_emoji_detailed_sync(self, emoji_hash: str, *, allow_locked: bool = False) -> Dict[str, Any]:
        with self._db.session() as session:
            rec = session.get(EmojiRecord, emoji_hash)
            if rec is None:
                return {"ok": False, "error": "表情包不存在", "not_found": True}
            if rec.is_locked and not allow_locked:
                return {"ok": False, "error": "该表情包已锁定保护，请先解锁后再删除", "locked": True}
            file_path = Path(rec.file_path) if rec.file_path else None
            session.delete(rec)
        if file_path is not None:
            file_path.unlink(missing_ok=True)
        self._remove_vector_sync(emoji_hash)
        return {"ok": True}

    def delete_emoji_sync(self, emoji_hash: str, *, allow_locked: bool = False) -> bool:
        return bool(self.delete_emoji_detailed_sync(emoji_hash, allow_locked=allow_locked).get("ok"))

    def batch_delete_emojis_detailed_sync(
        self,
        emoji_hashes: List[str],
        *,
        allow_locked: bool = False,
    ) -> Dict[str, int]:
        deleted = 0
        skipped_locked = 0
        for h in emoji_hashes:
            res = self.delete_emoji_detailed_sync(h, allow_locked=allow_locked)
            if res.get("ok"):
                deleted += 1
            elif res.get("locked"):
                skipped_locked += 1
        return {"deleted": deleted, "skipped_locked": skipped_locked}

    def batch_delete_emojis_sync(self, emoji_hashes: List[str], *, allow_locked: bool = False) -> int:
        return self.batch_delete_emojis_detailed_sync(emoji_hashes, allow_locked=allow_locked)["deleted"]

    def cleanup_expired_cache_sync(
        self,
        *,
        retention_days: Optional[int] = None,
        no_file_retention_days: Optional[int] = None,
    ) -> int:
        """Delete unregistered expired emoji cache records and stale no-file DB records (skipping locked ones)."""
        learn_cfg = self._config_manager.config.learning
        days = learn_cfg.emoji_retention_days if retention_days is None else retention_days
        no_file_days = (
            learn_cfg.emoji_no_file_record_retention_days
            if no_file_retention_days is None
            else no_file_retention_days
        )
        now = time.time()
        cutoff = now - max(1, int(days)) * 86400.0
        no_file_cutoff = now - max(1, int(no_file_days)) * 86400.0
        expired_hashes: List[str] = []
        with self._db.session(auto_commit=False) as session:
            stmt = select(EmojiRecord).where(
                EmojiRecord.is_registered == False,  # noqa: E712
                EmojiRecord.is_banned == False,  # noqa: E712
                EmojiRecord.is_locked == False,  # noqa: E712
            )
            for rec in session.exec(stmt).all():
                last_touch = max(rec.created_at or 0.0, rec.last_used_at or 0.0)
                has_file = bool(rec.file_path and Path(rec.file_path).is_file())
                if has_file and last_touch < cutoff:
                    expired_hashes.append(rec.emoji_hash)
                elif not has_file and last_touch < no_file_cutoff:
                    expired_hashes.append(rec.emoji_hash)
        removed = self.batch_delete_emojis_sync(expired_hashes)
        if removed > 0:
            logger.info(
                "未注册表情包缓存清理完成: 删除 %d 条（缓存保留 %d 天 / 无文件记录保留 %d 天）",
                removed,
                days,
                no_file_days,
            )
        return removed

    def stats_sync(self) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            all_rows = list(session.exec(select(EmojiRecord)).all())
        counts = {"adopted": 0, "known": 0, "unknown": 0, "discarded": 0}
        formats: Dict[str, int] = {}
        cutoff_7d = time.time() - 7 * 86400
        recent_7d = 0
        locked_count = 0
        for r in all_rows:
            counts[_emoji_status_of(r)] += 1
            if r.is_locked:
                locked_count += 1
            f = _emoji_format_of(r)
            formats[f] = formats.get(f, 0) + 1
            if r.created_at >= cutoff_7d:
                recent_7d += 1
        return {
            "total": len(all_rows),
            "registered": counts["adopted"],
            "pending": counts["known"] + counts["unknown"],
            "adopted": counts["adopted"],
            "known": counts["known"],
            "unknown": counts["unknown"],
            "discarded": counts["discarded"],
            "locked": locked_count,
            "recent_7d": recent_7d,
            "formats": formats,
            "indexed_vectors": int(self._axis_indices["emotion"].ntotal) if self._axis_indices["emotion"] is not None else 0,
            "emotion_vectors": int(self._axis_indices["emotion"].ntotal) if self._axis_indices["emotion"] is not None else 0,
            "content_vectors": int(self._axis_indices["content"].ntotal) if self._axis_indices["content"] is not None else 0,
            "index_dimension": self._axis_dims["emotion"],
        }
