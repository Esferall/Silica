"""Windows console suppression, Job Object process-tree cleanup, and single-instance OS locks."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

import ctypes
import os
import subprocess
import sys
import time

from .logging import get_logger

logger = get_logger("core.win_process")


def windows_no_window_kwargs() -> Dict[str, Any]:
    """Return subprocess kwargs that suppress flashing console windows on Windows."""
    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        return {
            "creationflags": subprocess.CREATE_NO_WINDOW,
            "startupinfo": startupinfo,
        }
    return {}


def is_pid_running(pid: int) -> bool:
    """Return True if a process with the given OS PID is currently alive (conservative on permission errors)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = ctypes.c_void_p
            # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = k32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED -> process exists
            try:
                exit_code = ctypes.c_uint32(0)
                ok = bool(k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(exit_code)))
                return ok and int(exit_code.value) == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class WindowsJobHandle:
    """Best-effort Windows Job Object with KILL_ON_JOB_CLOSE so child process trees are always reaped."""

    def __init__(self) -> None:
        self._handle: Optional[int] = None
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return

            class _IoCounters(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rt", "wt", "ot")]

            class _BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _ExtLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimit),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _ExtLimit()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                ctypes.c_void_p(handle),
                9,  # JobObjectExtendedLimitInformation
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if ok:
                self._handle = int(handle)
            else:
                k32.CloseHandle(ctypes.c_void_p(handle))
        except Exception as exc:
            logger.debug("创建 Windows Job Object 跳过: %s", exc)

    def assign_pid(self, pid: int) -> bool:
        if self._handle is None or sys.platform != "win32":
            return False
        try:
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            k32.OpenProcess.restype = ctypes.c_void_p
            # PROCESS_SET_QUOTA (0x0100) | PROCESS_TERMINATE (0x0001)
            proc_h = k32.OpenProcess(0x0101, False, int(pid))
            if not proc_h:
                return False
            try:
                return bool(k32.AssignProcessToJobObject(ctypes.c_void_p(self._handle), ctypes.c_void_p(proc_h)))
            finally:
                k32.CloseHandle(ctypes.c_void_p(proc_h))
        except Exception as exc:
            logger.debug("绑定进程 %s 到 Job Object 失败: %s", pid, exc)
            return False

    def close(self) -> None:
        if self._handle is None or sys.platform != "win32":
            return
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))  # type: ignore[attr-defined]
        except Exception as exc:
            logger.debug("关闭 Windows Job Object 异常: %s", exc)
        self._handle = None


class BridgeInstanceLock:
    """Cross-platform non-blocking OS file lock preventing concurrent bridge supervisors on one data_dir."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path.resolve()
        self._fd: Optional[int] = None

    @property
    def is_locked(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        """Acquire exclusive lock without blocking. Returns False if another instance holds it."""
        if self._fd is not None:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        try:
            if sys.platform == "win32":
                import msvcrt

                # Lock byte 0 (ensure at least 1 byte exists before locking).
                os.lseek(fd, 0, os.SEEK_SET)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b" ")
                    os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Record owner metadata after byte 0 (leaving byte 0 locked cleanly on Windows)
            meta = f" pid={os.getpid()} started_at={int(time.time())}\n".encode("utf-8")
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 1 + len(meta))
            os.write(fd, b"L" + meta)
            os.lseek(fd, 0, os.SEEK_SET)
            self._fd = fd
            return True
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            return False

    def holder_info(self) -> str:
        """Best-effort read of lock holder metadata without blocking (skips locked byte 0 on Windows)."""
        try:
            with open(self.lock_path, "rb") as f:
                f.seek(1)
                text = f.read(256).decode("utf-8", errors="replace").strip()
            return text or "unknown"
        except OSError:
            return "locked"

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            logger.debug("释放桥接实例锁异常 (%s): %s", self.lock_path, exc)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
