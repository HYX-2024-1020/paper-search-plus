"""Foreground a visible verification tab and its Windows browser window."""
import asyncio
import ctypes
from ctypes import wintypes
from pathlib import PureWindowsPath
import sys
from uuid import uuid4


def _process_name(hwnd, user32):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    )
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        path = ctypes.create_unicode_buffer(1024)
        length = wintypes.DWORD(len(path))
        if kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)):
            return PureWindowsPath(path.value).name.casefold()
    finally:
        kernel32.CloseHandle(handle)
    return None


def _activate(marker: str, process_name: str | None = None):
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    handles = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.FlashWindow.argtypes = (wintypes.HWND, wintypes.BOOL)
    user32.GetLastActivePopup.argtypes = (wintypes.HWND,)
    user32.GetLastActivePopup.restype = wintypes.HWND

    @callback_type
    def visit(hwnd, _):
        title = ctypes.create_unicode_buffer(1024)
        user32.GetWindowTextW(hwnd, title, len(title))
        if (user32.IsWindowVisible(hwnd) and marker in title.value
                and (not process_name or _process_name(hwnd, user32) == process_name)):
            handles.append(hwnd)
        return True

    user32.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
    user32.EnumWindows(visit, 0)
    if not handles or (not process_name and len(handles) != 1):
        return None
    hwnd = handles[0]
    if process_name:
        popup = user32.GetLastActivePopup(hwnd)
        if popup and user32.IsWindowVisible(popup):
            hwnd = popup
    user32.ShowWindowAsync(hwnd, 9)
    user32.SetForegroundWindow(hwnd)
    focused = user32.GetForegroundWindow() == hwnd
    if not focused:
        user32.FlashWindow(hwnd, True)
    return focused


async def activate_zotero() -> bool:
    if sys.platform == "win32":
        return bool(await asyncio.to_thread(_activate, "", "zotero.exe"))
    return False


async def bring_to_front(page) -> bool:
    await page.bring_to_front()
    if sys.platform != "win32":
        return False
    marker = "Paper Search " + uuid4().hex
    title = None
    try:
        title = await page.evaluate("(marker) => { const old = document.title; document.title = marker; return old; }", marker)
        for _ in range(8):
            focused = await asyncio.to_thread(_activate, marker)
            if focused is not None:
                return focused
            await asyncio.sleep(0.15)
    except Exception:
        # The page can navigate while the user completes verification.
        return False
    finally:
        if title is not None:
            try:
                await page.evaluate("([marker, title]) => { if (document.title === marker) document.title = title; }", [marker, title])
            except Exception:
                pass
    return False
