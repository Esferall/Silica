"""Shared ACP permission checks. Also run by agy as a stdlib-only PreToolUse hook."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
from typing import Any


def _within(path: Path, rule: str) -> bool:
    if rule == "read_file(*)":
        return True
    if not rule.startswith("read_file(") or not rule.endswith(")"):
        return False
    root = Path(rule[10:-1])
    # Ignore legacy CLI's drive-less duplicates on Windows.
    return root.is_absolute() and path.is_relative_to(root.resolve())


def permitted(settings: dict[str, Any], name: str, args: Any) -> bool:
    """Apply the same allow/deny entries as the channel and fallback factories."""
    if not isinstance(args, dict):
        return False
    permissions = settings["permissions"]
    deny = permissions["deny"]
    allow = permissions["allow"]
    if name == "search_web":
        # Only foreground channels advertise Antigravity's own search tool.
        return "mcp(maibot-mcp/*)" in allow and "mcp(*)" not in deny
    if name == "call_mcp_tool":
        if args.get("ServerName") != "maibot-mcp":
            return False
        tool = args.get("ToolName")
        if not isinstance(tool, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", tool):
            return False
        if set(args) - {"ServerName", "ToolName", "Arguments"}:
            return False
        rules = {"mcp(*)", "mcp(maibot-mcp/*)", f"mcp(maibot-mcp/{tool})"}
        return not rules.intersection(deny) and bool(rules.intersection(allow))
    if name != "read_file":
        return False
    value = args.get("Path")
    if not isinstance(value, str) or not value or value.startswith(("\\\\", "//")):
        return False
    raw = Path(value)
    if not raw.is_absolute() or (os.name == "nt" and ":" in value[len(raw.drive) :]):
        return False
    try:
        path = raw.resolve(strict=True)
        if not path.is_file() or any(_within(path, r) for r in deny):
            return False
        return any(_within(path, r) for r in allow)
    except (OSError, ValueError, RuntimeError):
        return False


def main() -> None:
    allowed = False
    try:
        tool = json.loads(sys.stdin.buffer.read())["toolCall"]
        policy = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        allowed = permitted(policy, tool["name"], tool.get("args", {}))
    except Exception:
        # A faulty workspace hook is otherwise ignored by agy. Always emit a decision.
        allowed = False
    print(
        json.dumps(
            {"decision": "allow"} if allowed else {"decision": "deny", "reason": "Outside Silica tool permissions"}
        )
    )


if __name__ == "__main__":
    main()
