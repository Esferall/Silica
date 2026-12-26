"""Guard the gap between two atomic directory renames on the same filesystem."""

from __future__ import annotations

import json
from pathlib import Path

WORK = ".silica-local/transfer"


def require_complete(root: Path) -> None:
    record = root / WORK / "state.json"
    if not record.parent.exists():
        return
    if not record.is_file() or record.is_symlink() or record.parent.is_symlink() or record.parent.is_junction():
        raise RuntimeError("迁移记录缺失或路径异常，请保留暂存目录并先核对数据")
    try:
        state = json.loads(record.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise RuntimeError("无法验证迁移状态，已阻止启动") from exc
    if not isinstance(state, dict) or state.get("phase") != "installed":
        raise RuntimeError("个人数据迁移未完成或已撤回，请先检查迁移报告，不要创建空库")
    if not all((root / rel).is_file() for rel in ("data/app.sqlite3", "config/config.toml")):
        raise RuntimeError("个人数据不完整，已阻止创建空库")
