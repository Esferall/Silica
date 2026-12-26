"""Start the configured Silica runtime unless the local-only console is requested."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import uvicorn

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.webui.console import create_offline_app


def serve_offline(config: ConfigManager, *, port: int | None = None) -> None:
    app = create_offline_app(config)
    port = port or config.config.server.webui_port
    print(f"Silica 离线控制台 http://127.0.0.1:{port}/  登录文件 {app.state.webui_auth.path}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, timeout_graceful_shutdown=3)


def cli_main() -> None:
    parser = argparse.ArgumentParser(description="Silica · 默认在线启动，按配置运行服务")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="存放 config、data 和 logs 的目录")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="仅打开本机离线控制台，不运行聊天服务")
    mode.add_argument("--online", action="store_true", help="启动配置中已开启的接入、MCP、桥接和后台任务（默认）")
    parser.add_argument("--port", type=int, help="与 --offline 一起使用，临时指定离线控制台端口")
    args = parser.parse_args()
    if args.port is not None and (not args.offline or not 1024 <= args.port <= 65535):
        parser.error("--port 仅可与 --offline 一起使用，范围为 1024–65535")
    if args.offline:
        serve_offline(ConfigManager(args.root), port=args.port)
        return

    from maibot_mcp.main import AppRuntime

    runtime = AppRuntime(args.root)
    try:
        asyncio.run(runtime.run_forever())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli_main()
