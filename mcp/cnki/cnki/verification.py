"""Observe CNKI's human verification in the visible browser."""
import asyncio
from functools import wraps
import inspect
import json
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

# 人工验证的被动观察窗口：知网滑块/点选通常 10–40 秒内可完成，
# 窗口太短会把「人刚开始点」变成「已暂停」，因此放宽到 75 秒。
DEFAULT_WAIT = int(os.getenv("CNKI_VERIFY_WAIT", "75"))
# 知网的风控等级是「按请求速率」限时抬升的：触发点选文字（clickWord）后，
# 静置一段时间会回落到滑块拼图。这里用「首次 45 秒、连续触发逐次翻倍」的
# 短冷却替代早先的一触即永久锁死；设为 0 则恢复旧行为（必须人工恢复）。
PAUSE_COOLDOWN = float(os.getenv("CNKI_PAUSE_COOLDOWN", "45"))
PAUSE_COOLDOWN_MAX = float(os.getenv("CNKI_PAUSE_MAX_COOLDOWN", "300"))
# 冷却期内再次触发验证，说明风控仍在高位，冷却时间按 2 倍递增。
PAUSE_STREAK_WINDOW = float(os.getenv("CNKI_PAUSE_STREAK_WINDOW", "600"))
# 刚触发验证后的最短静默时间；超过它的新请求不再直接拒绝，而是自动重新探测。
PROBE_MIN_GAP = float(os.getenv("CNKI_PROBE_MIN_GAP", "8"))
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


# ─── 暂停状态（跨进程共享，但只做短冷却，不再永久锁死） ────────────

def _pause_state() -> dict:
    """读取暂停标记。新格式为 JSON；旧的空标记文件用 mtime 兜底。"""
    try:
        raw = _pause_file.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            try:
                paused_at = float(data.get("paused_at") or 0)
            except (TypeError, ValueError):
                paused_at = 0.0
            if paused_at > 0:
                try:
                    streak = max(1, int(data.get("streak") or 1))
                except (TypeError, ValueError):
                    streak = 1
                return {"paused_at": paused_at, "streak": streak,
                        "reason": str(data.get("reason") or "")}
    try:
        return {"paused_at": _pause_file.stat().st_mtime, "streak": 1, "reason": "legacy"}
    except OSError:
        return {}


def _write_pause_state(state: dict) -> None:
    _pause_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        _pause_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError:
        _pause_file.touch()


def _note_challenge(reason: str = "verification") -> dict:
    """记录一次验证命中；短时间内连续触发时提高冷却档位。"""
    now = time.time()
    previous = _pause_state()
    recent = bool(previous) and (now - float(previous.get("paused_at") or 0)) <= PAUSE_STREAK_WINDOW
    streak = int(previous.get("streak") or 0) + 1 if recent else 1
    state = {"paused_at": now, "streak": max(1, streak), "reason": reason}
    _write_pause_state(state)
    return state


def _clear_pause() -> None:
    _pause_file.unlink(missing_ok=True)


def cooldown_seconds(streak: int) -> float | None:
    """根据连续验证次数给出冷却秒数；返回 None 表示只接受人工恢复。"""
    if PAUSE_COOLDOWN <= 0:
        return None
    exponent = max(0, min(int(streak) - 1, 8))
    return min(PAUSE_COOLDOWN * (2 ** exponent), max(PAUSE_COOLDOWN, PAUSE_COOLDOWN_MAX))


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
        "message": message or "知网返回了安全验证页。完成验证后会自动继续；无需手动恢复。",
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
        _clear_pause()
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


