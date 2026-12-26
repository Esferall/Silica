"""Image fetcher, bounded disk cache, and MaiBot-aligned visual normalization."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from PIL import Image, ImageOps
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
from uuid import uuid4

import aiohttp
import asyncio
import base64
import os
import time

from maibot_mcp.core.config import ConfigManager, VisualConfig
from maibot_mcp.core.logging import get_logger
from maibot_mcp.onebot.models import InboundEvent, InboundImage

logger = get_logger("media.images")

QUALITY_MAX_SIDE = {
    "normal": 512,
    "high": 1024,
}
# Exact side cap from MaiBot/src/maisaka/visual/emoji_image_cache.py
EMOJI_MAX_SIDE = 256


@dataclass(frozen=True)
class ImageAsset:
    sha256: str
    mime_type: str
    base64_data: str
    width: int
    height: int
    local_path: str
    byte_size: int


class ImagePipeline:
    """Downloads, caches, and resizes inbound images for MCP ImageContent delivery."""

    def __init__(
        self,
        config_manager: ConfigManager,
        cache_dir: Path,
        *,
        max_cache_bytes: int = 256 * 1024 * 1024,
    ) -> None:
        self._config_manager = config_manager
        self._cache_dir = cache_dir.resolve()
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._max_cache_bytes = max_cache_bytes
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._mem_cache: OrderedDict[Tuple[str, str, str], ImageAsset] = OrderedDict()
        self._inflight: Dict[Tuple[str, str, str], asyncio.Task[Optional[ImageAsset]]] = {}

    @property
    def cfg(self) -> VisualConfig:
        return self._config_manager.config.visual

    async def close(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    @staticmethod
    def _apply_asset_to_image(img: InboundImage, asset: ImageAsset) -> None:
        img.sha256 = asset.sha256
        img.local_path = asset.local_path
        img.mime_type = asset.mime_type

    @staticmethod
    def _source_cache_key(img: InboundImage, quality: str) -> Optional[Tuple[str, str, str]]:
        if img.sha256:
            return ("sha", img.sha256, quality)
        if img.local_path:
            return ("path", str(Path(img.local_path).resolve()), quality)
        if img.url:
            return ("url", img.url, quality)
        return None

    def _get_mem_cached(self, key: Tuple[str, str, str]) -> Optional[ImageAsset]:
        asset = self._mem_cache.get(key)
        if asset is not None:
            self._mem_cache.move_to_end(key)
        return asset

    def _put_mem_cached(self, key: Tuple[str, str, str], asset: ImageAsset) -> None:
        self._mem_cache[key] = asset
        self._mem_cache.move_to_end(key)
        while len(self._mem_cache) > 64:
            self._mem_cache.popitem(last=False)

    async def prewarm_event_images(self, event: InboundEvent) -> None:
        """Pre-fetch and normalize inbound images into RAM/disk cache during the debounce window."""
        if event.is_self or not event.images or not self.cfg.pass_images_to_mcp:
            return
        await self.prepare_for_mcp(event.images)

    async def prepare_for_mcp(
        self,
        images: List[InboundImage],
        *,
        respect_visual_style: bool = True,
    ) -> List[Tuple[InboundImage, ImageAsset]]:
        """Fetch and normalize up to visual.max_image_num latest images concurrently for MCP ImageContent."""
        if not self.cfg.pass_images_to_mcp or not images:
            return []
        if respect_visual_style:
            style = self.cfg.visual_style
            if style == "disable":
                return []
            filtered = [img for img in images if (img.is_emoji if style == "only_emoji" else True)]
        else:
            filtered = list(images)
        if not filtered:
            return []
        # Keep the latest max_image_num images (mirroring MaiBot message_limiter.py)
        selected = filtered[-self.cfg.max_image_num :]
        fetched = await asyncio.gather(
            *(self.fetch_and_normalize(img) for img in selected),
            return_exceptions=True,
        )
        results: List[Tuple[InboundImage, ImageAsset]] = []
        for img, outcome in zip(selected, fetched, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning("图片预处理失败 (%s): %s", img.url or img.file_id, outcome)
                continue
            if outcome is not None:
                results.append((img, outcome))
        return results

    async def fetch_and_normalize(self, img: InboundImage) -> Optional[ImageAsset]:
        quality = "emoji256" if img.is_emoji else self.cfg.image_quality
        if img.sha256:
            cached_sha = self._get_mem_cached(("sha", img.sha256, quality))
            if cached_sha is not None:
                self._apply_asset_to_image(img, cached_sha)
                return cached_sha

        key = self._source_cache_key(img, quality)
        if key is not None:
            cached_src = self._get_mem_cached(key)
            if cached_src is not None:
                self._apply_asset_to_image(img, cached_src)
                return cached_src
            inflight = self._inflight.get(key)
            if inflight is not None:
                asset = await asyncio.shield(inflight)
                if asset is not None:
                    self._apply_asset_to_image(img, asset)
                return asset

        async def _worker() -> Optional[ImageAsset]:
            res = await self._fetch_and_normalize_uncached(img, quality)
            if res is not None:
                self._put_mem_cached(("sha", res.sha256, quality), res)
                if key is not None:
                    self._put_mem_cached(key, res)
            return res

        if key is None:
            asset = await _worker()
            if asset is not None:
                self._apply_asset_to_image(img, asset)
            return asset

        task = asyncio.create_task(_worker())
        self._inflight[key] = task
        try:
            asset = await asyncio.shield(task)
        finally:
            if self._inflight.get(key) is task:
                self._inflight.pop(key, None)
        if asset is not None:
            self._apply_asset_to_image(img, asset)
        return asset

    async def _fetch_and_normalize_uncached(self, img: InboundImage, quality: str) -> Optional[ImageAsset]:
        if img.sha256 and img.local_path:
            cached = Path(img.local_path)
            if cached.is_file() and cached.resolve().parent == self._cache_dir:
                return await asyncio.to_thread(self._load_existing_cached_sync, cached, img.sha256)
        raw: Optional[bytes] = None
        if img.local_path and Path(img.local_path).is_file():
            raw = await asyncio.to_thread(Path(img.local_path).read_bytes)
        elif img.url:
            raw = await self._download_bytes(img.url)
        if not raw:
            return None
        if (
            self.cfg.handle_oversized_images
            and self.cfg.oversized_image_handle_method == "discard"
            and len(raw) > int(self.cfg.max_image_size_mb * 1024 * 1024)
        ):
            logger.info("图片体积 %.2f MiB 超出上限且策略为 discard，已丢弃", len(raw) / (1024 * 1024))
            return None
        return await asyncio.to_thread(
            self._normalize_and_cache_sync,
            raw,
            quality,
            int(self.cfg.max_image_size_mb * 1024 * 1024),
            self.cfg.handle_oversized_images,
        )

    @staticmethod
    def _load_existing_cached_sync(cached_path: Path, original_sha256: str) -> ImageAsset:
        out_bytes = cached_path.read_bytes()
        with Image.open(BytesIO(out_bytes)) as cached_img:
            width, height = cached_img.size
        os.utime(cached_path, None)
        return ImageAsset(
            sha256=original_sha256,
            mime_type="image/jpeg",
            base64_data=base64.b64encode(out_bytes).decode("ascii"),
            width=width,
            height=height,
            local_path=str(cached_path),
            byte_size=len(out_bytes),
        )

    async def _download_bytes(self, url: str) -> Optional[bytes]:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            logger.warning("跳过非 HTTP/HTTPS 图片链接: %s", url)
            return None
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession()
        max_download = int(max(32.0, self.cfg.max_image_size_mb * 2) * 1024 * 1024)
        timeout = aiohttp.ClientTimeout(total=15.0)
        async with self._http_session.get(url, timeout=timeout) as resp:
            if resp.status >= 400:
                logger.warning("下载图片失败 (%s): %s", resp.status, url)
                return None
            chunks = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                chunks.extend(chunk)
                if len(chunks) > max_download:
                    logger.warning("图片体积超过下载上限，已中止: %s", url)
                    return None
            return bytes(chunks)

    def _normalize_and_cache_sync(
        self,
        raw: bytes,
        quality: str,
        max_bytes: int,
        handle_oversized: bool,
    ) -> Optional[ImageAsset]:
        digest = sha256(raw).hexdigest()
        max_side = EMOJI_MAX_SIDE if quality == "emoji256" else QUALITY_MAX_SIDE.get(quality, 512)
        cached_path = self._cache_dir / f"{digest}_{max_side}.jpg"
        if cached_path.is_file():
            out_bytes = cached_path.read_bytes()
            with Image.open(BytesIO(out_bytes)) as cached_img:
                width, height = cached_img.size
            os.utime(cached_path, None)
            return ImageAsset(
                sha256=digest,
                mime_type="image/jpeg",
                base64_data=base64.b64encode(out_bytes).decode("ascii"),
                width=width,
                height=height,
                local_path=str(cached_path),
                byte_size=len(out_bytes),
            )

        with Image.open(BytesIO(raw)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            width, height = img.size
            longest = max(width, height)
            if longest > max_side:
                scale = max_side / float(longest)
                new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
                img = img.resize(new_size, Image.Resampling.LANCZOS)
                width, height = img.size

            out_bytes = self._encode_jpeg_bounded(img, max_bytes=max_bytes, handle_oversized=handle_oversized)
            if out_bytes is None:
                return None

        tmp = cached_path.with_name(f".{cached_path.name}.{uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(out_bytes)
            os.replace(tmp, cached_path)
        except OSError:
            tmp.unlink(missing_ok=True)
            if not cached_path.is_file():
                raise
        self._evict_cache_if_needed()
        return ImageAsset(
            sha256=digest,
            mime_type="image/jpeg",
            base64_data=base64.b64encode(out_bytes).decode("ascii"),
            width=width,
            height=height,
            local_path=str(cached_path),
            byte_size=len(out_bytes),
        )

    @staticmethod
    def _encode_jpeg_bounded(img: Image.Image, *, max_bytes: int, handle_oversized: bool) -> Optional[bytes]:
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            return data
        if not handle_oversized:
            return None
        current = img
        for quality in (75, 60, 45, 35):
            buf = BytesIO()
            current.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return data
            w, h = current.size
            if max(w, h) > 256:
                current = current.resize((max(1, int(w * 0.75)), max(1, int(h * 0.75))), Image.Resampling.LANCZOS)
        return data if len(data) <= max_bytes else None

    def _evict_cache_if_needed(self) -> None:
        files = [p for p in self._cache_dir.glob("*") if p.is_file() and not p.name.endswith(".tmp")]
        total = sum(p.stat().st_size for p in files)
        if total <= self._max_cache_bytes:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for path in files:
            if total <= int(self._max_cache_bytes * 0.8):
                break
            try:
                size = path.stat().st_size
                path.unlink(missing_ok=True)
                total -= size
            except OSError:
                continue

    def cleanup_expired_cache_sync(self, *, retention_days: Optional[int] = None) -> int:
        """Delete cached media images whose last access/mtime exceeds retention_days."""
        days = self.cfg.image_cache_retention_days if retention_days is None else retention_days
        cutoff = time.time() - max(1, int(days)) * 86400.0
        removed = 0
        if not self._cache_dir.is_dir():
            return 0
        for path in self._cache_dir.glob("*"):
            if not path.is_file() or path.name.endswith(".tmp"):
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        if removed > 0:
            self._mem_cache.clear()
            logger.info("图片缓存清理完成: 删除 %d 个超过 %d 天的缓存文件", removed, days)
        return removed
