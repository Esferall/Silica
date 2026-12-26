"""Chat file attachment registry, bounded disk cache, safe text reader, and OneBot sender."""

from __future__ import annotations

from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from aiohttp import ClientSession, ClientTimeout, TCPConnector
from aiohttp.resolver import ThreadedResolver
from sqlmodel import select

import asyncio
import ipaddress
import json
import mimetypes
import os
import re
import socket
import stat
import threading
import time

from maibot_mcp.core.config import ConfigManager, FilesConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import ChatFileRecord, ChatSessionRecord
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent, InboundFile, parse_session_id

logger = get_logger("media.files")

_TEXT_EXTENSIONS = frozenset(
    {
        ".txt", ".md", ".markdown", ".json", ".toml", ".yaml", ".yml", ".csv", ".tsv",
        ".xml", ".html", ".htm", ".css", ".js", ".ts", ".tsx", ".jsx", ".py", ".java",
        ".c", ".cpp", ".h", ".rs", ".go", ".sh", ".ps1", ".sql", ".log", ".ini", ".cfg",
    }
)


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip()).strip(" .")
    return cleaned[:120] or "file.bin"


def is_public_address(host: str) -> bool:
    """1:1 port of MaiBot src/files/network.py:public_address."""
    address = ipaddress.ip_address(host)
    return address.is_global and not address.is_multicast and not address.is_reserved


def validate_download_url(url: str, trusted_origins: List[str]) -> bool:
    """Validate an HTTP(S) attachment URL against private-IP SSRF and trusted_download_origins.

    Returns True when the origin is explicitly listed in trusted_origins, False when public.
    Raises ValueError/PermissionError when disallowed.
    """
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址")
    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    trusted = origin in {value.rstrip("/").lower() for value in trusted_origins if value.strip()}
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        if not trusted and parsed.hostname.lower() in ("localhost", "localhost.localdomain"):
            raise PermissionError("附件下载禁止访问内网地址；管理员可配置精确的受信任来源") from None
        return trusted
    if not trusted and not is_public_address(str(address)):
        raise PermissionError("附件下载禁止访问内网地址；管理员可配置精确的受信任来源")
    return trusted