def _pause_hold(result: dict, state: dict, *, live: bool, remaining: float,
                auto: bool = True) -> dict:
    """冷却期内的轻量拒绝：只挡刚触发验证后的极短窗口，且说明会自行恢复。"""
    reason = state.get("reason") or ""
    if not auto:
        message = "知网因安全验证暂停（CNKI_PAUSE_COOLDOWN=0，仅接受人工恢复）。"
    elif reason == "non_interactive_desktop":
        message = (
            "当前进程运行在非交互隐藏桌面，浏览器验证窗口无法显示在屏幕上。"
            "请改用宿主直接注册的 cnki-local MCP 工具完成人工验证（无需手动恢复）。"
        )
    elif live:
        message = ("知网验证标签页正在等待人工完成（点选文字类验证需要你手动点）；"
                   "通过并离开验证页后会自动继续，窗口不会被收走。")
    else:
        message = f"知网刚触发安全验证，约 {int(remaining)} 秒后自动重新探测，无需手动恢复。"
    payload = verification_result(message, already_paused=True, verification_window_opened=live)
    if remaining > 0:
        payload["retry_after_seconds"] = int(max(0.0, remaining))
    payload["pause_reason"] = reason
    payload["can_auto_resume"] = auto
    result.update(payload)
    return result


def guard_operation(operation):
    @wraps(operation)
    async def guarded(*args, **kwargs):
        global _silent_after_resume, _last_request_at, _pending_page
        from .browser import ProfileInUseError, cancel_idle_close, schedule_idle_close

        cancel_idle_close()
        async with _operation_lock:
            state = _pause_state()
            live = _pending_page is not None and not _pending_page.is_closed()
            if state:
                cooldown = cooldown_seconds(int(state.get("streak") or 1))
                age = max(0.0, time.time() - float(state.get("paused_at") or 0))
                if cooldown is None:
                    # 兼容既有配置：CNKI_PAUSE_COOLDOWN=0 时必须由人工明确恢复。
                    return _pause_hold({}, state, live=live, remaining=0, auto=False)
                if live:
                    # 人工可能还在点选文字验证图里操作：绝不能因为冷却到期就把窗口收走。
                    # 只有页面已经离开验证页（说明已通过）才按恢复处理并继续本次请求。
                    if await active(_pending_page):
                        remaining = 0.0 if age >= cooldown else cooldown - age
                        return _pause_hold({}, state, live=True, remaining=remaining)
                    print("知网验证页已完成，自动继续本次请求。", file=sys.stderr, flush=True)
                    _clear_pause()
                    _detach_listener(_pending_page)
                    await close_repeated_page(_pending_page)
                    _pending_page = None
                    live = False
                elif cooldown <= 0 or age >= cooldown:
                    _clear_pause()
                    print(f"知网暂停标记已过期（{age:.0f} 秒 ≥ {cooldown:.0f} 秒），自动重新探测。",
                          file=sys.stderr, flush=True)
                elif age < PROBE_MIN_GAP:
                    return _pause_hold({}, state, live=False, remaining=PROBE_MIN_GAP - age)
                else:
                    # 冷却期内用户主动发起的新任务：不拒绝，改为自动重新探测一次。
                    print(f"知网暂停冷却中（{age:.0f}/{cooldown:.0f} 秒），按新任务自动重新探测。",
                          file=sys.stderr, flush=True)
                    await asyncio.sleep(random.uniform(1.0, 3.0))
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
                        # 隐藏桌面永远弹不出验证窗口：记一个长冷却，别再反复重启浏览器。
                        _note_challenge("non_interactive_desktop")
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
                        resumed, waited, state_name = await _wait_for_manual_verification(wait_seconds)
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
                            result["verification_state"] = state_name
                            result["verification_window_opened"] = (
                                _pending_page is not None and not _pending_page.is_closed()
                            )
                            if state_name == "verification_repeated":
                                result["message"] = (
                                    "验证通过后知网再次跳回验证页，已自动关闭该任务页。"
                                    "稍后再次调用会自动重新探测，无需手动恢复。"
                                )
                            elif state_name == "verification_page_closed":
                                result["message"] = (
                                    "验证页已关闭，知网仍在等待。稍后再次调用会自动重新探测，无需手动恢复。"
                                )
                    if _verification_trace and isinstance(result, dict) and result.get("verification_required"):
                        result["verification_trace"] = list(_verification_trace)
                else:
                    _silent_after_resume = False
                    if not (_pending_page is not None and not _pending_page.is_closed()):
                        _clear_pause()
            if not (_pending_page is not None and not _pending_page.is_closed()):
                schedule_idle_close()
            return result

    return guarded


