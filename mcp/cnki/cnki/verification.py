"""Observe CNKI's human verification in the visible browser."""
import asyncio
from functools import wraps
import inspect
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError

from .browser import PROFILE_DIR
from .foreground import bring_to_front, minimize_window

DEFAULT_WAIT = 30
_operation_lock = asyncio.Lock()
_pending_page = None
_pending_listener = None
_last_navigation = 0.0
_repeat_task = None
_silent_after_resume = False
_pause_file = Path(PROFILE_DIR) / ".paper-search-plus-verification-paused"
_SELECTOR = ", ".join(f"{s}:visible" for s in (
    "#nc_1_wrapper", ".nc-container", ".verify-wrap", ".verify-bar-area",
    ".slidercaptcha", "#captchaBox", ".captcha-box", "iframe[src*='captcha']",
))
_PROMPTS = ("请拖动滑块", "请完成安全验证", "滑动完成拼图", "拖动下方拼图完成验证", "请输入验证码")


def is_busy_or_waiting() -> bool:
    """Return True while a CNKI operation is running or a live verification tab awaits manual input."""
    return _operation_lock.locked() or (_pending_page is not None and not _pending_page.is_closed())


def _detach_listener(page=None):
    global _pending_listener
    target = page or _pending_page
    if target is not None and _pending_listener is not None:
        try:
            target.remove_listener("framenavigated", _pending_listener)
        except Exception:
            pass
    _pending_listener = None


def verification_result(
    message: str | None = None,
    *,
    already_paused: bool = False,
    verification_window_opened: bool | None = None,
    verification_waited: bool = False,
    waited_seconds: int = 0,
):
    payload = {
        "success": False,
        "status": "verification_required",
        "verification_required": True,
        "captcha": True,
        "papers": [],
        "file_path": "",
        "logged_in": False,
        "already_paused": already_paused,
        "verification_waited": verification_waited,
        "message": message or "知网访问已暂停。请勿连续提交验证，待可正常访问后明确恢复此配置。",
    }
    if verification_window_opened is not None:
        payload["verification_window_opened"] = verification_window_opened
    if verification_waited:
        payload["waited_seconds"] = waited_seconds
    return payload


def _resolve_wait_seconds(operation, args, kwargs) -> int:
    try:
        bound = inspect.signature(operation).bind_partial(*args, **kwargs)
        bound.apply_defaults()
        for key in ("captcha_wait", "wait_seconds"):
            if key in bound.arguments:
                value = bound.arguments[key]
                return max(0, int(value)) if value is not None else 0
    except (TypeError, ValueError):
        pass
    return DEFAULT_WAIT


async def _wait_for_manual_verification(wait_seconds: int) -> tuple[bool, int, str]:
    """Passively observe an already-opened verification tab for one manual interaction without refreshing."""
    global _pending_page, _silent_after_resume
    print(f"知网等待原窗口人工验证（最多 {wait_seconds} 秒）。再次跳回验证页会停止。", file=sys.stderr, flush=True)
    waited = 0
    for second in range(1, wait_seconds + 1):
        await asyncio.sleep(1)
        waited = second
        if _pending_page is None or _pending_page.is_closed():
            return False, waited, "verification_page_closed"
        if await active(_pending_page):
            continue
        if asyncio.get_running_loop().time() - _last_navigation < 4:
            continue
        await minimize_window(_pending_page)
        _detach_listener(_pending_page)
        _silent_after_resume = True
        _pause_file.unlink(missing_ok=True)
        _pending_page = None
        return True, waited, "resumed"
    return False, waited, "verification_required"


def guard_operation(operation):
    @wraps(operation)
    async def guarded(*args, **kwargs):
        global _silent_after_resume
        from .browser import ProfileInUseError, cancel_idle_close, schedule_idle_close

        cancel_idle_close()
        async with _operation_lock:
            if _pause_file.exists():
                return verification_result(
                    "知网此前已因安全验证暂停。请确认可正常访问后，明确要求恢复再继续。",
                    already_paused=True,
                    verification_window_opened=False,
                )
            try:
                result = await operation(*args, **kwargs)
            except ProfileInUseError as error:
                return {
                    "success": False,
                    "status": "profile_in_use",
                    "verification_required": False,
                    "papers": [],
                    "file_path": "",
                    "logged_in": False,
                    "message": str(error),
                }
            if isinstance(result, dict):
                if result.get("verification_required"):
                    window_open = _pending_page is not None and not _pending_page.is_closed()
                    result["verification_window_opened"] = window_open
                    result["already_paused"] = False
                    wait_seconds = _resolve_wait_seconds(operation, args, kwargs)
                    if window_open and not _silent_after_resume and wait_seconds > 0:
                        resumed, waited, state = await _wait_for_manual_verification(wait_seconds)
                        if resumed:
                            try:
                                result = await operation(*args, **kwargs)
                            except ProfileInUseError as error:
                                return {
                                    "success": False,
                                    "status": "profile_in_use",
                                    "verification_required": False,
                                    "papers": [],
                                    "file_path": "",
                                    "logged_in": False,
                                    "message": str(error),
                                }
                            if isinstance(result, dict):
                                if result.get("verification_required"):
                                    result["verification_window_opened"] = (
                                        _pending_page is not None and not _pending_page.is_closed()
                                    )
                                    result["already_paused"] = False
                                    result["verification_waited"] = True
                                    result["waited_seconds"] = waited
                                else:
                                    _silent_after_resume = False
                        else:
                            result["verification_waited"] = True
                            result["waited_seconds"] = waited
                            result["verification_window_opened"] = (
                                _pending_page is not None and not _pending_page.is_closed()
                            )
                            if state == "verification_page_closed":
                                result["message"] = "验证页已关闭或再次跳回验证，知网仍暂停。需要再次尝试时请明确恢复。"
                else:
                    _silent_after_resume = False
            if not (_pending_page is not None and not _pending_page.is_closed()):
                schedule_idle_close()
            return result

    return guarded


