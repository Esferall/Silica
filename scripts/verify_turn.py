"""Workspace-only AGY reminder. No subprocesses, chat data or global settings."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".pytest_cache" / "verification"


def snapshot(kind: str) -> dict[str, str]:
    if kind == "python":
        files = [ROOT / name for name in ("pyproject.toml", "uv.lock", ".basedpyright/baseline.json")]
        for folder in ("src", "tests", "scripts"):
            files.extend((ROOT / folder).rglob("*.py"))
    else:
        web = ROOT / "webui-frontend"
        files = [p for p in web.glob("*") if p.is_file()]
        for folder in (web / "src", ROOT / "src/maibot_mcp/webui/static"):
            files.extend(folder.rglob("*"))
    return {
        p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in files if p.is_file()
    }


def _digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def invalidate(kind: str) -> None:
    (CACHE / f"{kind}.json").unlink(missing_ok=True)


def record(kind: str, files: dict[str, str], hits: list[str], cases: list[str]) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    receipt = {"at": time.time_ns(), "digest": _digest(files), "hits": hits, "cases": cases}
    (CACHE / f"{kind}.json").write_text(json.dumps(receipt), encoding="utf-8")


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def handle(payload: dict[str, Any]) -> dict[str, str]:
    event = payload.get("hookEventName")
    cid = payload.get("conversationId")
    cwd = Path(payload.get("cwd") or ".").resolve()
    if not cid or not payload.get("cwd") or not cwd.is_relative_to(ROOT) or cwd.is_relative_to(ROOT / "data"):
        return {}
    state = CACHE / (hashlib.sha256(cid.encode()).hexdigest() + ".json")
    kinds = ("python", "webui")
    if event == "PreInvocation" and not payload.get("invocationNum", 0):
        CACHE.mkdir(parents=True, exist_ok=True)
        start = {"at": time.time_ns(), **{k: snapshot(k) for k in kinds}}
        state.write_text(json.dumps(start), encoding="utf-8")
    if event != "Stop" or payload.get("terminationReason") != "NO_TOOL_CALL":
        return {}
    before = _read(state)
    if not before or payload.get("continuationActive") or payload.get("executionNum", 0):
        return {"decision": "allow"}
    missing = []
    for kind in kinds:
        old, new = before[kind], snapshot(kind)
        changed = {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}
        if not changed:
            continue
        receipt = _read(CACHE / f"{kind}.json")
        if receipt.get("at", 0) < before["at"] or receipt.get("digest") != _digest(new):
            missing.append("--webui" if kind == "webui" else "Python --case / --hit")
        elif kind == "python":
            hit_files = {(ROOT / t.rpartition(":")[0]).resolve() for t in receipt["hits"]}
            tests = {(ROOT / case.split("::")[0]).resolve() for case in receipt["cases"]}
            for path in sorted(changed & new.keys()):
                if path.startswith("src/") and (ROOT / path).resolve() not in hit_files:
                    missing.append(f"--hit {path}:LINE")
                if path.startswith("tests/test_") and ROOT / "tests" not in tests and ROOT / path not in tests:
                    missing.append(f"--case {path}")
    if not missing:
        return {"decision": "allow"}
    return {
        "decision": "continue",
        "reason": "本轮改动缺少对应版本的验收记录。按 AGENTS.md 运行 scripts/check.py 并核对行为断言。"
        "若已用其他方式验证或无法执行，明确列出证据与未验项。不要为通过检查擅自部署或改基线。"
        + " ".join(missing[:8]),
    }


if __name__ == "__main__":
    print(json.dumps(handle(json.load(sys.stdin))))
