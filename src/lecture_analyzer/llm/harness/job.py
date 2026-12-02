"""Win32 Job Object：让宿主进程崩溃时由系统强制收割 Harness 子进程树。

本机 Harness 的常驻/一次性 CLI 子进程都挂在 Broker 宿主的 Job Object 下（KILL_ON_JOB_CLOSE）。
宿主进程正常退出时会先走 kill_tree；这里只兜底"宿主崩溃/被强杀"的残留：进程一死，OS 关闭 Job 句柄，
内核自动结束 Job 内所有进程。只有 Broker 启动时才会创建 Job；没有 Broker 的直连调用 assign 是空操作。
"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import threading
from ctypes import wintypes

_LOG = logging.getLogger(__name__)

_JOBS_LOCK = threading.Lock()
_JOBS_HANDLE = None
_KERNEL32 = None

# JobObjectExtendedLimitInformation 的信息类编号（见 winnt.h）
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        # ULONG_PTR：32/64 位下都与指针同宽，用 c_size_t 表示
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32():
    """返回配置好 restype/argtypes 的 kernel32（避免 64 位句柄被 c_int 截断）。"""
    global _KERNEL32
    if os.name != "nt":
        return None
    if _KERNEL32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        _KERNEL32 = kernel32
    return _KERNEL32


def pid_alive(pid: int) -> bool:
    """判断进程是否存活；Windows 用 OpenProcess + GetExitCodeProcess 防 PID 复用误判。"""
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False
    kernel32 = _kernel32()
    # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    handle = kernel32.OpenProcess(0x1000 | 0x00100000, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def create_harness_job() -> None:
    """创建 Harness Job Object（幂等）。失败只记日志，不影响正常调用与 kill_tree 兜底。"""
    global _JOBS_HANDLE
    if os.name != "nt":
        return
    with _JOBS_LOCK:
        if _JOBS_HANDLE:
            return
        kernel32 = _kernel32()
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok:
            kernel32.CloseHandle(handle)
            return
        _JOBS_HANDLE = handle


def close_harness_job() -> None:
    """关闭 Job Object：触发 KILL_ON_JOB_CLOSE，结束仍挂在 Job 里的所有子进程。"""
    global _JOBS_HANDLE
    if os.name != "nt":
        return
    with _JOBS_LOCK:
        if _JOBS_HANDLE is None:
            return
        _kernel32().CloseHandle(_JOBS_HANDLE)
        _JOBS_HANDLE = None


def assign_harness_child(process: subprocess.Popen[bytes]) -> None:
    """把刚启动的 Harness 子进程挂进 Job Object（未创建 Job 或进程已结束时为空操作）。"""
    if os.name != "nt" or _JOBS_HANDLE is None or process.poll() is not None:
        return
    try:
        ok = _kernel32().AssignProcessToJobObject(_JOBS_HANDLE, process._handle)
    except OSError:
        # 子进程可能已在其它 Job 里（某些嵌套 Job 不支持），忽略；超时/异常时仍有 kill_tree 兜底
        return
    if not ok:
        # Win32 BOOL 返回 0 表示调用失败（此时不会抛 OSError）；只记日志，不抛给调用方，仍有 kill_tree 兜底
        _LOG.warning("把 Harness 子进程（pid=%s）挂入 Job Object 失败", process.pid)
