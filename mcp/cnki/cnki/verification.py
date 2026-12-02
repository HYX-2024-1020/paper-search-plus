"""Observe CNKI's human verification in the visible browser."""
import asyncio
from functools import wraps
import inspect
import os
from pathlib import Path
import random
import re
import sys
import time
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error as BrowserError

from .browser import PROFILE_DIR
from .foreground import bring_to_front, current_desktop_name, is_interactive_desktop, minimize_window

# 滑块验证依赖 numpy/Pillow 的本地扩展。放在模块导入期（服务启动时）一次加载完成，
# 避免第一次检索时才在事件循环里加载 DLL——Windows 上那一步可能与解释器导入锁
# 争用而长时间卡住。
try:  # pragma: no cover - 依赖可用性由运行环境决定
    from . import captcha as _captcha
except Exception as _captcha_error:  # noqa: BLE001
    _captcha = None
    print(f"知网自动验证不可用（{_captcha_error}），将退回人工验证", file=sys.stderr, flush=True)

DEFAULT_WAIT = 30
# 知网的风控等级是「按请求速率」限时抬升的：触发点选文字（clickWord）后，
# 静置一段时间会回落到滑块拼图。暂停标记因此带冷却时间，超时后自动续办，
# 避免一次风控把整段知网链路永久停死；设为 0 则恢复旧行为（必须人工恢复）。
PAUSE_COOLDOWN = float(os.getenv("CNKI_PAUSE_COOLDOWN", "180"))
MIN_REQUEST_INTERVAL = float(os.getenv("CNKI_MIN_REQUEST_INTERVAL", "2.5"))
_THROTTLED_OPS = {"search_papers", "search_multi_sort", "details", "download_paper"}
_operation_lock = asyncio.Lock()
_pending_page = None
_pending_listener = None
_last_navigation = 0.0
_last_request_at = 0.0
_repeat_task = None
_repeated_redirect = False
_verification_trace: list[dict] = []
_trace_started_at = 0.0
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
            return False, waited, ("verification_repeated" if _repeated_redirect else "verification_page_closed")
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


def _trace_entry(event: str, url: str) -> dict:
    raw = url if isinstance(url, str) else ""
    parsed = urlsplit(raw)
    qs = parse_qs(parsed.query)
    entry = {
        "t": round(max(0.0, asyncio.get_running_loop().time() - _trace_started_at), 2),
        "event": event,
        "host": parsed.hostname or "",
        "path": parsed.path or "",
        "is_verify": verification_url(raw),
    }
    if ident := (qs.get("ident") or [None])[0]:
        entry["ident"] = ident
    if ctype := (qs.get("captchaType") or [None])[0]:
        entry["captcha_type"] = ctype
    if "captchaId" in qs:
        entry["has_captcha_id"] = True
    return entry


async def _apply_polite_interval(op_name: str) -> None:
    """Keep consecutive CNKI search/detail/download requests politely spaced to avoid burst triggers."""
    global _last_request_at
    if op_name not in _THROTTLED_OPS or MIN_REQUEST_INTERVAL <= 0 or _last_request_at <= 0:
        return
    now = asyncio.get_running_loop().time()
    target_gap = MIN_REQUEST_INTERVAL + random.uniform(0.0, min(1.0, MIN_REQUEST_INTERVAL * 0.4))
    remaining = target_gap - (now - _last_request_at)
    if remaining > 0:
        await asyncio.sleep(remaining)


