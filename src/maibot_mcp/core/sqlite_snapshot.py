"""Byte-stable SQLite snapshots. Only disposable copies are ever opened by SQLite."""

from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_wal(path: Path) -> None:
    """Reject torn copies before SQLite can silently ignore a damaged commit.

    The checks cover the current WAL generation. A checkpoint may leave
    already-committed frames of the previous generation at the end of the file.
    See https://www.sqlite.org/fileformat.html#the_write_ahead_log .
    """
    wal = path.with_name(path.name + "-wal")
    if not wal.exists() or not wal.stat().st_size:
        return
    with wal.open("rb") as stream, path.open("rb") as main:
        header = stream.read(32)
        if len(header) != 32:
            raise RuntimeError("SQLite WAL 头部不完整")
        magic, version, page = struct.unpack_from(">3I", header)
        page_size = int.from_bytes(main.read(18)[16:18], "big")
        if page_size == 1:
            page_size = 65536
        if magic not in (0x377F0682, 0x377F0683) or version != 3007000 or (
            page != page_size or not 512 <= page <= 65536 or page & (page - 1)
        ):
            raise RuntimeError("SQLite WAL 格式异常或页面与主库不一致")
        if (wal.stat().st_size - 32) % (page + 24):
            raise RuntimeError("SQLite WAL 尾部写入不完整")
        pair = struct.Struct("<II" if magic == 0x377F0682 else ">II")
        first = second = 0

        def check(data: bytes, expected: bytes) -> None:
            nonlocal first, second
            for a, b in pair.iter_unpack(data):
                first = (first + a + second) & 0xFFFFFFFF
                second = (second + b + first) & 0xFFFFFFFF
            if struct.pack(">II", first, second) != expected:
                raise RuntimeError("SQLite WAL 校验失败，请保留源数据并核对写入状态")

        check(header[:24], header[24:])
        while frame := stream.read(page + 24):
            if frame[8:16] != header[16:24]:
                # A reset increments the first salt, invalidating older frames.
                if (int.from_bytes(frame[8:12], "big") + 1) % (1 << 32) != int.from_bytes(header[16:20], "big"):
                    raise RuntimeError("SQLite WAL 存在无法识别的记录代次")
                break
            check(frame[:8] + frame[24:], frame[16:24])


class _SnapshotReader(sqlite3.Connection):
    temp: tempfile.TemporaryDirectory[str] | None = None

    def close(self) -> None:
        super().close()
        temp, self.temp = self.temp, None
        if temp is not None:
            temp.cleanup()


def open_snapshot(path: Path) -> sqlite3.Connection:
    """Open a stable copy of the DB and WAL. Pending writes are never discarded.

    A read-only SQLite connection on the original can create WAL/SHM sidecars.
    Compare bytes before and after staging instead. Reject a possibly hot rollback
    journal rather than attempting any recovery on the original.
    """
    source = path.resolve(strict=True)
    wal = source.with_name(source.name + "-wal")
    journal = source.with_name(source.name + "-journal")
    if wal.is_symlink() or journal.is_symlink():
        raise ValueError("SQLite 日志路径不能是符号链接")

    def signatures() -> dict[Path, str]:
        if journal.exists() and journal.stat().st_size:
            raise RuntimeError("发现未完成的 SQLite 回滚日志，请在源端正常关闭后重试")
        return {p: file_digest(p) for p in (source, wal) if p.is_file()}

    for _ in range(3):
        temp = tempfile.TemporaryDirectory(prefix="silica-sqlite-")
        staged = Path(temp.name) / "snapshot.db"
        conn = None
        try:
            before = signatures()
            for part, digest in before.items():
                dest = staged if part == source else staged.with_name("snapshot.db-wal")
                shutil.copyfile(part, dest)
                if file_digest(dest) != digest:
                    break
            else:
                if source in before and before == signatures():
                    validate_wal(staged)
                    conn = sqlite3.connect(
                        f"{staged.as_uri()}?mode=ro", uri=True, timeout=15.0, factory=_SnapshotReader
                    )
                    conn.row_factory = sqlite3.Row
                    conn.temp = temp
                    return conn
        except FileNotFoundError:
            if not source.exists():
                raise
        finally:
            if conn is None:
                temp.cleanup()
    raise RuntimeError("SQLite 源文件在复制期间发生变化，请停止源端写入后重试")
