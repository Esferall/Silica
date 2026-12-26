"""Prove that staging sees committed WAL records but never changes the original directory."""

from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import sqlite3

import pytest

from maibot_mcp.core.sqlite_snapshot import open_snapshot


def test_uncheckpointed_wal_included_and_source_unchanged(tmp_path: Path) -> None:
    seed = tmp_path / "live.db"
    source = tmp_path / "offline"
    source.mkdir()
    path = source / "源目录 #%文件.db"
    live = sqlite3.connect(seed)
    try:
        live.execute("pragma journal_mode=wal")
        live.execute("pragma wal_autocheckpoint=0")
        live.execute("create table history (msg text)")
        live.execute("insert into history values ('kept')")
        live.commit()
        live.execute("insert into history values ('not committed')")
        # Freeze an uncheckpointed installation; Windows locks sections of
        # the transient shared-memory index while the live connection owns it.
        for suffix in ("", "-wal"):
            shutil.copyfile(str(seed) + suffix, str(path) + suffix)

        def snapshot() -> dict[str, str]:
            return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}

        before = snapshot()
        assert path.name + "-wal" in before
        view = open_snapshot(path)
        try:
            assert [row[0] for row in view.execute("select msg from history")] == ["kept"]
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                view.execute("delete from history")
        finally:
            view.close()
        assert snapshot() == before
    finally:
        live.close()


def test_hot_rollback_journal_stops_copy(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite"
    sqlite3.connect(path).close()
    (tmp_path / "history.sqlite-journal").write_bytes(b"pending")
    with pytest.raises(RuntimeError, match="回滚日志"):
        open_snapshot(path)
