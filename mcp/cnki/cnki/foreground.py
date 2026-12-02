"""Foreground a visible verification tab and its Windows browser window."""
import asyncio
import ctypes
from ctypes import wintypes
from pathlib import PureWindowsPath
import sys
from uuid import uuid4


def current_desktop_name() -> str | None:
    """Return the active Windows desktop name (e.g. 'Default' or an isolated sandbox desktop)."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        user32.GetThreadDesktop.argtypes = (wintypes.DWORD,)
        user32.GetThreadDesktop.restype = wintypes.HANDLE
        user32.GetUserObjectInformationW.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
        )
        hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if not hdesk:
            return None
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value or None
    except Exception:
        return None
    return None


def is_interactive_desktop() -> bool:
    """Return False when running inside a hidden Windows desktop (such as a sandboxed CLI runner)."""
    if sys.platform != "win32":
        return True
    name = current_desktop_name()
    return name is None or name.casefold() == "default"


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
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handles = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.IsIconic.argtypes = (wintypes.HWND,)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.BringWindowToTop.argtypes = (wintypes.HWND,)
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.SetWindowPos.argtypes = (
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    )
    user32.FlashWindow.argtypes = (wintypes.HWND, wintypes.BOOL)
    user32.GetLastActivePopup.argtypes = (wintypes.HWND,)
    user32.GetLastActivePopup.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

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

    SW_SHOW = 5
    SW_RESTORE = 9
    HWND_TOPMOST = wintypes.HWND(-1)
    HWND_NOTOPMOST = wintypes.HWND(-2)
    SWP_FLAGS = 0x0001 | 0x0002 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)

    # Pulse TOPMOST -> NOTOPMOST so the window rises above all normal windows even when
    # Windows foreground lock blocks plain SetForegroundWindow from a background process.
    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_FLAGS)
    user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_FLAGS)

    fg_hwnd = user32.GetForegroundWindow()
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    target_tid = user32.GetWindowThreadProcessId(hwnd, None)
    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid:
            attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached_target:
            user32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)

    focused = user32.GetForegroundWindow() == hwnd
    if not focused:
        user32.FlashWindow(hwnd, True)
    return focused


def background_args():
    return ["--start-minimized"] if sys.platform == "win32" else []


async def background_page(context):
    """Open routine tabs behind the selected tab in the dedicated persistent profile."""
    if sys.platform != "win32":
        return await context.new_page()
    anchor = next((p for p in context.pages if not p.is_closed()), None)
    if anchor is not None:
        from playwright.async_api import Error as BrowserError
        session = None
        try:
            session = await context.new_cdp_session(anchor)
            async with context.expect_page() as event:
                target = await session.send("Target.createTarget", {"url": "about:blank", "background": True})
            page = await event.value
            await _minimize_target(session, target)
            return page
        except BrowserError:
            pass
        finally:
            if session is not None:
                try:
                    await session.detach()
                except BrowserError:
                    pass
    page = await context.new_page()
    await minimize_window(page)
    return page


async def _minimize_target(session, target=None):
    from playwright.async_api import Error as BrowserError
    try:
        window = await (session.send("Browser.getWindowForTarget", target)
                        if target is not None else session.send("Browser.getWindowForTarget"))
        if window["bounds"]["windowState"] != "minimized":
            await session.send("Browser.setWindowBounds", {
                "windowId": window["windowId"], "bounds": {"windowState": "minimized"}
            })
    except BrowserError:
        pass


async def minimize_window(page):
    """Minimize only the Chromium window containing the supplied page."""
    if sys.platform != "win32" or page.is_closed():
        return
    from playwright.async_api import Error as BrowserError
    try:
        session = await page.context.new_cdp_session(page)
        try:
            await _minimize_target(session)
        finally:
            await session.detach()
    except BrowserError:
        pass


async def restore_window(page):
    """Restore only the Chromium window containing the supplied page if minimized."""
    if sys.platform != "win32" or page.is_closed():
        return
    from playwright.async_api import Error as BrowserError
    try:
        session = await page.context.new_cdp_session(page)
        try:
            window = await session.send("Browser.getWindowForTarget")
            if window["bounds"]["windowState"] == "minimized":
                await session.send("Browser.setWindowBounds", {
                    "windowId": window["windowId"], "bounds": {"windowState": "normal"}
                })
        finally:
            await session.detach()
    except BrowserError:
        pass


async def activate_zotero() -> bool:
    if sys.platform == "win32":
        return bool(await asyncio.to_thread(_activate, "", "zotero.exe"))
    return False


async def bring_to_front(page) -> bool:
    if sys.platform == "win32":
        await restore_window(page)
    await page.bring_to_front()
    if sys.platform != "win32":
        return False
    await asyncio.sleep(0.12)
    marker = "Paper Search " + uuid4().hex
    title = None
    try:
        for attempt in range(3):
            try:
                title = await page.evaluate(
                    "(marker) => { const old = document.title; document.title = marker; return old; }",
                    marker,
                )
                break
            except Exception as error:
                if attempt == 2 or "Execution context was destroyed" not in str(error):
                    raise
                await asyncio.sleep(0.2)
        for attempt in range(12):
            if attempt > 0:
                try:
                    await page.evaluate("(m) => { if (document.title !== m) document.title = m; }", marker)
                except Exception:
                    pass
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