async def resume_after_verification(continue_once=False):
    global _pending_page, _silent_after_resume
    from .browser import schedule_idle_close

    async with _operation_lock:
        if not _pause_file.exists():
            schedule_idle_close()
            return {"status": "not_paused"}
        if _pending_page is not None and not _pending_page.is_closed():
            if await active(_pending_page):
                return verification_result(already_paused=True, verification_window_opened=True)
            # A successful slider may briefly redirect to the form and then back.
            if asyncio.get_running_loop().time() - _last_navigation < 4:
                return verification_result(
                    "验证页刚完成跳转，正在确认页面稳定，请数秒后再试。",
                    already_paused=True,
                    verification_window_opened=True,
                )
        if continue_once and (_pending_page is None or _pending_page.is_closed()):
            return {
                **verification_result(already_paused=True, verification_window_opened=False),
                "status": "verification_page_closed",
                "message": "验证页已关闭，知网仍暂停。需要再次尝试时请明确恢复。",
            }
        if _pending_page is not None and not _pending_page.is_closed():
            await minimize_window(_pending_page)
        _detach_listener(_pending_page)
        _silent_after_resume = continue_once
        _pause_file.unlink(missing_ok=True)
        _pending_page = None
        if not continue_once:
            schedule_idle_close(5.0)
        return {"status": "resumed"}


async def active(page):
    if page.is_closed():
        return False
    for attempt in range(3):
        try:
            return await _active_document(page)
        except BrowserError as error:
            if page.is_closed():
                return False
            if "Execution context was destroyed" not in str(error):
                raise
            if attempt < 2:
                await asyncio.sleep(0.2)
    # The current document is still changing. Keep the existing tab and
    # let the caller wait instead of submitting to an unconfirmed page.
    return True


def verification_url(url):
    path = urlsplit(url).path.lower()
    return any(part in path for part in ("/verify/", "/captcha", "/robot"))


async def _active_document(page):
    if verification_url(page.url):
        return True
    # Playwright :visible also matches transparent and off-screen elements.
    # Count only a panel or prompt which can actually be seen on this page.
    candidates = page.locator(_SELECTOR).or_(
        page.get_by_text(re.compile("|".join(map(re.escape, _PROMPTS))))
    )
    return await candidates.evaluate_all("""elements => elements.some(el => {
        const r = el.getBoundingClientRect();
        const left = Math.max(0, r.left), right = Math.min(innerWidth, r.right);
        const top = Math.max(0, r.top), bottom = Math.min(innerHeight, r.bottom);
        if (right <= left || bottom <= top) return false;
        for (let n = el; n; n = n.parentElement) {
            const style = getComputedStyle(n);
            if (style.visibility !== 'visible' || Number(style.opacity) === 0) return false;
        }
        const front = document.elementFromPoint((left+right)/2, (top+bottom)/2);
        return front && el.contains(front);
    })""")


async def pause_for_verification(page):
    global _pending_page, _pending_listener, _last_navigation
    _last_navigation = asyncio.get_running_loop().time()
    left_challenge = False

    def navigated(frame):
        nonlocal left_challenge
        global _pending_listener, _last_navigation, _repeat_task
        if frame != page.main_frame or page is not _pending_page:
            return
        _last_navigation = asyncio.get_running_loop().time()
        if not verification_url(frame.url):
            left_challenge = True
        elif left_challenge:
            page.remove_listener("framenavigated", navigated)
            if _pending_listener is navigated:
                _pending_listener = None
            # Stop the site's redirect loop in this task's tab only.
            _repeat_task = asyncio.create_task(close_repeated_page(page))

    _detach_listener()
    _pause_file.parent.mkdir(parents=True, exist_ok=True)
    _pause_file.touch()
    _pending_page = page
    if _silent_after_resume:
        await close_repeated_page(page)
        return
    _pending_listener = navigated
    page.on("framenavigated", navigated)
    try:
        await bring_to_front(page)
    except BrowserError:
        pass


async def pause_if_active(page):
    if not await active(page):
        return False
    await pause_for_verification(page)
    return True


async def close_repeated_page(page):
    try:
        await minimize_window(page)
        await page.close()
    except BrowserError:
        pass