class _PublicResolver(ThreadedResolver):
    """Reject DNS resolutions that point to non-public IP addresses."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> List[Dict[str, Any]]:
        results = await super().resolve(host, port, family)
        if any(not is_public_address(str(item["host"])) for item in results):
            raise PermissionError("附件地址解析到非公网 IP")
        return results


class ChatFileManager:
    """Manages inbound/outbound QQ chat file attachments under data/chat_files/."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        db: DatabaseManager,
        onebot: OneBotClient,
    ) -> None:
        self._config_manager = config_manager
        self._db = db
        self._onebot = onebot
        self._raw_data_dir = config_manager.data_dir
        self._raw_files_dir = config_manager.data_dir / "chat_files"
        if self._is_link_or_junction(self._raw_files_dir):
            raise PermissionError("附件存储根目录禁止为符号链接或目录联接")
        self._files_dir = self._raw_files_dir.resolve()
        self._files_dir.mkdir(parents=True, exist_ok=True)
        self._transfer_lock = threading.Lock()
        self._active_transfers = 0

    @property
    def cfg(self) -> FilesConfig:
        return self._config_manager.config.files

    @property
    def files_dir(self) -> Path:
        return self._files_dir

    @property
    def active_transfers(self) -> int:
        with self._transfer_lock:
            return self._active_transfers

    def try_acquire_transfer(self) -> bool:
        """Acquire a live concurrency slot respecting hot-reloaded max_concurrent_transfers."""
        limit = max(1, int(self.cfg.max_concurrent_transfers))
        with self._transfer_lock:
            if self._active_transfers >= limit:
                return False
            self._active_transfers += 1
            return True

    def release_transfer(self) -> None:
        with self._transfer_lock:
            if self._active_transfers <= 0:
                raise RuntimeError("文件传输名额重复释放")
            self._active_transfers -= 1

    @asynccontextmanager
    async def _transfer_slot(self) -> AsyncIterator[None]:
        deadline = time.monotonic() + max(5.0, float(self.cfg.transfer_timeout))
        while not self.try_acquire_transfer():
            if time.monotonic() >= deadline:
                raise RuntimeError(f"并发文件传输数已达上限 ({self.cfg.max_concurrent_transfers})，等待超时")
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            self.release_transfer()

    async def close(self) -> None:
        return None

    async def on_inbound_event(self, event: InboundEvent) -> None:
        """Post-ingest hook: register inbound QQ file attachments when capabilities.files is enabled."""
        if not self.cfg.enabled or not event.files:
            return
        for item in event.files:
            try:
                rec = await self.register_inbound_file(event, item)
                if rec is not None:
                    item.record_id = rec.file_id
                    item.local_path = rec.local_path
            except Exception as exc:
                logger.warning("登记聊天附件失败 (%s): %s", item.file_name, exc)

    async def register_inbound_file(self, event: InboundEvent, item: InboundFile) -> Optional[ChatFileRecord]:
        if not self.cfg.enabled:
            return None
        max_bytes = int(self.cfg.max_file_mib) * 1024 * 1024
        if item.byte_size > max_bytes > 0:
            logger.info("附件 %s (%d bytes) 超过单文件上限 %d MiB，仅登记元数据", item.file_name, item.byte_size, self.cfg.max_file_mib)

        url = item.url.strip()
        if not url and item.file_id:
            try:
                if event.chat_type == "group":
                    url = await self._onebot.get_group_file_url(
                        group_id=event.target_id,
                        file_id=item.file_id,
                        busid=item.busid,
                    )
                else:
                    info = await self._onebot.get_file_info(file_id=item.file_id)
                    url = str(info.get("url") or info.get("file") or "").strip()
            except Exception as exc:
                logger.debug("拉取附件下载链接失败 (%s): %s", item.file_id, exc)

        local_path = ""
        digest = ""
        actual_size = item.byte_size
        if url and (item.byte_size <= max_bytes or item.byte_size == 0):
            downloaded = await self._download_bounded(url, max_bytes=max_bytes)
            if downloaded is not None:
                actual_size = len(downloaded)
                digest = sha256(downloaded).hexdigest()
                local_path = await asyncio.to_thread(self._save_bytes_sync, digest, item.file_name, downloaded)

        mime = mimetypes.guess_type(item.file_name)[0] or "application/octet-stream"
        record = ChatFileRecord(
            file_id=f"fil_{uuid4().hex[:12]}",
            session_id=event.session_id,
            platform_file_id=item.file_id,
            busid=item.busid,
            file_name=_safe_filename(item.file_name),
            mime_type=mime,
            byte_size=actual_size,
            sha256=digest,
            local_path=local_path,
            source_url=url,
            sender_id=event.sender_id,
            sender_name=event.sender_card or event.sender_name or event.sender_id,
            direction="inbound",
            created_at=event.timestamp or time.time(),
        )
        await asyncio.to_thread(self._insert_record_sync, record)
        return record

    async def send_file(
        self,
        *,
        session_id: str,
        file_name: str,
        raw_bytes: bytes,
    ) -> Dict[str, Any]:
        """Persist outbound bytes within quota and upload to QQ via OneBot."""
        if not self.cfg.enabled:
            raise RuntimeError("聊天文件功能未启用（请在「Bot 设置 → 能力」开启）")
        max_bytes = int(self.cfg.max_file_mib) * 1024 * 1024
        if len(raw_bytes) > max_bytes:
            raise ValueError(f"文件体积超出单文件上限 {self.cfg.max_file_mib} MiB")
        safe_name = _safe_filename(file_name)
        digest = sha256(raw_bytes).hexdigest()
        saved_path = await asyncio.to_thread(self._save_bytes_sync, digest, safe_name, raw_bytes)
        _, chat_type, target_id = parse_session_id(session_id)
        async with self._transfer_slot():
            await self._onebot.upload_chat_file(
                chat_type=chat_type,
                target_id=target_id,
                file_path=saved_path,
                file_name=safe_name,
            )
        mime = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        record = ChatFileRecord(
            file_id=f"fil_{uuid4().hex[:12]}",
            session_id=session_id,
            file_name=safe_name,
            mime_type=mime,
            byte_size=len(raw_bytes),
            sha256=digest,
            local_path=saved_path,
            sender_id=self._onebot.bot_qq,
            sender_name="BOT",
            direction="outbound",
            created_at=time.time(),
        )
        await asyncio.to_thread(self._insert_record_sync, record)
        return self._serialize(record, session_id)

    @staticmethod
    def _is_link_or_junction(path: Path) -> bool:
        return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())

    def _ensure_regular_non_link_path(self, path: Path) -> None:
        if self._is_link_or_junction(self._raw_data_dir) or self._is_link_or_junction(self._raw_files_dir):
            raise PermissionError("附件存储根目录禁止为符号链接或目录联接")
        root_resolved = self._raw_files_dir.resolve()
        probe = path
        while True:
            if self._is_link_or_junction(probe):
                raise PermissionError("文件存储中禁止符号链接或目录联接")
            if probe == self._raw_files_dir or probe == self._files_dir or probe.parent == probe:
                break
            probe = probe.parent
        resolved = path.resolve()
        if not resolved.is_relative_to(root_resolved):
            raise PermissionError("附件路径越出受控缓存根目录")
        if path.exists() and not stat.S_ISREG(path.lstat().st_mode):
            raise PermissionError("附件路径必须是普通文件")

    async def _download_bounded(self, url: str, *, max_bytes: int) -> Optional[bytes]:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            logger.warning("附件下载仅允许不含凭据的 HTTP(S) 地址，已拒绝非网络路径: %s", url)
            return None
        timeout = ClientTimeout(total=self.cfg.transfer_timeout)
        current_url = url
        try:
            async with self._transfer_slot():
                for redirect in range(4):
                    trusted = validate_download_url(current_url, self.cfg.trusted_download_origins)
                    resolver = ThreadedResolver() if trusted else _PublicResolver()
                    async with ClientSession(
                        connector=TCPConnector(resolver=resolver),
                        trust_env=False,
                        timeout=timeout,
                        auto_decompress=False,
                    ) as client:
                        async with client.get(current_url, allow_redirects=False) as resp:
                            if resp.status in (301, 302, 303, 307, 308):
                                location = resp.headers.get("Location")
                                if redirect == 3 or not location:
                                    logger.warning("下载附件重定向过多或缺少目标: %s", current_url)
                                    return None
                                current_url = urljoin(current_url, location)
                                continue
                            if resp.status >= 400:
                                return None
                            buf = bytearray()
                            async for chunk in resp.content.iter_chunked(65536):
                                buf.extend(chunk)
                                if len(buf) > max_bytes:
                                    logger.warning("下载附件超限，已中止: %s", current_url)
                                    return None
                            return bytes(buf)
        except PermissionError as exc:
            logger.warning("附件下载被来源策略拦截 (%s): %s", url, exc)
            return None
        except Exception as exc:
            logger.warning("下载聊天附件失败: %s", exc)
            return None
        return None

    def _save_bytes_sync(self, digest: str, file_name: str, raw: bytes) -> str:
        self._files_dir.mkdir(parents=True, exist_ok=True)
        safe_name = _safe_filename(file_name)
        dest = self._files_dir / f"{digest[:16]}_{safe_name}"
        self._ensure_regular_non_link_path(dest)
        if not dest.is_file():
            tmp = dest.with_name(f".{dest.name}.{uuid4().hex[:6]}.tmp")
            self._ensure_regular_non_link_path(tmp)
            tmp.write_bytes(raw)
            os.replace(tmp, dest)
        self._enforce_storage_quota_sync()
        return str(dest)

    def _enforce_storage_quota_sync(self) -> None:
        quota_bytes = int(self.cfg.max_storage_gib * 1024 * 1024 * 1024)
        files = [p for p in self._files_dir.glob("*") if p.is_file() and not p.name.endswith(".tmp")]
        total = sum(p.stat().st_size for p in files)
        if total <= quota_bytes:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files:
            if total <= int(quota_bytes * 0.85):
                break
            try:
                sz = p.stat().st_size
                p.unlink(missing_ok=True)
                total -= sz
            except OSError:
                continue

    def _insert_record_sync(self, rec: ChatFileRecord) -> None:
        with self._db.session() as session:
            session.add(rec)

    @staticmethod
    def _serialize(rec: ChatFileRecord, display_name: str) -> Dict[str, Any]:
        return {
            "file_id": rec.file_id,
            "session_id": rec.session_id,
            "display_name": display_name,
            "platform_file_id": rec.platform_file_id,
            "file_name": rec.file_name,
            "mime_type": rec.mime_type,
            "byte_size": rec.byte_size,
            "sha256": rec.sha256,
            "has_local_file": bool(rec.local_path and Path(rec.local_path).is_file()),
            "sender_id": rec.sender_id,
            "sender_name": rec.sender_name,
            "direction": rec.direction,
            "created_at": rec.created_at,
        }

    def list_files_sync(self, *, session_id: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        bounded = max(1, min(int(limit), 200))
        with self._db.session(auto_commit=False) as session:
            stmt = select(ChatFileRecord)
            if session_id.strip():
                stmt = stmt.where(ChatFileRecord.session_id == session_id.strip())
            stmt = stmt.order_by(ChatFileRecord.created_at.desc()).limit(bounded)  # type: ignore[union-attr]
            rows = list(session.exec(stmt).all())
            chats = {c.session_id: (c.display_name or c.session_id) for c in session.exec(select(ChatSessionRecord)).all()}
        return [self._serialize(r, chats.get(r.session_id, r.session_id)) for r in rows]

    def get_file_meta_sync(self, file_id: str) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            rec = session.get(ChatFileRecord, file_id.strip())
            if rec is None:
                raise LookupError(f"文件 {file_id!r} 不存在")
            chat = session.get(ChatSessionRecord, rec.session_id)
            display_name = (chat.display_name or rec.session_id) if chat is not None else rec.session_id
        return self._serialize(rec, display_name)

    @staticmethod
    def _decode_text_bytes(raw: bytes) -> str:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            try:
                return raw.decode("utf-16")
            except UnicodeDecodeError:
                pass
        for enc in ("utf-8-sig", "gb18030", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("latin-1", errors="replace")

    @staticmethod
    def _trim_chunk_to_json_bytes(chunk: str, max_json_bytes: int) -> str:
        if not chunk or max_json_bytes <= 0:
            return chunk
        if len(json.dumps(chunk, ensure_ascii=False).encode("utf-8")) <= max_json_bytes:
            return chunk
        lo, hi = 1, len(chunk)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if len(json.dumps(chunk[:mid], ensure_ascii=False).encode("utf-8")) <= max_json_bytes:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return chunk[:best]

    def read_file_text_sync(
        self,
        file_id: str,
        *,
        offset: int = 0,
        max_chars: int = 2600,
        max_json_bytes: Optional[int] = 8600,
    ) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            rec = session.get(ChatFileRecord, file_id.strip())
            if rec is None:
                raise LookupError(f"文件 {file_id!r} 不存在")
            chat = session.get(ChatSessionRecord, rec.session_id)
            display_name = (chat.display_name or rec.session_id) if chat is not None else rec.session_id

        info = self._serialize(rec, display_name)
        path = Path(rec.local_path) if rec.local_path else None
        if path is None:
            return {**info, "ok": False, "error": "文件尚未缓存到本地"}
        try:
            self._ensure_regular_non_link_path(path)
        except PermissionError as exc:
            return {**info, "ok": False, "error": str(exc)}
        if not path.is_file():
            return {**info, "ok": False, "error": "文件尚未缓存到本地"}
        max_text_bytes = int(self.cfg.max_text_mib) * 1024 * 1024
        if path.stat().st_size > max_text_bytes:
            return {
                **info,
                "ok": True,
                "is_text": False,
                "note": f"文件大小超出文本直读上限 {self.cfg.max_text_mib} MiB，仅提供元数据摘要",
            }
        ext = path.suffix.lower()
        is_text = ext in _TEXT_EXTENSIONS or rec.mime_type.startswith("text/") or "json" in rec.mime_type
        if not is_text:
            return {**info, "ok": True, "is_text": False, "note": "非纯文本附件，已返回元数据摘要"}
        raw = path.read_bytes()
        text = self._decode_text_bytes(raw)
        total_chars = len(text)
        start = max(0, min(int(offset), total_chars))
        limit = max(500, min(int(max_chars), 12000))
        chunk = text[start : start + limit]
        if max_json_bytes is not None:
            chunk = self._trim_chunk_to_json_bytes(chunk, int(max_json_bytes))
        next_offset = start + len(chunk)
        has_more = next_offset < total_chars
        return {
            **info,
            "ok": True,
            "is_text": True,
            "offset": start,
            "returned_chars": len(chunk),
            "next_offset": next_offset,
            "has_more": has_more,
            "content": chunk,
            "truncated": has_more,
            "total_chars": total_chars,
        }

    def resolve_download_sync(self, file_id: str) -> Tuple[Path, str, str]:
        with self._db.session(auto_commit=False) as session:
            rec = session.get(ChatFileRecord, file_id.strip())
        if rec is None or not rec.local_path:
            raise LookupError("文件不存在")
        path = Path(rec.local_path)
        self._ensure_regular_non_link_path(path)
        if not path.is_file():
            raise LookupError("本地缓存文件已丢失")
        return path, rec.file_name, rec.mime_type

    def delete_file_sync(self, file_id: str) -> bool:
        with self._db.session() as session:
            rec = session.get(ChatFileRecord, file_id.strip())
            if rec is None:
                return False
            path = Path(rec.local_path) if rec.local_path else None
            session.delete(rec)
        if path is not None:
            try:
                self._ensure_regular_non_link_path(path)
                path.unlink(missing_ok=True)
            except PermissionError as exc:
                logger.warning("拒绝删除越界或链接附件路径 (%s): %s", path, exc)
        return True
