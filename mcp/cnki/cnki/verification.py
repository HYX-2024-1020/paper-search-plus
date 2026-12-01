"""Observe CNKI's human verification in the visible browser."""
import asyncio
import re
from urllib.parse import urlsplit
from .foreground import bring_to_front

DEFAULT_WAIT = 30
_SELECTOR = ", ".join(f"{s}:visible" for s in (
    "#nc_1_wrapper", ".nc-container", ".verify-wrap", ".verify-bar-area",
    ".slidercaptcha", "#captchaBox", ".captcha-box", "iframe[src*='captcha']",
))
_PROMPTS = ("请拖动滑块", "请完成安全验证", "滑动完成拼图", "拖动下方拼图完成验证", "请输入验证码")


async def active(page):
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
    await bring_to_front(page)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, seconds)
    while not page.is_closed():
        try:
            if not await active(page):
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
