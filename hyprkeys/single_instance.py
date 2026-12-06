"""Windows single-instance mutex and wake-event support."""
from __future__ import annotations
import ctypes
import os
from typing import Any

class SingleInstanceGuard:
    """Keep one HyprKeys process per Windows session and notify it on relaunch."""

    MUTEX_NAME = r"Local\HyprKeys_SingleInstance"
    EVENT_NAME = r"Local\HyprKeys_ShowExisting"
    ERROR_ALREADY_EXISTS = 183
    EVENT_MODIFY_STATE = 0x0002
    WAIT_OBJECT_0 = 0x00000000

    def __init__(self, kernel32: Any, mutex_handle: Any, event_handle: Any):
        self.kernel32 = kernel32
        self.mutex_handle = mutex_handle
        self.event_handle = event_handle
        self._closed = False

    @classmethod
    def acquire(cls) -> tuple[bool, "SingleInstanceGuard | None"]:
        """Return (is_primary, guard); a secondary instance wakes the primary."""
        if os.name != "nt":
            return True, None

        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenEventW.restype = wintypes.HANDLE
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD

        mutex_handle = kernel32.CreateMutexW(None, True, cls.MUTEX_NAME)
        if not mutex_handle:
            raise ctypes.WinError(ctypes.get_last_error())

        if ctypes.get_last_error() == cls.ERROR_ALREADY_EXISTS:
            # Create the event here as well: this closes the tiny race where the
            # primary process has created its mutex but not its event yet.
            event_handle = kernel32.OpenEventW(
                cls.EVENT_MODIFY_STATE, False, cls.EVENT_NAME
            )
            if not event_handle:
                event_handle = kernel32.CreateEventW(None, False, False, cls.EVENT_NAME)
            if event_handle:
                kernel32.SetEvent(event_handle)
                kernel32.CloseHandle(event_handle)
            kernel32.CloseHandle(mutex_handle)
            return False, None

        event_handle = kernel32.CreateEventW(None, False, False, cls.EVENT_NAME)
        if not event_handle:
            error = ctypes.get_last_error()
            kernel32.ReleaseMutex(mutex_handle)
            kernel32.CloseHandle(mutex_handle)
            raise ctypes.WinError(error)

        return True, cls(kernel32, mutex_handle, event_handle)

    def wait_for_show_request(self, timeout_ms: int = 500) -> bool:
        if self._closed or not self.event_handle:
            return False
        result = self.kernel32.WaitForSingleObject(self.event_handle, timeout_ms)
        return result == self.WAIT_OBJECT_0

    def wake(self) -> None:
        if not self._closed and self.event_handle:
            self.kernel32.SetEvent(self.event_handle)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.mutex_handle:
            # Release ownership before dropping the event so a new primary
            # instance can start without missing a notification during shutdown.
            self.kernel32.ReleaseMutex(self.mutex_handle)
            self.kernel32.CloseHandle(self.mutex_handle)
            self.mutex_handle = None
        if self.event_handle:
            self.kernel32.CloseHandle(self.event_handle)
            self.event_handle = None
