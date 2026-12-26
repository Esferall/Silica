"""One-time setup of a new, explicitly requested Antigravity Bot profile."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from maibot_mcp.core.config import AppConfig
from maibot_mcp.core.local_dir_security import is_link_or_junction
from maibot_mcp.mcp_gateway.auth import GrantManager

from .agy_process import isolated_agy_home

_PENDING = ".silica-first-login"


def new_profile_available() -> bool:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    root = local / "maibot-mcp-agy"
    # Missing markers in previously used directories may be a deliberate opt-out.
    return (
        local.is_absolute()
        and local.is_dir()
        and not is_link_or_junction(root)
        and not os.path.lexists(root / "isolated-login.enabled")
        and not os.path.lexists(root / "bot-profile")
    )


def create_profile(data_dir: Path) -> Path:
    if not new_profile_available():
        raise RuntimeError("独立目录已存在或不可用")
    root = Path(os.environ["LOCALAPPDATA"]) / "maibot-mcp-agy"
    root.mkdir(exist_ok=True)
    home = root / "bot-profile"
    home.mkdir(mode=0o700)
    (home / _PENDING).write_text(str(data_dir.resolve()), encoding="utf8")
    (root / "isolated-login.enabled").touch(exist_ok=False)
    if isolated_agy_home() != home:
        raise RuntimeError("独立登录目录不可用")
    return home


def pending_profile(data_dir: Path, grants: GrantManager) -> Path | None:
    home = isolated_agy_home()
    if home is None:
        return None
    pending = home / _PENDING
    if not pending.is_file() or is_link_or_junction(pending):
        return None
    if pending.read_text(encoding="utf8") != str(data_dir.resolve()):
        return None
    directory = home / ".gemini" / "config"
    if is_link_or_junction(directory.parent) or is_link_or_junction(directory):
        raise ValueError("Bot 的 MCP 配置目录不能是链接")
    if (
        os.environ.get("MAIBOT_MCP_TOKEN", "").strip()
        or os.path.lexists(directory / "mcp_config.json")
        or grants.list_grants_sync()
    ):
        # Once an operator supplies credentials we must never recreate revoked grants.
        pending.unlink()
        return None
    return home


def provision(home: Path, cfg: AppConfig, url: str, grants: GrantManager) -> None:
    endpoint = urlsplit(url)
    if (
        endpoint.scheme != "http"
        or endpoint.hostname not in ("127.0.0.1", "::1", "localhost")
        or endpoint.path != "/mcp"
    ):
        raise ValueError("首次自动接入只支持本机 MCP 地址")
    onebot = cfg.onebot
    sessions = [f"qq:private:{uid}" for uid in onebot.allow_users if uid.isdecimal() and uid not in onebot.ban_user_ids]
    sessions.extend(f"qq:group:{gid}" for gid in onebot.allow_groups if gid.isdecimal())
    if not onebot.enabled or not sessions:
        raise ValueError("请先启用 OneBot 并填写允许的私聊账号或群号，再启动值守。")
    directory = home / ".gemini" / "config"
    if isolated_agy_home() != home or is_link_or_junction(directory.parent) or is_link_or_junction(directory):
        raise ValueError("Bot 独立登录目录不可用")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "mcp_config.json"
    # Create exclusively: a manual configuration always takes priority.
    grant, token = grants.create_grant_sync(name="Silica 内置值守", allowed_session_ids=sessions)
    config = {"mcpServers": {"maibot-mcp": {"serverUrl": url, "headers": {"Authorization": "Bearer " + token}}}}
    created = False
    try:
        with open(target, "x", encoding="utf8", opener=private_open) as out:
            created = True
            json.dump(config, out, ensure_ascii=False, indent=2)
    except OSError:
        grants.delete_grant_sync(grant.grant_id)
        if created:
            target.unlink(missing_ok=True)
        raise
    (home / _PENDING).unlink(missing_ok=True)


def private_open(name: str, flags: int) -> int:
    return os.open(name, flags, 0o600)
