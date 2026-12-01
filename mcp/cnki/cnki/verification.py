"""Observe CNKI's human verification in the visible browser."""
import asyncio
from functools import wraps
import re
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError

from .foreground import bring_to_front

DEFAULT_WAIT = 30
_operation_lock = asyncio.Lock()
_pending_page = None
_waited_once = False
_SELECTOR = ", ".join(f"{s}:visible" for s in (
    "#nc_1_wrapper", ".nc-container", ".verify-wrap", ".verify-bar-area",
    ".slidercaptcha", "#captchaBox", ".captcha-box", "iframe[src*='captcha']",
))
_PROMPTS = ("请拖动滑块", "请完成安全验证", "滑动完成拼图", "拖动下方拼图完成验证", "请输入验证码")


def guard_operation(operation):
    @wraps(operation)
    async def guarded(*args, **kwargs):
        global _pending_page, _waited_once
        async with _operation_lock:
            if _pending_page is not None:
                if not _pending_page.is_closed() and await active(_pending_page):
                    return {"success": False, "status": "verification_required",
                            "verification_required": True, "captcha": True, "papers": [],
                            "file_path": "", "message": "知网已有待处理的安全验证，已暂停新请求。"}
                _pending_page = None
            _waited_once = False
            return await operation(*args, **kwargs)

    return guarded


async def active(page):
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


async def _active_document(page):
    path = urlsplit(page.url).path.lower()
    if any(part in path for part in ("/verify/", "/captcha", "/robot")):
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


async def wait_until_clear(page, seconds=DEFAULT_WAIT):
    global _pending_page, _waited_once
    _pending_page = page
    if _waited_once:
        return False
    _waited_once = True
    await bring_to_front(page)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, seconds)
    while not page.is_closed():
        try:
            if not await active(page):
                _pending_page = None
                return True
        except Exception:
            if page.is_closed():
                return False
            # A navigation may destroy the old JavaScript execution context.
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(0.4, remaining))
    return False
