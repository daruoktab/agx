"""Cross-platform locks and readiness checks for curl stdout pipes."""

import os
import selectors
import time

if os.name == "nt":
    import _winapi
    import ctypes
    import msvcrt
    import weakref
    from ctypes import wintypes

    # Lock one byte at offset zero, including on empty lock files. LK_LOCK
    # only retries ten times, whereas the Unix callers expect blocking locks.
    def flock(fd: int, operation: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        if operation == LOCK_UN:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except PermissionError:
                time.sleep(0.025)

    LOCK_EX = msvcrt.LK_NBLCK
    LOCK_UN = msvcrt.LK_UNLCK

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel.CreateEventW.restype = wintypes.HANDLE
    _kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel.OpenEventW.restype = wintypes.HANDLE
    _kernel.SetEvent.argtypes = [wintypes.HANDLE]
    _kernel.SetEvent.restype = wintypes.BOOL

    def _event_name(pid: int, task_id: str) -> str:
        return f"Local\\agx-{pid}-{task_id}"

    class WorkerEvent:
        """A Windows worker owns this event for its lifetime, even across MCP restarts."""

        def __init__(self, task_id: str):
            self.handle = _kernel.CreateEventW(None, True, False, _event_name(os.getpid(), task_id))
            if not self.handle:
                raise ctypes.WinError(ctypes.get_last_error())
            weakref.finalize(self, _winapi.CloseHandle, self.handle)

        def wait(self, timeout: float) -> bool:
            return _winapi.WaitForSingleObject(self.handle, int(timeout * 1000)) == _winapi.WAIT_OBJECT_0

        def is_set(self) -> bool:
            return self.wait(0)

    def worker_event_exists(pid: int, task_id: str, *, cancel: bool = False) -> bool:
        # EVENT_MODIFY_STATE. Never signal a process based solely on its PID.
        handle = _kernel.OpenEventW(0x0002, False, _event_name(pid, task_id))
        if not handle:
            return False
        try:
            return not cancel or bool(_kernel.SetEvent(handle))
        finally:
            _winapi.CloseHandle(handle)
else:
    from fcntl import LOCK_EX, LOCK_UN, flock  # noqa: F401


class PipeReader:
    """Read a pipe with a deadline. None means timeout, b'' means EOF."""

    def __init__(self, fd: int):
        self.fd = fd
        self.selector = None
        if os.name == "nt":
            self.handle = msvcrt.get_osfhandle(fd)
        else:
            self.selector = selectors.DefaultSelector()
            self.selector.register(fd, selectors.EVENT_READ)

    def read(self, timeout: float) -> bytes | None:
        if self.selector is not None:
            if not self.selector.select(timeout):
                return None
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    available, _ = _winapi.PeekNamedPipe(self.handle, 0)
                except BrokenPipeError:
                    return b""
                if available:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                time.sleep(min(0.01, remaining))
        return os.read(self.fd, 65536)

    def close(self) -> None:
        if self.selector is not None:
            self.selector.close()
