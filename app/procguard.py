"""Keep helper processes from outliving the app (Windows job object).

Without this, a crashed or force-closed application leaves FFmpeg / MediaMTX
running: the RTSP port stays busy and the CPU keeps encoding. Assigning the
children to a job object with KILL_ON_JOB_CLOSE makes Windows terminate them
as soon as the application dies, even when it is killed from Task Manager.

On other platforms this class is a no-op.
"""

from __future__ import annotations

import ctypes
import os

_IS_WINDOWS = os.name == "nt"
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JobObjectExtendedLimitInformation = 9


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


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class ProcessGuard:
    """Assigns child processes to a kill-on-close job object."""

    def __init__(self) -> None:
        self._job = None
        self._kernel32 = None
        if not _IS_WINDOWS:
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                job,
                _JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(job)
                return
            self._job = job
            self._kernel32 = kernel32
        except Exception:  # pragma: no cover - never break startup
            self._job = None

    @property
    def active(self) -> bool:
        return self._job is not None

    def assign(self, proc) -> None:
        if self._job is None or proc is None:
            return
        try:
            handle = getattr(proc, "_handle", None)
            if handle:
                self._kernel32.AssignProcessToJobObject(self._job, int(handle))
        except Exception:  # pragma: no cover
            pass

    def close(self) -> None:
        if self._job is None:
            return
        try:
            self._kernel32.CloseHandle(self._job)
        except Exception:  # pragma: no cover
            pass
        self._job = None
