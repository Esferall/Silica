"""Shared security policy helpers for host local directory whitelist validation."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import os
import re

_FORBIDDEN_COMPONENT_NAMES = frozenset(
    {
        ".gemini",
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".docker",
        "appdata",
    }
)

_FORBIDDEN_WINDOWS_TOP_DIRS = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "system volume information",
        "$recycle.bin",
        "recovery",
        "boot",
        "perflogs",
    }
)

_FORBIDDEN_POSIX_PREFIXES = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/boot",
    "/root",
    "/run",
    "/var/run",
)

_SENSITIVE_EXACT_FILENAMES = frozenset(
    {
        ".env",
        "webui_auth.json",
        "auth.json",
        "credentials.json",
        "secrets.json",
        "secrets.toml",
        "secrets.yaml",
        "secrets.yml",
        ".netrc",
        "_netrc",
        ".npmrc",
        ".pypirc",
        "app.sqlite3",
        "app.sqlite3-wal",
        "app.sqlite3-shm",
        "ntuser.dat",
    }
)

_ALLOWED_ENV_TEMPLATES = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
    }
)

_SENSITIVE_FILE_SUFFIXES = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
        ".kdbx",
        ".ppk",
    }
)

_SENSITIVE_SSH_KEY_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
_WINDOWS_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![\\/])")


def is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or Windows directory junction."""
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def normalize_local_dir_path_str(raw_path: str) -> str:
    """Normalize an absolute local directory path string without trailing slash (except drive roots)."""
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    if cleaned.startswith(("\\\\", "//")):
        return cleaned
    if _WINDOWS_DRIVE_RELATIVE_RE.match(cleaned):
        return cleaned
    return os.path.normpath(cleaned)


def _is_path_equal_or_child(candidate: Path, forbidden: Path) -> bool:
    cand_norm = os.path.normcase(os.path.normpath(str(candidate)))
    forb_norm = os.path.normcase(os.path.normpath(str(forbidden)))
    if cand_norm == forb_norm:
        return True
    prefix = forb_norm if forb_norm.endswith(os.sep) else forb_norm + os.sep
    return cand_norm.startswith(prefix)


def _check_single_candidate_root(candidate: Path, *, app_root_dir: Optional[Path]) -> Optional[str]:
    norm_str = os.path.normpath(str(candidate))
    cand_path = Path(norm_str)

    if cand_path == cand_path.parent:
        return "禁止将整个磁盘根目录或系统根目录加入白名单"

    parts_lower = [part.lower() for part in cand_path.parts]
    for part in parts_lower:
        if part in _FORBIDDEN_COMPONENT_NAMES or part == ".git":
            return f"禁止将敏感系统或凭据目录（{part}）加入白名单"

    # Windows drive top-level checks (e.g. C:\Windows, C:\Users, C:\Users\<name>)
    if _WINDOWS_DRIVE_RE.match(norm_str):
        # parts on Windows: ('C:\\', 'Users', 'Alice', ...)
        if len(parts_lower) >= 2:
            top = parts_lower[1]
            if top in _FORBIDDEN_WINDOWS_TOP_DIRS:
                return f"禁止将系统目录（{cand_path.parts[1]}）加入白名单"
            if top == "users" and len(parts_lower) <= 3:
                return "禁止将 Users 目录或用户主目录根路径直接加入白名单，请选择其下的具体子目录（如 Documents/Notes）"
    else:
        posix_norm = norm_str.replace("\\", "/")
        for prefix in _FORBIDDEN_POSIX_PREFIXES:
            if posix_norm == prefix or posix_norm.startswith(prefix + "/"):
                return f"禁止将系统目录（{prefix}）加入白名单"
        if posix_norm in ("/home", "/Users"):
            return "禁止将用户总目录直接加入白名单，请选择具体子目录"

    # Also protect the current process user home root itself and Windows env system dirs
    try:
        home_path = Path.home().resolve()
        if os.path.normcase(os.path.normpath(str(cand_path))) == os.path.normcase(os.path.normpath(str(home_path))):
            return "禁止将用户主目录根路径直接加入白名单，请选择其下的具体子目录"
    except OSError:
        pass

    for env_key in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "APPDATA", "LOCALAPPDATA"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val and _is_path_equal_or_child(cand_path, Path(env_val)):
            return f"禁止将系统或应用数据目录（{env_key}）加入白名单"

    if app_root_dir is not None:
        resolved_app = app_root_dir.resolve()
        if os.path.normcase(os.path.normpath(str(cand_path))) == os.path.normcase(os.path.normpath(str(resolved_app))):
            return "禁止将 Silica 程序根目录直接加入白名单（包含配置密钥与数据库）"
        for protected_sub in ("config", "data", ".silica-local", "logs"):
            if _is_path_equal_or_child(cand_path, resolved_app / protected_sub):
                return f"禁止将 Silica 的 {protected_sub}/ 目录加入白名单"

    return None


def check_forbidden_local_dir_path(
    raw_path: str | Path,
    *,
    app_root_dir: Optional[Path] = None,
) -> Optional[str]:
    """Return a human-readable rejection reason if raw_path cannot be whitelisted, else None."""
    raw = str(raw_path).strip().strip('"').strip("'")
    if not raw:
        return "目录路径不能为空"
    if "\x00" in raw or "\r" in raw or "\n" in raw:
        return "目录路径包含非法控制字符"
    if raw.startswith(("\\\\", "//")):
        return "禁止使用 UNC 网络共享路径或设备路径"
    if _WINDOWS_DRIVE_RELATIVE_RE.match(raw):
        return "必须填写带盘符斜杠的完整绝对路径（如 D:\\Notes）"

    candidate = Path(raw)
    if not candidate.is_absolute():
        return "必须填写绝对路径（如 D:\\Notes）"

    reason = _check_single_candidate_root(candidate, app_root_dir=app_root_dir)
    if reason is not None:
        return reason

    if candidate.exists():
        if is_link_or_junction(candidate):
            return "白名单根目录禁止为符号链接或目录联接"
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            return f"无法解析目录路径：{exc}"
        resolved_reason = _check_single_candidate_root(resolved, app_root_dir=app_root_dir)
        if resolved_reason is not None:
            return resolved_reason

    return None


def is_sensitive_local_path(path: Path, *, app_root_dir: Optional[Path] = None) -> bool:
    """Return True if a file or directory inside a whitelisted root must stay hidden/inaccessible."""
    parts_lower = [part.lower() for part in path.parts]
    for part in parts_lower:
        if part in _FORBIDDEN_COMPONENT_NAMES:
            return True

    if app_root_dir is not None:
        resolved_app = app_root_dir.resolve()
        for protected_sub in ("config", "data", ".silica-local", "logs"):
            if _is_path_equal_or_child(path, resolved_app / protected_sub):
                return True

    name_lower = path.name.lower()
    if name_lower in _SENSITIVE_EXACT_FILENAMES:
        return True
    if name_lower.startswith(".env.") and name_lower not in _ALLOWED_ENV_TEMPLATES:
        return True
    if path.suffix.lower() in _SENSITIVE_FILE_SUFFIXES:
        return True
    for prefix in _SENSITIVE_SSH_KEY_PREFIXES:
        if name_lower == prefix or (name_lower.startswith(prefix + ".") and not name_lower.endswith(".pub")):
            return True
    if len(parts_lower) >= 2 and parts_lower[-2] == ".git" and name_lower in ("config", "credentials", "packed-refs"):
        return True
    return False
