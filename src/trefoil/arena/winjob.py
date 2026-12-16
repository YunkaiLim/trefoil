"""A Windows job object for one bot process: its memory limit, and its whole process tree
killed when the job is closed (docs/ARENA.md, D79). ``ctypes`` only; imported only on Windows.

The process is started suspended, put in the job, and only then let run. A virtual
environment's ``python.exe`` is a launcher that starts the real interpreter as a process of
its own straight away, so a process put in the job after it has started could leave the
interpreter that runs the bot outside. Started suspended, nothing has run when it joins, and
every process it starts is in the job too."""

from __future__ import annotations

import ctypes
import subprocess
from ctypes import wintypes
from typing import Any

CREATE_SUSPENDED = 0x4  # a creation flag for ``subprocess.Popen``

_LIMIT_PROCESS_MEMORY = 0x100
_LIMIT_JOB_MEMORY = 0x200
_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x400  # no crash dialog keeps a dead bot's process open
_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_EXTENDED_LIMIT_INFORMATION = 9  # JOBOBJECTINFOCLASS values
_ASSOCIATE_COMPLETION_PORT = 7
_MSG_PROCESS_MEMORY_LIMIT, _MSG_JOB_MEMORY_LIMIT = 9, 10  # what the job posts to its port
_PROCESS_SET_QUOTA, _PROCESS_TERMINATE = 0x100, 0x1  # the rights AssignProcessToJobObject needs
_SNAP_THREADS = 0x4
_THREAD_SUSPEND_RESUME = 0x2
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_RESUME_FAILED = 0xFFFFFFFF


class JobError(OSError):
    """A job object call failed."""


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _CompletionPort(ctypes.Structure):
    _fields_ = [("CompletionKey", ctypes.c_void_p), ("CompletionPort", wintypes.HANDLE)]


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD), ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # an own instance: these prototypes stay here


def _api(name: str, restype: Any, *argtypes: Any) -> Any:
    function = getattr(_kernel32, name)
    function.restype, function.argtypes = restype, argtypes
    return function


_HANDLE, _DWORD, _BOOL = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
_CreateJobObject = _api("CreateJobObjectW", _HANDLE, wintypes.LPVOID, wintypes.LPCWSTR)
_SetInformationJobObject = _api("SetInformationJobObject", _BOOL, _HANDLE, ctypes.c_int, wintypes.LPVOID, _DWORD)
_AssignProcessToJobObject = _api("AssignProcessToJobObject", _BOOL, _HANDLE, _HANDLE)
_CreateIoCompletionPort = _api("CreateIoCompletionPort", _HANDLE, _HANDLE, _HANDLE, ctypes.c_size_t, _DWORD)
_GetQueuedCompletionStatus = _api(
    "GetQueuedCompletionStatus", _BOOL, _HANDLE, ctypes.POINTER(_DWORD), ctypes.POINTER(ctypes.c_size_t),
    ctypes.POINTER(ctypes.c_void_p), _DWORD)
_OpenProcess = _api("OpenProcess", _HANDLE, _DWORD, _BOOL, _DWORD)
_CreateToolhelp32Snapshot = _api("CreateToolhelp32Snapshot", _HANDLE, _DWORD, _DWORD)
_Thread32First = _api("Thread32First", _BOOL, _HANDLE, ctypes.POINTER(_ThreadEntry))
_Thread32Next = _api("Thread32Next", _BOOL, _HANDLE, ctypes.POINTER(_ThreadEntry))
_OpenThread = _api("OpenThread", _HANDLE, _DWORD, _BOOL, _DWORD)
_ResumeThread = _api("ResumeThread", _DWORD, _HANDLE)
_CloseHandle = _api("CloseHandle", _BOOL, _HANDLE)


def _failed(call: str) -> JobError:
    code = ctypes.get_last_error()
    return JobError(f"{call} failed: {ctypes.FormatError(code).strip()} (Windows error {code})")


class Job:
    """One job object. Each process in it may commit ``memory_mb`` and all of them together
    ``memory_mb``; a commit past that fails, which Python raises as ``MemoryError``. Closing
    the job, or the end of the process that holds it, kills every process in it.

    ``Popen`` with ``creationflags=job.creationflags`` (suspended), then ``adopt``, then
    ``close`` when the match ends. Raises ``JobError`` when the job cannot be made."""

    creationflags = CREATE_SUSPENDED

    def __init__(self, memory_mb: int) -> None:
        self._port: int | None = None
        self._over = False
        self._job: int | None = _CreateJobObject(None, None)
        if not self._job:
            raise _failed("CreateJobObject")
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = (
            _LIMIT_PROCESS_MEMORY | _LIMIT_JOB_MEMORY | _LIMIT_DIE_ON_UNHANDLED_EXCEPTION | _LIMIT_KILL_ON_JOB_CLOSE)
        limits.ProcessMemoryLimit = limits.JobMemoryLimit = memory_mb * 1024 * 1024
        if not _SetInformationJobObject(self._job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits),
                                        ctypes.sizeof(limits)):
            error = _failed("SetInformationJobObject")
            self.close()
            raise error
        # The port only tells when a process was refused memory; the limit holds without it.
        port = _CreateIoCompletionPort(_INVALID_HANDLE, None, 0, 1)
        if port:
            link = _CompletionPort(None, port)
            if _SetInformationJobObject(self._job, _ASSOCIATE_COMPLETION_PORT, ctypes.byref(link),
                                        ctypes.sizeof(link)):
                self._port = port
            else:
                _CloseHandle(port)

    def adopt(self, proc: subprocess.Popen) -> None:
        """Put a process started with ``CREATE_SUSPENDED`` in the job, then let it run. On
        ``JobError`` the process has run nothing and the caller stops it."""
        handle = _OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, proc.pid)
        if not handle:
            raise _failed("OpenProcess")
        try:
            if not _AssignProcessToJobObject(self._job, handle):
                raise _failed("AssignProcessToJobObject")
        finally:
            _CloseHandle(handle)
        _resume(proc.pid)

    def over_memory(self) -> bool:
        """Whether the job has refused a process memory so far (read from its port)."""
        if self._port:
            message, key, pid = _DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
            while _GetQueuedCompletionStatus(self._port, ctypes.byref(message), ctypes.byref(key),
                                             ctypes.byref(pid), 0):
                self._over = self._over or message.value in (_MSG_PROCESS_MEMORY_LIMIT, _MSG_JOB_MEMORY_LIMIT)
        return self._over

    def close(self) -> None:
        """Close the job: every process still in it is killed."""
        for handle in (self._job, self._port):
            if handle:
                _CloseHandle(handle)
        self._job = self._port = None


def _resume(pid: int) -> None:
    """Let a process started suspended run: resume its threads (a new process has only its first)."""
    snapshot = _CreateToolhelp32Snapshot(_SNAP_THREADS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE:
        raise _failed("CreateToolhelp32Snapshot")
    resumed = 0
    try:
        entry = _ThreadEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = _Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                thread = _OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if not thread:
                    raise _failed("OpenThread")
                try:
                    if _ResumeThread(thread) == _RESUME_FAILED:
                        raise _failed("ResumeThread")
                finally:
                    _CloseHandle(thread)
                resumed += 1
            more = _Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        _CloseHandle(snapshot)
    if not resumed:
        raise JobError(f"process {pid} has no thread to resume")
