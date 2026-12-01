"""Foreground a visible verification tab and its Windows browser window."""
import asyncio
import ctypes
from ctypes import wintypes
import sys
from uuid import uuid4


def _activate(marker: str):
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    handles = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.FlashWindow.argtypes = (wintypes.HWND, wintypes.BOOL)

    @callback_type
    def visit(hwnd, _):
        title = ctypes.create_unicode_buffer(1024)
        user32.GetWindowTextW(hwnd, title, len(title))
        if user32.IsWindowVisible(hwnd) and marker in title.value:
            handles.append(hwnd)
        return True

    user32.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
    user32.EnumWindows(visit, 0)
    if len(handles) != 1:
        return None
    hwnd = handles[0]
    user32.ShowWindowAsync(hwnd, 9)
    user32.SetForegroundWindow(hwnd)
    focused = user32.GetForegroundWindow() == hwnd
    if not focused:
        user32.FlashWindow(hwnd, True)
    return focused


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
