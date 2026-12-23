"""A Windows Job Object over every process a local environment starts (ADR 0027#windows-job-holds-every)."""

from __future__ import annotations

import sys


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _ENDED_EXIT_CODE = 1

    def _kernel32() -> ctypes.WinDLL:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.TerminateJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = [ctypes.c_void_p, wintypes.UINT]
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        return k

    class ProcessJob:
        """One Job Object that does not allow breakaway, so a member's descendants are members too.

        Raises:
            OSError: the host cannot create a Job Object.
        """

        def __init__(self) -> None:
            self._k = _kernel32()
            job = self._k.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            self._job: int | None = job

        def add(self, pid: int) -> bool:
            """Put ``pid`` in the job; False when the process is gone or cannot be assigned."""
            handle = self._k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
            if not handle:
                return False
            try:
                return bool(self._k.AssignProcessToJobObject(self._job, handle))
            finally:
                self._k.CloseHandle(handle)

        def end(self) -> None:
            """End every process in the job and return without waiting; a failure is ignored."""
            if self._job is not None:
                self._k.TerminateJobObject(self._job, _ENDED_EXIT_CODE)

        def close(self) -> None:
            """Close the job's handle once; its members keep running."""
            if self._job is not None:
                self._k.CloseHandle(self._job)
                self._job = None

else:

    class ProcessJob:
        """A host without Job Objects: building one raises `OSError`."""

        def __init__(self) -> None:
            raise OSError("a Job Object needs Windows")

        def add(self, pid: int) -> bool: ...

        def end(self) -> None: ...

        def close(self) -> None: ...
