# Adapted for Silica from MaiBot 1.5.0, src/common/atomic_file.py (GPL-3.0).
"""Read and atomically replace an index while other Windows file handles are open."""

from pathlib import Path

import os
import time


def open_shared_reader(path: str, flags: int) -> int:
    """供 open 的 opener 使用，允许读取旧文件时原子替换同名路径。"""
    if os.name != "nt":
        return os.open(path, flags)
    from ctypes import wintypes
    import ctypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    # FILE_SHARE_DELETE 允许读旧快照的同时原子替换文件；普通 Python open 缺少此标志。
    handle = create(path, 0x80000000, 0x1 | 0x2 | 0x4, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
        raise


def replace_file(source: Path, target: Path) -> None:
    for attempt in range(8):
        try:
            _replace_once(source, target)
            return
        except OSError as exc:
            # Windows 扫描器和普通读句柄可能短暂阻止替换，只重试这一次文件提交。
            if os.name != "nt" or exc.winerror not in {5, 32, 33, 1175} or attempt == 7:
                exc.add_note(f"原子替换文件失败: {source} -> {target}; 尝试次数={attempt + 1}")
                raise
            time.sleep(min(0.01 * 2 ** attempt, 0.1))


def _replace_once(source: Path, target: Path) -> None:
    if os.name != "nt" or not target.exists():
        source.replace(target)
        return
    from ctypes import wintypes

    import ctypes

    # MoveFileEx 即使遇到共享删除的读句柄也会拒绝覆盖；ReplaceFile 支持此场景。
    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    ]
    replace.restype = wintypes.BOOL
    if not replace(str(target), str(source), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())
