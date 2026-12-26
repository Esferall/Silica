"""Git mirror/upstream sources, TTL cache, and source settings for MaiBot Plugin Market."""

from __future__ import annotations

from dataclasses import dataclass
from os import getenv
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Dict, Literal, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPSHandler, Request, build_opener

from pydantic import BaseModel

import hashlib
import json
import os
import re
import ssl
import time

MARKET_BASE_URL = getenv("MAIBOT_PLUGIN_MARKET_BASE_URL", "http://hyybuth.xyz:10059").rstrip("/")
CATALOG_TTL_SECONDS = 30 * 60
VERSIONS_TTL_SECONDS = 5 * 60
STATS_TTL_SECONDS = 5 * 60
README_TTL_SECONDS = 30 * 60
REQUEST_TIMEOUT_SECONDS = 12.0
ARCHIVE_TIMEOUT_SECONDS = 25.0
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024

SourceId = Literal["cnb", "github"]


class MarketError(RuntimeError):
    """Structured error raised by Plugin Market network or validation failures."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class PluginSourceSettings(BaseModel):
    information_source: SourceId = "cnb"
    download_source: SourceId = "cnb"


def cnb_repository_name(owner: str, repo: str) -> str:
    """Deterministic CNB mirror repository name matching MaiBot's git_source.py."""
    if not all(
        re.fullmatch(r"[\w.-]+", part, flags=re.ASCII) and part not in {".", ".."}
        for part in (owner, repo)
    ):
        raise MarketError(400, f"无效的 GitHub 仓库路径: {owner}/{repo}")
    source = f"{owner.lower()}/{repo.lower().removesuffix('.git')}"
    if source in {"mai-with-u/plugin-repo", "mai-with-u/maibot"}:
        return source.split("/")[1]
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]
    readable = re.sub(r"[^a-z0-9-]", "-", source.replace("/", "--"))[:46]
    return f"p-{readable}-{digest}"


def parse_github_owner_repo(repository_url: str) -> Tuple[str, str]:
    """Parse https://github.com/<owner>/<repo> into (owner, repo)."""
    parsed = urlsplit(repository_url.strip())
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise MarketError(400, f"插件仓库必须是 https://github.com/owner/repo 地址: {repository_url}")
    cleaned = parsed.path.strip("/").removesuffix(".git")
    parts = cleaned.split("/")
    if len(parts) != 2 or not all(re.fullmatch(r"[\w.-]+", p, flags=re.ASCII) for p in parts):
        raise MarketError(400, f"无效的 GitHub 仓库地址: {repository_url}")
    return parts[0], parts[1]


@dataclass(frozen=True)
class GitSource:
    id: SourceId
    name: str
    clone_prefix: str
    raw_prefix: str

    @classmethod
    def select(cls, source_id: str) -> "GitSource":
        if source_id == "github":
            return cls("github", "GitHub 官方源", "https://github.com", "https://raw.githubusercontent.com")
        if source_id == "cnb":
            return cls("cnb", "CNB 镜像源", "https://cnb.cool/Mai-with-u", "https://cnb.cool/Mai-with-u")
        raise MarketError(400, f"不支持的插件源: {source_id}")

    def raw_url(self, owner: str, repo: str, ref: str, file_path: str) -> str:
        if any(part in {".", ".."} for part in file_path.split("/")):
            raise MarketError(400, f"无效的文件路径: {file_path}")
        if self.id == "cnb":
            path = f"{cnb_repository_name(owner, repo)}/-/git/raw"
        else:
            path = f"{owner}/{repo}"
        return f"{self.raw_prefix}/{path}/{quote(ref, safe='')}/{quote(file_path, safe='/')}"

    def archive_url(self, owner: str, repo: str, ref: str) -> str:
        safe_ref = quote(ref.strip(), safe="")
        if not safe_ref:
            raise MarketError(400, "缺少代码归档分支或标签名")
        if self.id == "cnb":
            cnb_name = cnb_repository_name(owner, repo)
            return f"https://cnb.cool/Mai-with-u/{cnb_name}/-/git/archive/{safe_ref}.tar.gz"
        return f"https://codeload.github.com/{owner}/{repo}/tar.gz/{safe_ref}"

    @staticmethod
    def read_bytes(url: str, *, timeout: float = REQUEST_TIMEOUT_SECONDS, max_bytes: int = MAX_ARCHIVE_BYTES) -> bytes:
        ssl_ctx = ssl.create_default_context()
        req = Request(
            url,
            headers={
                "Accept": "application/vnd.github+json, application/octet-stream, */*",
                "User-Agent": "Silica",
            },
        )
        opener = build_opener(HTTPSHandler(context=ssl_ctx))
        try:
            with opener.open(req, timeout=timeout) as resp:
                chunks = bytearray()
                while True:
                    block = resp.read(65536)
                    if not block:
                        break
                    chunks.extend(block)
                    if len(chunks) > max_bytes:
                        raise MarketError(413, f"远端响应超过体积上限 ({max_bytes} bytes): {url}")
                return bytes(chunks)
        except HTTPError as exc:
            raise MarketError(int(exc.code), f"远端请求返回 HTTP {exc.code}: {url}") from exc
        except URLError as exc:
            raise MarketError(502, f"远端网络连接失败 ({url}): {exc.reason}") from exc
        except TimeoutError as exc:
            raise MarketError(504, f"远端网络请求超时 ({url})") from exc

    @classmethod
    def read_text(cls, url: str, *, timeout: float = REQUEST_TIMEOUT_SECONDS) -> str:
        raw = cls.read_bytes(url, timeout=timeout)
        return raw.decode("utf-8", errors="replace")

    @classmethod
    def read_json(cls, url: str, *, timeout: float = REQUEST_TIMEOUT_SECONDS) -> Any:
        text = cls.read_text(url, timeout=timeout)
        try:
            return json.loads(text)
        except ValueError as exc:
            raise MarketError(502, f"远端返回的 JSON 格式无效 ({url}): {exc}") from exc


class MarketTTLCache:
    """Thread-safe in-memory TTL cache."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._entries: Dict[str, Tuple[float, Any]] = {}

    def get(
        self,
        key: str,
        loader: Callable[[], Any],
        ttl_seconds: float,
        force_refresh: bool = False,
    ) -> Tuple[Any, str]:
        now = time.monotonic()
        if not force_refresh:
            with self._lock:
                hit = self._entries.get(key)
                if hit is not None and now < hit[0]:
                    return hit[1], "hit"
        value = loader()
        with self._lock:
            self._entries[key] = (time.monotonic() + ttl_seconds, value)
        return value, "miss"

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
