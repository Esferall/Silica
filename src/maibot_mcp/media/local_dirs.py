"""Host local directory whitelist service with strict private-session and path sandboxing."""

from __future__ import annotations

from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

import json
import mimetypes
import os
import stat
import string
import sys

from maibot_mcp.core.config import ConfigManager, FilesConfig, LocalDirRule, LocalDirsConfig
from maibot_mcp.core.local_dir_security import (
    check_forbidden_local_dir_path,
    is_link_or_junction,
    is_sensitive_local_path,
    normalize_local_dir_path_str,
)
from maibot_mcp.core.logging import get_logger
from maibot_mcp.postprocess.guard import SensitiveLeakError, check_secret_dlp
from maibot_mcp.onebot.models import parse_session_id

logger = get_logger("media.local_dirs")

_TEXT_EXTENSIONS = frozenset(
    {
        ".txt", ".md", ".markdown", ".rst", ".json", ".jsonl", ".toml", ".yaml", ".yml",
        ".csv", ".tsv", ".xml", ".html", ".htm", ".css", ".scss", ".less",
        ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte",
        ".py", ".pyi", ".java", ".kt", ".c", ".cpp", ".cc", ".h", ".hpp", ".cs",
        ".rs", ".go", ".rb", ".php", ".lua", ".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1",
        ".sql", ".log", ".ini", ".cfg", ".conf", ".properties", ".gitignore", ".dockerignore",
    }
)

_MEDIA_EXTENSIONS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff",
        ".pdf",
        ".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".opus",
    }
)

_SEARCH_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
        ".idea",
        ".vscode",
    }
)

_MAX_SEARCH_SCAN_ENTRIES = 10000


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


def _format_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def collect_session_local_dir_grants(
    local_dirs_cfg: LocalDirsConfig,
    *,
    app_root_dir: Optional[Path] = None,
) -> Tuple[Dict[str, List[str]], Dict[str, List[Dict[str, Any]]]]:
    """Build per-session (read_dir_paths, root_summaries) maps for bridge workers."""
    if not local_dirs_cfg.enabled or not local_dirs_cfg.allow_sessions:
        return {}, {}
    resolved_app = app_root_dir.resolve() if app_root_dir is not None else None
    read_paths: List[str] = []
    summaries: List[Dict[str, Any]] = []
    for rule in local_dirs_cfg.directories:
        if not rule.enabled:
            continue
        if check_forbidden_local_dir_path(rule.path, app_root_dir=resolved_app) is not None:
            continue
        raw_root = Path(rule.path)
        exists = raw_root.exists() and not is_link_or_junction(raw_root) and raw_root.is_dir()
        if exists:
            resolved_root = raw_root.resolve()
            if check_forbidden_local_dir_path(resolved_root, app_root_dir=resolved_app) is None:
                read_paths.append(str(resolved_root))
        summaries.append(
            {
                "id": rule.id,
                "name": rule.name,
                "path": rule.path,
                "writable": rule.writable,
                "note": rule.note,
                "exists": exists,
            }
        )
    if not summaries:
        return {}, {}
    session_read_dirs: Dict[str, List[str]] = {}
    session_summaries: Dict[str, List[Dict[str, Any]]] = {}
    for sid in local_dirs_cfg.allow_sessions:
        try:
            _, chat_type, target_id = parse_session_id(sid)
        except ValueError:
            continue
        if chat_type != "private" or "*" in target_id:
            continue
        session_read_dirs[sid] = list(read_paths)
        session_summaries[sid] = [dict(item) for item in summaries]
    return session_read_dirs, session_summaries


