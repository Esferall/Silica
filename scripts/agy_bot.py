"""Run status, login or usage for the isolated Bot profile, never the desktop."""

import argparse
import subprocess

from maibot_mcp.bridge.agy_process import build_agy_subprocess_env, isolated_agy_home, resolve_agy_executable


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = {"status": ["login", "--status"], "login": ["login"], "usage": ["usage"]}
    parser.add_argument("action", choices=commands, default="status", nargs="?")
    args = parser.parse_args()
    home = isolated_agy_home()
    env = build_agy_subprocess_env()
    if home is None or env.get("USERPROFILE") != str(home):
        parser.error("Bot 独立登录尚未启用，未调用桌面端 agy。")
    return subprocess.run([resolve_agy_executable(), *commands[args.action]], env=env, cwd=home).returncode


if __name__ == "__main__":
    raise SystemExit(main())