async def resume_after_verification(continue_once=False):
    """可选的人工恢复：暂停已改为短冷却自动过期，调用它只是立刻放行。"""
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
                "message": "验证页已关闭。再次调用工具会自动重新探测，也可稍后再试。",
            }
        if _pending_page is not None and not _pending_page.is_closed():
            await minimize_window(_pending_page)
        _detach_listener(_pending_page)
        _silent_after_resume = continue_once
        _clear_pause()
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
    left_at = 0.0
    repeat_count = 0

    def navigated(frame):
        nonlocal left_challenge, left_at, repeat_count
        global _pending_listener, _last_navigation, _repeat_task, _repeated_redirect
        if frame != page.main_frame or page is not _pending_page:
            return
        now = asyncio.get_running_loop().time()
        _last_navigation = now
        _verification_trace.append(_trace_entry("navigated", frame.url))
        if not verification_url(frame.url):
            left_challenge = True
            left_at = now
        elif left_challenge:
            repeat_count += 1
            # 交互桌面下，刚离开验证页不足 2 秒的瞬时回弹（且尚未进入恢复阶段）保留窗口给人工处理；
            # 连续回跳 >= 2 次、已过 2 秒或非交互桌面时再判定死循环并关闭该页。
            if (is_interactive_desktop() and repeat_count < 2
                    and (now - left_at) < 2.0 and not _silent_after_resume
                    and urlsplit(frame.url).path.rstrip("/") == urlsplit(getattr(page, "url", "") or "").path.rstrip("/")
                    and "/AdvSearch" not in (_verification_trace[-2].get("path") or "")):
                left_challenge = False
                _verification_trace.append(_trace_entry("repeated_redirect_kept_for_manual", frame.url))
                return
            _repeated_redirect = True
            _verification_trace.append(_trace_entry("repeated_redirect_stopped", frame.url))
            page.remove_listener("framenavigated", navigated)
            if _pending_listener is navigated:
                _pending_listener = None
            # Stop the site's redirect loop in this task's tab only.
            _repeat_task = asyncio.create_task(close_repeated_page(page))

    _detach_listener()
    reason = "verification"
    try:
        reason = (_captcha.challenge_type(getattr(page, "url", "") or "")
                  if _captcha is not None else "") or reason
    except Exception:  # noqa: BLE001
        pass
    _note_challenge(reason)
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
    captcha = _captcha
    if captcha is not None:
        # ① 已经是滑块：直接解
        try:
            if await captcha.solve_if_challenged(page):
                if not captcha.is_challenge_url(page.url):
                    return False
        except Exception as error:  # noqa: BLE001
            print(f"知网自动验证异常：{error}", file=sys.stderr, flush=True)
    # ② 点选文字自动解算（默认关闭，实测准确率低，仅作最后尝试）
    try:
        from . import clickword
        if clickword.enabled() and await clickword.is_click_word(page):
            for attempt in range(clickword.attempts()):
                outcome = await clickword.solve(page)
                if outcome.get("solved"):
                    print("知网点选文字验证：已自动通过", file=sys.stderr, flush=True)
                    _verification_trace.append(_trace_entry("clickword_solved", page.url))
                    return False
                reason = outcome.get("reason")
                print(f"知网点选文字验证：第 {attempt + 1} 次未通过（{reason}）",
                      file=sys.stderr, flush=True)
                if reason in {"prompt_unparsed", "image_missing", "image_undecodable",
                              "image_not_visible", "incomplete"}:
                    break
                await asyncio.sleep(1.2)
    except Exception as error:  # noqa: BLE001
        print(f"知网点选文字验证异常：{error}", file=sys.stderr, flush=True)
    await pause_for_verification(page)
    return True


async def close_repeated_page(page):
    try:
        await minimize_window(page)
        await page.close()
    except BrowserError:
        pass