class LocalDirectoryService:
    """Provides sandboxed browse/search/read/write access to user-whitelisted host directories."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        app_root_dir: Optional[Path] = None,
    ) -> None:
        self._config_manager = config_manager
        self._app_root_dir = (app_root_dir or config_manager.root_dir).resolve()

    @property
    def cfg(self) -> LocalDirsConfig:
        return self._config_manager.config.files.local_dirs

    @property
    def _files_cfg(self) -> FilesConfig:
        return self._config_manager.config.files

    def _enabled_rules(self) -> List[LocalDirRule]:
        rules: List[LocalDirRule] = []
        for rule in self.cfg.directories:
            if not rule.enabled:
                continue
            if check_forbidden_local_dir_path(rule.path, app_root_dir=self._app_root_dir) is not None:
                continue
            rules.append(rule)
        return rules

    def is_session_allowed(self, session_id: str) -> bool:
        """Return True iff local dirs are enabled, session is an authorized private chat, and >=1 root is enabled."""
        sid = session_id.strip()
        if not sid or not self.cfg.enabled:
            return False
        try:
            _, chat_type, target_id = parse_session_id(sid)
        except ValueError:
            return False
        if chat_type != "private" or "*" in target_id:
            return False
        if sid not in self.cfg.allow_sessions:
            return False
        return bool(self._enabled_rules())

    def has_any_active_access(self) -> bool:
        """Return True iff the feature is enabled with at least one allowed private session and enabled root."""
        return bool(self.cfg.enabled and self.cfg.allow_sessions and self._enabled_rules())

    def has_writable_dirs(self, session_id: str = "") -> bool:
        """Return True iff at least one enabled root is writable (and session is allowed when specified)."""
        if session_id.strip():
            if not self.is_session_allowed(session_id):
                return False
        elif not self.has_any_active_access():
            return False
        return any(rule.writable for rule in self._enabled_rules())

    def get_session_read_dirs(self, session_id: str) -> List[Path]:
        """Return resolved existing host directories that agy's read_file may access for this session."""
        if not self.is_session_allowed(session_id):
            return []
        result: List[Path] = []
        for rule in self._enabled_rules():
            raw_root = Path(rule.path)
            if not raw_root.exists() or is_link_or_junction(raw_root) or not raw_root.is_dir():
                continue
            resolved = raw_root.resolve()
            if check_forbidden_local_dir_path(resolved, app_root_dir=self._app_root_dir) is not None:
                continue
            result.append(resolved)
        return result

    def get_session_dir_summaries(self, session_id: str) -> List[Dict[str, Any]]:
        """Return sanitized root summaries for prompts and MCP root listings."""
        if not self.is_session_allowed(session_id):
            return []
        summaries: List[Dict[str, Any]] = []
        for rule in self._enabled_rules():
            raw_root = Path(rule.path)
            exists = raw_root.exists() and not is_link_or_junction(raw_root) and raw_root.is_dir()
            summaries.append(
                {
                    "id": rule.id,
                    "name": rule.name,
                    "path": rule.path,
                    "writable": rule.writable,
                    "note": rule.note,
                    "exists": exists,
                }
            )
        return summaries

    def _find_rule(self, root_id: str) -> LocalDirRule:
        key = root_id.strip()
        enabled = self._enabled_rules()
        for rule in enabled:
            if rule.id == key:
                return rule
        key_lower = key.lower()
        for rule in enabled:
            if rule.name.lower() == key_lower:
                return rule
        raise LookupError(f"未找到已启用的白名单目录：{root_id!r}")

    def _match_root_and_rel(self, root_id: str, raw_path: str) -> Tuple[LocalDirRule, str]:
        enabled = self._enabled_rules()
        if not enabled:
            raise PermissionError("当前未配置任何已启用的本机白名单目录")
        cleaned_root = root_id.strip()
        cleaned_path = raw_path.strip().replace("\\", "/")

        if cleaned_root:
            rule = self._find_rule(cleaned_root)
            return rule, cleaned_path.lstrip("/")

        if not cleaned_path:
            raise ValueError("必须提供 root_id 或 path")

        # 1) Match by absolute path prefix against enabled roots
        candidate_abs = Path(raw_path.strip())
        if candidate_abs.is_absolute():
            cand_norm = os.path.normcase(os.path.normpath(str(candidate_abs)))
            for rule in enabled:
                root_norm = os.path.normcase(os.path.normpath(rule.path))
                if cand_norm == root_norm:
                    return rule, ""
                prefix = root_norm if root_norm.endswith(os.sep) else root_norm + os.sep
                if cand_norm.startswith(prefix):
                    rel = os.path.relpath(os.path.normpath(str(candidate_abs)), os.path.normpath(rule.path))
                    return rule, rel.replace("\\", "/")
            raise PermissionError("目标路径不在任何已启用的白名单目录内")

        # 2) Match "<root_id_or_name>/<subpath>"
        stripped = cleaned_path.lstrip("/")
        first, _, rest = stripped.partition("/")
        for rule in enabled:
            if first == rule.id or first.lower() == rule.name.lower():
                return rule, rest

        # 3) If only one enabled root exists, treat relative path as inside that root
        if len(enabled) == 1:
            return enabled[0], stripped

        raise ValueError(
            "配置了多个白名单目录，请传入 root_id（可通过不带参数调用 list_local_files 获取目录列表）"
        )

    def _validate_rel_parts(self, rel_path: str) -> List[str]:
        if "\x00" in rel_path or "\r" in rel_path or "\n" in rel_path:
            raise ValueError("路径包含非法控制字符")
        parts: List[str] = []
        for raw_part in rel_path.replace("\\", "/").split("/"):
            part = raw_part.strip()
            if not part or part == ".":
                continue
            if part == "..":
                raise PermissionError("禁止使用 .. 越出白名单目录")
            if ":" in part:
                raise PermissionError("相对路径中禁止包含盘符或保留冒号")
            parts.append(part)
        return parts

    def _resolve_validated_target(
        self,
        *,
        root_id: str,
        raw_path: str,
        require_writable: bool = False,
    ) -> Tuple[LocalDirRule, Path, Path, str]:
        rule, rel_str = self._match_root_and_rel(root_id, raw_path)
        if require_writable and not rule.writable:
            raise PermissionError(f"白名单目录「{rule.name}」为只读，未开启写入权限")

        reason = check_forbidden_local_dir_path(rule.path, app_root_dir=self._app_root_dir)
        if reason is not None:
            raise PermissionError(f"白名单目录已被安全策略拒绝：{reason}")

        raw_root = Path(rule.path)
        if not raw_root.exists():
            raise FileNotFoundError(f"白名单目录不存在：{rule.name}")
        if is_link_or_junction(raw_root):
            raise PermissionError("白名单根目录禁止为符号链接或目录联接")
        if not raw_root.is_dir():
            raise NotADirectoryError(f"白名单路径不是目录：{rule.name}")

        resolved_root = raw_root.resolve()
        parts = self._validate_rel_parts(rel_str)
        current = raw_root
        for part in parts:
            current = current / part
            if is_sensitive_local_path(current, app_root_dir=self._app_root_dir):
                raise PermissionError("目标位于受保护的敏感路径，已拒绝访问")
            if current.exists() and is_link_or_junction(current):
                raise PermissionError("禁止访问或穿越符号链接/目录联接")

        resolved_target = current.resolve(strict=False)
        if not resolved_target.is_relative_to(resolved_root):
            raise PermissionError("目标路径越出白名单根目录")
        if is_sensitive_local_path(resolved_target, app_root_dir=self._app_root_dir):
            raise PermissionError("目标位于受保护的敏感路径，已拒绝访问")

        rel_posix = "/".join(parts)
        return rule, resolved_root, resolved_target, rel_posix

    def _ensure_session_allowed(self, session_id: str) -> None:
        if not self.is_session_allowed(session_id):
            raise PermissionError("当前会话未被授权访问本机白名单目录（仅限已授权的指定私聊会话）")

    def list_dir_sync(
        self,
        session_id: str,
        *,
        root_id: str = "",
        rel_path: str = "",
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        self._ensure_session_allowed(session_id)
        if not root_id.strip() and not rel_path.strip():
            roots = self.get_session_dir_summaries(session_id)
            return {
                "ok": True,
                "mode": "roots",
                "total_roots": len(roots),
                "roots": roots,
                "hint": "传入 root_id（可选 rel_path）可列出具体目录内容；回复聊天时请使用目录别名与相对路径，避免直接输出本机绝对盘符路径。",
            }

        rule, _, target_dir, clean_rel = self._resolve_validated_target(
            root_id=root_id,
            raw_path=rel_path,
            require_writable=False,
        )
        if not target_dir.exists():
            raise FileNotFoundError(f"目录不存在：{clean_rel or rule.name}")
        if not target_dir.is_dir():
            raise NotADirectoryError(f"路径不是目录：{clean_rel}")

        max_entries = max(1, min(int(limit or self.cfg.max_list_entries), self.cfg.max_list_entries))
        dirs: List[Dict[str, Any]] = []
        files: List[Dict[str, Any]] = []
        skipped_sensitive = 0

        try:
            with os.scandir(target_dir) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    if is_link_or_junction(entry_path) or is_sensitive_local_path(
                        entry_path, app_root_dir=self._app_root_dir
                    ):
                        skipped_sensitive += 1
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    entry_rel = f"{clean_rel}/{entry.name}" if clean_rel else entry.name
                    if stat.S_ISDIR(st.st_mode):
                        dirs.append(
                            {
                                "name": entry.name,
                                "rel_path": entry_rel,
                                "type": "dir",
                                "modified_at": _format_mtime(st.st_mtime),
                            }
                        )
                    elif stat.S_ISREG(st.st_mode):
                        ext = entry_path.suffix.lower()
                        is_media = ext in _MEDIA_EXTENSIONS
                        item: Dict[str, Any] = {
                            "name": entry.name,
                            "rel_path": entry_rel,
                            "type": "file",
                            "size_bytes": st.st_size,
                            "modified_at": _format_mtime(st.st_mtime),
                            "ext": ext,
                            "is_text": ext in _TEXT_EXTENSIONS,
                            "is_media": is_media,
                        }
                        if is_media:
                            item["read_file_path"] = entry_path.resolve().as_posix()
                        files.append(item)
        except PermissionError as exc:
            raise PermissionError(f"系统拒绝读取目录：{exc}") from exc

        dirs.sort(key=lambda item: item["name"].lower())
        files.sort(key=lambda item: item["name"].lower())
        combined = dirs + files
        truncated = len(combined) > max_entries
        items = combined[:max_entries]
        return {
            "ok": True,
            "mode": "directory",
            "root_id": rule.id,
            "root_name": rule.name,
            "writable": rule.writable,
            "rel_path": clean_rel,
            "total_entries": len(combined),
            "returned_entries": len(items),
            "truncated": truncated,
            "skipped_sensitive": skipped_sensitive,
            "entries": items,
        }

    def search_files_sync(
        self,
        session_id: str,
        *,
        query: str,
        root_id: str = "",
        rel_path: str = "",
        max_results: Optional[int] = None,
    ) -> Dict[str, Any]:
        self._ensure_session_allowed(session_id)
        needle = query.strip()
        if not needle:
            raise ValueError("query 不能为空")
        needle_lower = needle.lower()
        is_glob = any(ch in needle for ch in ("*", "?", "["))
        cap = max(1, min(int(max_results or self.cfg.max_search_results), self.cfg.max_search_results))

        targets: List[Tuple[LocalDirRule, Path, str]] = []
        if root_id.strip() or rel_path.strip():
            rule, _, target_dir, clean_rel = self._resolve_validated_target(
                root_id=root_id,
                raw_path=rel_path,
                require_writable=False,
            )
            if not target_dir.is_dir():
                raise NotADirectoryError(f"搜索起点不是目录：{clean_rel or rule.name}")
            targets.append((rule, target_dir, clean_rel))
        else:
            for rule in self._enabled_rules():
                raw_root = Path(rule.path)
                if raw_root.exists() and not is_link_or_junction(raw_root) and raw_root.is_dir():
                    targets.append((rule, raw_root.resolve(), ""))

        matches: List[Dict[str, Any]] = []
        scanned = 0
        scan_truncated = False

        for rule, start_dir, base_rel in targets:
            if len(matches) >= cap or scanned >= _MAX_SEARCH_SCAN_ENTRIES:
                scan_truncated = True
                break
            stack: List[Tuple[Path, str]] = [(start_dir, base_rel)]
            while stack and len(matches) < cap and scanned < _MAX_SEARCH_SCAN_ENTRIES:
                curr_dir, curr_rel = stack.pop()
                try:
                    with os.scandir(curr_dir) as it:
                        children = list(it)
                except OSError:
                    continue
                children.sort(key=lambda e: e.name.lower())
                subdirs: List[Tuple[Path, str]] = []
                for entry in children:
                    scanned += 1
                    if scanned > _MAX_SEARCH_SCAN_ENTRIES:
                        scan_truncated = True
                        break
                    entry_path = Path(entry.path)
                    if is_link_or_junction(entry_path) or is_sensitive_local_path(
                        entry_path, app_root_dir=self._app_root_dir
                    ):
                        continue
                    entry_rel = f"{curr_rel}/{entry.name}" if curr_rel else entry.name
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if entry.name.lower() in _SEARCH_SKIP_DIRS:
                            continue
                        subdirs.append((entry_path, entry_rel))
                        if self._matches_query(entry.name, entry_rel, needle_lower, is_glob):
                            matches.append(
                                {
                                    "root_id": rule.id,
                                    "root_name": rule.name,
                                    "name": entry.name,
                                    "rel_path": entry_rel,
                                    "type": "dir",
                                    "modified_at": _format_mtime(st.st_mtime),
                                }
                            )
                            if len(matches) >= cap:
                                scan_truncated = True
                                break
                    elif stat.S_ISREG(st.st_mode):
                        if self._matches_query(entry.name, entry_rel, needle_lower, is_glob):
                            ext = entry_path.suffix.lower()
                            is_media = ext in _MEDIA_EXTENSIONS
                            hit: Dict[str, Any] = {
                                "root_id": rule.id,
                                "root_name": rule.name,
                                "name": entry.name,
                                "rel_path": entry_rel,
                                "type": "file",
                                "size_bytes": st.st_size,
                                "modified_at": _format_mtime(st.st_mtime),
                                "ext": ext,
                                "is_media": is_media,
                            }
                            if is_media:
                                hit["read_file_path"] = entry_path.resolve().as_posix()
                            matches.append(hit)
                            if len(matches) >= cap:
                                scan_truncated = True
                                break
                for item in reversed(subdirs):
                    stack.append(item)

        return {
            "ok": True,
            "query": needle,
            "returned_results": len(matches),
            "scanned_entries": min(scanned, _MAX_SEARCH_SCAN_ENTRIES),
            "truncated": scan_truncated,
            "matches": matches,
        }

    @staticmethod
    def _matches_query(name: str, rel_path: str, needle_lower: str, is_glob: bool) -> bool:
        name_lower = name.lower()
        rel_lower = rel_path.lower()
        if is_glob:
            return fnmatch(name_lower, needle_lower) or fnmatch(rel_lower, needle_lower)
        return needle_lower in name_lower or needle_lower in rel_lower

    def read_file_sync(
        self,
        session_id: str,
        *,
        path: str,
        root_id: str = "",
        offset: int = 0,
        max_chars: int = 2600,
        max_json_bytes: int = 8600,
        dlp_secrets: Sequence[str] = (),
    ) -> Dict[str, Any]:
        self._ensure_session_allowed(session_id)
        rule, _, target, clean_rel = self._resolve_validated_target(
            root_id=root_id,
            raw_path=path,
            require_writable=False,
        )
        if not clean_rel:
            raise IsADirectoryError("目标为白名单根目录本身，请使用 list_local_files 查看目录内容")
        if not target.exists():
            raise FileNotFoundError(f"文件不存在：{clean_rel}")
        st = target.lstat()
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(f"目标是目录而非文件：{clean_rel}，请改用 list_local_files")
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError("仅允许读取普通文件")

        ext = target.suffix.lower()
        mime_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        base_info: Dict[str, Any] = {
            "ok": True,
            "root_id": rule.id,
            "root_name": rule.name,
            "rel_path": clean_rel,
            "file_name": target.name,
            "size_bytes": st.st_size,
            "mime_type": mime_type,
            "modified_at": _format_mtime(st.st_mtime),
        }

        if ext in _MEDIA_EXTENSIONS or mime_type.startswith(("image/", "audio/")) or mime_type == "application/pdf":
            return {
                **base_info,
                "is_text": False,
                "is_media": True,
                "read_file_path": target.resolve().as_posix(),
                "note": "该文件为图片/音频/PDF，请直接调用 read_file(read_file_path) 查看内容。",
            }

        max_text_bytes = int(self._files_cfg.max_text_mib) * 1024 * 1024
        if st.st_size > max_text_bytes:
            return {
                **base_info,
                "is_text": False,
                "is_media": False,
                "note": f"文件大小超出文本直读上限（{self._files_cfg.max_text_mib} MiB），仅提供元数据摘要。",
            }

        is_known_text = (
            ext in _TEXT_EXTENSIONS
            or mime_type.startswith("text/")
            or "json" in mime_type
            or "xml" in mime_type
        )
        raw = target.read_bytes()
        if not is_known_text:
            sample = raw[:4096]
            if b"\x00" in sample:
                return {
                    **base_info,
                    "is_text": False,
                    "is_media": False,
                    "note": "非纯文本二进制文件，已返回元数据摘要。",
                }

        text = _decode_text_bytes(raw)
        total_chars = len(text)
        start = max(0, min(int(offset), total_chars))
        limit = max(200, min(int(max_chars), 12000))
        chunk = text[start : start + limit]
        if max_json_bytes > 0:
            chunk = _trim_chunk_to_json_bytes(chunk, int(max_json_bytes))

        try:
            check_secret_dlp(chunk, extra_secrets=dlp_secrets)
        except SensitiveLeakError as exc:
            raise PermissionError(f"文件内容触发敏感凭据保护：{exc}") from exc

        next_offset = start + len(chunk)
        has_more = next_offset < total_chars
        return {
            **base_info,
            "is_text": True,
            "is_media": False,
            "offset": start,
            "returned_chars": len(chunk),
            "next_offset": next_offset,
            "has_more": has_more,
            "truncated": has_more,
            "total_chars": total_chars,
            "content": chunk,
        }

    def write_file_sync(
        self,
        session_id: str,
        *,
        path: str,
        content: str,
        root_id: str = "",
        mode: str = "overwrite",
        create_dirs: bool = False,
    ) -> Dict[str, Any]:
        self._ensure_session_allowed(session_id)
        normalized_mode = mode.strip().lower()
        if normalized_mode not in ("overwrite", "append", "create_only"):
            raise ValueError("mode 必须是 overwrite、append 或 create_only")

        rule, resolved_root, target, clean_rel = self._resolve_validated_target(
            root_id=root_id,
            raw_path=path,
            require_writable=True,
        )
        if not clean_rel:
            raise ValueError("必须指定要写入的文件相对路径，不能直接写入目录根路径")

        content_bytes = content.encode("utf-8")
        max_write_bytes = int(float(self.cfg.max_write_mib) * 1024 * 1024)
        if len(content_bytes) > max_write_bytes:
            raise ValueError(f"写入内容大小超过单文件写入上限（{self.cfg.max_write_mib:g} MiB）")

        parent = target.parent
        if not parent.exists():
            if not create_dirs:
                raise FileNotFoundError("目标父目录不存在；如需自动创建请传 create_dirs=true")
            # Create missing intermediate directories safely step-by-step inside resolved_root
            rel_parent = parent.relative_to(resolved_root)
            cursor = resolved_root
            for part in rel_parent.parts:
                cursor = cursor / part
                if is_sensitive_local_path(cursor, app_root_dir=self._app_root_dir):
                    raise PermissionError("拒绝在受保护的敏感路径下创建目录")
                if cursor.exists():
                    if is_link_or_junction(cursor) or not cursor.is_dir():
                        raise PermissionError("目标父路径包含非目录或符号链接")
                else:
                    cursor.mkdir(exist_ok=True)
        else:
            if is_link_or_junction(parent) or not parent.is_dir():
                raise PermissionError("目标父路径不是合法目录")

        if target.exists():
            if is_link_or_junction(target):
                raise PermissionError("禁止覆盖符号链接或目录联接")
            st = target.lstat()
            if stat.S_ISDIR(st.st_mode):
                raise IsADirectoryError(f"目标路径是目录，无法按文件写入：{clean_rel}")
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError("目标路径不是普通文件")
            if normalized_mode == "create_only":
                raise FileExistsError(f"目标文件已存在（mode=create_only）：{clean_rel}")
            if normalized_mode == "append" and (st.st_size + len(content_bytes)) > max_write_bytes:
                raise ValueError(f"追加后文件总大小超过写入上限（{self.cfg.max_write_mib:g} MiB）")

        if normalized_mode == "append":
            with target.open("ab") as fh:
                fh.write(content_bytes)
        else:
            tmp_path = parent / f".maibot_local_write_{uuid4().hex[:10]}.tmp"
            try:
                tmp_path.write_bytes(content_bytes)
                os.replace(tmp_path, target)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

        final_size = target.stat().st_size
        return {
            "ok": True,
            "root_id": rule.id,
            "root_name": rule.name,
            "rel_path": clean_rel,
            "mode": normalized_mode,
            "written_bytes": len(content_bytes),
            "total_bytes": final_size,
        }

    def get_status_sync(self) -> Dict[str, Any]:
        """Return runtime status summary for WebUI management page."""
        cfg = self.cfg
        items: List[Dict[str, Any]] = []
        writable_count = 0
        enabled_count = 0
        for rule in cfg.directories:
            raw_root = Path(rule.path)
            blocked = check_forbidden_local_dir_path(rule.path, app_root_dir=self._app_root_dir)
            exists = raw_root.exists() if blocked is None else False
            is_dir = bool(exists and not is_link_or_junction(raw_root) and raw_root.is_dir())
            error = blocked or ("" if is_dir else ("路径不存在" if not exists else "路径不是普通目录"))
            if rule.enabled and blocked is None:
                enabled_count += 1
                if rule.writable:
                    writable_count += 1
            items.append(
                {
                    "id": rule.id,
                    "name": rule.name,
                    "path": rule.path,
                    "enabled": rule.enabled,
                    "writable": rule.writable,
                    "note": rule.note,
                    "exists": exists,
                    "is_dir": is_dir,
                    "error": error,
                }
            )
        return {
            "enabled": cfg.enabled,
            "active": self.has_any_active_access(),
            "allow_sessions": list(cfg.allow_sessions),
            "enabled_dir_count": enabled_count,
            "writable_dir_count": writable_count,
            "total_dir_count": len(cfg.directories),
            "directories": items,
        }

    def validate_directory_sync(self, raw_path: str) -> Dict[str, Any]:
        """Validate a candidate host directory path for the WebUI add-directory flow."""
        normalized = normalize_local_dir_path_str(raw_path)
        blocked = check_forbidden_local_dir_path(normalized, app_root_dir=self._app_root_dir)
        if blocked is not None:
            return {
                "ok": False,
                "normalized_path": normalized,
                "exists": False,
                "is_dir": False,
                "suggested_name": "",
                "error": blocked,
            }
        candidate = Path(normalized)
        exists = candidate.exists()
        is_dir = bool(exists and not is_link_or_junction(candidate) and candidate.is_dir())
        if not exists:
            error = "目录当前不存在（请检查路径是否拼写正确）"
        elif is_link_or_junction(candidate):
            error = "白名单根目录禁止为符号链接或目录联接"
        elif not is_dir:
            error = "目标路径是文件而非目录"
        else:
            error = ""
        return {
            "ok": not error,
            "normalized_path": normalized,
            "exists": exists,
            "is_dir": is_dir,
            "suggested_name": candidate.name or normalized,
            "error": error,
        }

    def browse_host_dirs_sync(self, raw_path: str = "") -> Dict[str, Any]:
        """List host drive roots or immediate subdirectories for the WebUI folder browser modal."""
        cleaned = normalize_local_dir_path_str(raw_path)
        if not cleaned:
            entries: List[Dict[str, Any]] = []
            if sys.platform == "win32":
                for letter in string.ascii_uppercase:
                    drive = f"{letter}:\\"
                    if os.path.isdir(drive):
                        entries.append(
                            {
                                "name": drive,
                                "path": drive,
                                "selectable": False,
                                "blocked_reason": "请选择磁盘内的具体子目录",
                            }
                        )
            else:
                entries.append(
                    {
                        "name": "/",
                        "path": "/",
                        "selectable": False,
                        "blocked_reason": "请选择具体子目录",
                    }
                )
            return {
                "current_path": "",
                "parent_path": "",
                "current_selectable": False,
                "current_blocked_reason": "请选择具体子目录",
                "entries": entries,
            }

        target = Path(cleaned)
        if not target.is_absolute():
            raise ValueError("浏览路径必须是绝对路径")
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"目录不存在：{cleaned}")
        if is_link_or_junction(target):
            raise PermissionError("不支持浏览符号链接或目录联接")

        parent_path = "" if target == target.parent else str(target.parent)
        current_blocked = check_forbidden_local_dir_path(target, app_root_dir=self._app_root_dir)
        entries = []
        try:
            with os.scandir(target) as it:
                for entry in it:
                    sub = Path(entry.path)
                    if is_link_or_junction(sub):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    blocked = check_forbidden_local_dir_path(sub, app_root_dir=self._app_root_dir)
                    entries.append(
                        {
                            "name": entry.name,
                            "path": os.path.normpath(entry.path),
                            "selectable": blocked is None,
                            "blocked_reason": blocked or "",
                        }
                    )
        except PermissionError as exc:
            raise PermissionError(f"无权浏览该目录：{exc}") from exc

        entries.sort(key=lambda item: (not item["selectable"], item["name"].lower()))
        return {
            "current_path": os.path.normpath(str(target)),
            "parent_path": parent_path,
            "current_selectable": current_blocked is None,
            "current_blocked_reason": current_blocked or "",
            "entries": entries[:300],
        }
