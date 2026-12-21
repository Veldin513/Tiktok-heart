"""One bounded, event-driven subscription per open journal request."""
from __future__ import annotations

import ctypes
import hashlib
import os
import time
from contextlib import ExitStack, suppress
from pathlib import Path

_TIMEOUT_SECONDS = 30


def revision_for(path: Path) -> str:
    """Return a path-bound opaque revision without reading the journal body."""
    digest = hashlib.blake2s(os.fsencode(path), digest_size=12)
    try:
        info = path.stat()
    except FileNotFoundError:
        digest.update(b'missing')
    else:
        digest.update(f':{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}'.encode())
    return digest.hexdigest()


if os.name == 'nt':
    from ctypes import wintypes as w

    _kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _winsock = ctypes.WinDLL('ws2_32')
    _kernel.FindFirstChangeNotificationW.argtypes = [w.LPCWSTR, w.BOOL, w.DWORD]
    _kernel.FindFirstChangeNotificationW.restype = w.HANDLE
    _kernel.FindNextChangeNotification.argtypes = [w.HANDLE]
    _kernel.FindCloseChangeNotification.argtypes = [w.HANDLE]
    _kernel.CreateEventW.argtypes = [w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR]
    _kernel.CreateEventW.restype = w.HANDLE
    _kernel.OpenEventW.argtypes = [w.DWORD, w.BOOL, w.LPCWSTR]
    _kernel.OpenEventW.restype = w.HANDLE
    _kernel.SetEvent.argtypes = [w.HANDLE]
    _kernel.ResetEvent.argtypes = [w.HANDLE]
    _kernel.CloseHandle.argtypes = [w.HANDLE]
    _kernel.WaitForMultipleObjects.argtypes = [w.DWORD, ctypes.POINTER(w.HANDLE), w.BOOL, w.DWORD]
    _kernel.WaitForMultipleObjects.restype = w.DWORD
    _winsock.WSAEventSelect.argtypes = [ctypes.c_size_t, w.HANDLE, w.LONG]


def _event_name(path: Path) -> str:
    key = os.fsencode(os.path.normcase(os.path.abspath(path)))
    return 'Local\\TikTokHeart.Journal.' + hashlib.blake2s(key, digest_size=16).hexdigest()


def notify_change(path: Path) -> None:
    """Wake existing readers when stdout is flushed but its handle stays open."""
    if os.name == 'nt':
        event = _kernel.OpenEventW(0x02, False, _event_name(path))  # EVENT_MODIFY_STATE
        if event:
            try:
                _kernel.SetEvent(event)
            finally:
                _kernel.CloseHandle(event)


def _wait_windows(path, revision, connection):
    with ExitStack() as cleanup:
        # FILE_NOTIFY_CHANGE_FILE_NAME | SIZE | LAST_WRITE covers rotation and creation.
        change = _kernel.FindFirstChangeNotificationW(str(path.parent), False, 0x01 | 0x08 | 0x10)
        if not change or change == w.HANDLE(-1).value:
            return None
        cleanup.callback(_kernel.FindCloseChangeNotification, change)
        # Windows can postpone LAST_WRITE until stdout closes. Use a named
        # event for a buffered writer instead of forcing the OS to sync to disk.
        pulse = _kernel.CreateEventW(None, True, False, _event_name(path))
        if not pulse:
            return None
        cleanup.callback(_kernel.CloseHandle, pulse)
        # Subscribe before checking the revision so a concurrent write is never lost.
        if revision_for(path) != revision:
            return True
        close = _kernel.CreateEventW(None, True, False, None)
        if not close:
            return None
        cleanup.callback(_kernel.CloseHandle, close)
        timeout = connection.gettimeout()
        sock = connection.fileno()
        if sock < 0 or _winsock.WSAEventSelect(sock, close, 0x20):  # FD_CLOSE
            return None
        # WSAEventSelect makes a socket nonblocking. Undo the subscription
        # and restore Python's socket mode before writing the HTTP response.
        cleanup.callback(connection.settimeout, timeout)
        cleanup.callback(_winsock.WSAEventSelect, sock, None, 0)
        handles = (w.HANDLE * 3)(close, change, pulse)
        end = time.monotonic() + _TIMEOUT_SECONDS
        while (remaining := end - time.monotonic()) > 0:
            result = _kernel.WaitForMultipleObjects(len(handles), handles, False, max(1, int(remaining * 1000)))
            if result in (0, 258):  # FD_CLOSE or WAIT_TIMEOUT
                return False
            if result == 1:
                if not _kernel.FindNextChangeNotification(change):
                    return None
            elif result == 2:
                # Another view can be between its initial snapshot and wait.
                # Leave the pulse set for it; the final handle releases it.
                if revision_for(path) != revision:
                    return True
                if not _kernel.ResetEvent(pulse):
                    return None
            else:
                return None
            if revision_for(path) != revision:
                return True
        return False


def wait_for_change(adapter, name, profile_key, revision, connection) -> dict[str, bool]:
    from yara_app.journal_reader import LOG_LABELS, PROFILE_LOGS

    if name not in LOG_LABELS:
        raise ValueError('Выберите доступный источник журнала.')
    path = adapter.log_files(profile_key if name in PROFILE_LOGS else None)[name]
    changed = None
    if os.name == 'nt' and connection is not None:
        with suppress(OSError):
            changed = _wait_windows(path, revision, connection)
    return {'changed': bool(changed), 'supported': changed is not None}
