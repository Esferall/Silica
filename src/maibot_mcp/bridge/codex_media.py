"""Bounded previews of files returned by authorized MaiBot tools."""
from __future__ import annotations

import io
import math
import threading
from pathlib import Path
from typing import Any

from PIL import Image
import pypdfium2 as pdfium

from maibot_mcp.core.local_dir_security import is_link_or_junction

_PDF_LOCK = threading.Lock()  # PDFium is not thread safe, even across documents.
_MAX_BYTES = 12 * 1024 * 1024
_IMAGES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
_AUDIO = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".opus": "audio/ogg",
          ".m4a": "audio/mp4", ".flac": "audio/flac", ".aac": "audio/aac"}


def _png(image: Image.Image) -> tuple[bytes, str]:
    image.thumbnail((1600, 1600))
    stream = io.BytesIO()
    image.convert("RGB").save(stream, format="PNG")
    return stream.getvalue(), "image/png"


def _pdf_page(raw: bytes, page: int, meta: dict[str, Any]) -> tuple[bytes, str]:
    with _PDF_LOCK, pdfium.PdfDocument(raw) as doc:
        meta.update(page=page, pages=len(doc))
        if not 1 <= page <= len(doc):
            raise ValueError("PDF 页码超出范围")
        sheet = doc[page - 1]
        try:
            extent = max(sheet.get_size())
            if not math.isfinite(extent) or extent <= 0:
                raise ValueError("无效 PDF 页面")
            bitmap = sheet.render(scale=min(2.0, 1600 / extent))
            try:
                return _png(bitmap.to_pil())
            finally:
                bitmap.close()
        finally:
            sheet.close()


def preview(value: Any, roots: tuple[Path, ...], meta: dict[str, Any], *, page: int = 1,
            audio: bool = False, voice_only: bool = False) -> tuple[bytes, str] | None:
    """Never accept a model-supplied path as authority. Roots are selected per tool."""
    if not isinstance(value, str) or not Path(value).is_absolute():
        return None
    try:
        source = Path(value)
        root = next((r for r in roots if source.is_relative_to(r.absolute())), None)
        if root is None or is_link_or_junction(root):
            return None
        current = root.absolute()
        for part in source.relative_to(current).parts:
            current /= part
            if part == ".." or is_link_or_junction(current):
                return None
        path = source.resolve(strict=True)
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            return None
        suffix = path.suffix.lower()
        if voice_only and suffix not in _AUDIO:
            return None
        if path.stat().st_size > _MAX_BYTES:
            meta["note"] = "媒体超过 12 MiB，仅返回元数据。"
            return None
        with path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if not raw or len(raw) > _MAX_BYTES:
            return None
        if suffix in _IMAGES:
            return raw, _IMAGES[suffix]
        if suffix in _AUDIO:
            if audio:
                return raw, _AUDIO[suffix]
            meta["note"] = "当前模型不支持音频输入。"
        elif suffix == ".pdf":
            return _pdf_page(raw, page, meta)
        elif suffix in {".bmp", ".gif", ".tif", ".tiff"}:
            with Image.open(io.BytesIO(raw), formats=["BMP", "GIF", "TIFF"]) as image:
                if image.width * image.height > 24_000_000:
                    raise ValueError("图片过大")
                frames = int(getattr(image, "n_frames", 1))
                meta.update(page=page, pages=frames)
                if not 1 <= page <= frames:
                    raise ValueError("帧号超出范围")
                image.seek(page - 1)
                return _png(image)
    except (OSError, EOFError, ValueError, RuntimeError, OverflowError, Image.DecompressionBombError,
            pdfium.PdfiumError):
        meta["note"] = "无法预览，请检查文件、页码或帧号。"
    return None