def guard_operation(operation):
    @wraps(operation)
    async def guarded(*args, **kwargs):
        global _silent_after_resume, _last_request_at, _pending_page
        from .browser import ProfileInUseError, cancel_idle_close, schedule_idle_close

        cancel_idle_close()
        async with _operation_lock:
            if _pause_file.exists():
                age = 0.0
                try:
                    age = max(0.0, time.time() - _pause_file.stat().st_mtime)
                except OSError:
                    age = 0.0
                if PAUSE_COOLDOWN > 0 and age >= PAUSE_COOLDOWN:
                    # 冷却已过：站点风控通常已回落，自动续办一次。
                    _pause_file.unlink(missing_ok=True)
                    print(
                        f"知网暂停已冷却 {age:.0f} 秒（阈值 {PAUSE_COOLDOWN:.0f} 秒），自动恢复并重试本次请求。",
                        file=sys.stderr, flush=True,
                    )
                else:
                    remaining = int(max(0.0, PAUSE_COOLDOWN - age)) if PAUSE_COOLDOWN > 0 else None
                    result = verification_result(
                        "知网此前已因安全验证暂停。请确认可正常访问后，明确要求恢复再继续。",
                        already_paused=True,
                        verification_window_opened=False,
                    )
                    if remaining is not None:
                        result["message"] = (
                            f"知网因安全验证暂停，冷却剩余约 {remaining} 秒后自动重试；"
                            "也可由人工完成验证后明确恢复。"
                        )
                        result["retry_after_seconds"] = remaining
                    return result
            await _apply_polite_interval(getattr(operation, "__name__", ""))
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
            finally:
                if getattr(operation, "__name__", "") in _THROTTLED_OPS:
                    _last_request_at = asyncio.get_running_loop().time()
            if isinstance(result, dict):
                if result.get("verification_required"):
                    window_open = _pending_page is not None and not _pending_page.is_closed()
                    result["verification_window_opened"] = window_open
                    result["already_paused"] = False
                    wait_seconds = _resolve_wait_seconds(operation, args, kwargs)
                    if window_open and not is_interactive_desktop():
                        desktop = current_desktop_name() or "hidden"
                        _detach_listener(_pending_page)
                        await close_repeated_page(_pending_page)
                        _pending_page = None
                        result["interactive_desktop"] = False
                        result["desktop_name"] = desktop
                        result["verification_state"] = "non_interactive_desktop"
                        result["verification_window_opened"] = False
                        result["verification_waited"] = False
                        result["message"] = (
                            f"当前进程运行在非交互隐藏桌面（{desktop}），浏览器窗口无法显示在屏幕上。"
                            "请改用宿主直接注册的 cnki-local MCP 工具完成人工验证。"
                        )
                    elif window_open and not _silent_after_resume and wait_seconds > 0:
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
                            result["verification_state"] = state
                            result["verification_window_opened"] = (
                                _pending_page is not None and not _pending_page.is_closed()
                            )
                            if state == "verification_repeated":
                                result["message"] = (
                                    "验证通过后知网再次跳回验证页，已自动关闭该任务页并保持暂停。"
                                    "请勿连续提交验证，待确认可正常访问后再明确恢复。"
                                )
                            elif state == "verification_page_closed":
                                result["message"] = "验证页已关闭，知网仍暂停。若已完成验证，请明确恢复再继续。"
                    if _verification_trace and isinstance(result, dict) and result.get("verification_required"):
                        result["verification_trace"] = list(_verification_trace)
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
    global _pending_page, _pending_listener, _last_navigation, _repeated_redirect, _verification_trace, _trace_started_at
    now = asyncio.get_running_loop().time()
    _last_navigation = now
    _trace_started_at = now
    _repeated_redirect = False
    _verification_trace = [_trace_entry("detected", getattr(page, "url", "") or "")]
    left_challenge = False

    def navigated(frame):
        nonlocal left_challenge
        global _pending_listener, _last_navigation, _repeat_task, _repeated_redirect
        if frame != page.main_frame or page is not _pending_page:
            return
        _last_navigation = asyncio.get_running_loop().time()
        _verification_trace.append(_trace_entry("navigated", frame.url))
        if not verification_url(frame.url):
            left_challenge = True
        elif left_challenge:
            _repeated_redirect = True
            _verification_trace.append(_trace_entry("repeated_redirect_stopped", frame.url))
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
    if is_interactive_desktop():
        try:
            focused = await bring_to_front(page)
            print(f"知网验证窗口置前状态：focused={focused}", file=sys.stderr, flush=True)
        except BrowserError:
            pass


async def pause_if_active(page):
    if not await active(page):
        return False
    print(f"知网验证检测：命中验证页 {page.url.split('?')[0]}", file=sys.stderr, flush=True)
    # 先尝试自动通过滑块拼图；不适用（人工点选、未开启）时才进入暂停流程。
    captcha = _captcha
    if captcha is not None:
        try:
            if await captcha.solve_if_challenged(page):
                if not captcha.is_challenge_url(page.url):
                    return False
        except Exception as error:  # noqa: BLE001
            print(f"知网自动验证异常：{error}", file=sys.stderr, flush=True)
    await pause_for_verification(page)
    return True


async def close_repeated_page(page):
    try:
        await minimize_window(page)
        await page.close()
    except BrowserError:
        pass
