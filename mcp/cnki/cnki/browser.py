"""
browser.py — 浏览器会话管理

负责：
- 启动/复用一个持久化 Playwright 浏览器上下文
- Cookie 保存与恢复（CNKI 登录状态持久化）
- CNKI 登录状态检测
"""

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from playwright.async_api import (
    async_playwright,
    BrowserContext,
    Playwright,
)
from dotenv import load_dotenv
from .foreground import background_page, background_args, minimize_window

_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_ROOT / ".env")

# 默认路径相对项目根目录，便于移植；可用 .env 覆盖为绝对路径
PROFILE_DIR  = os.getenv("PROFILE_DIR",  str(_ROOT / ".browser_profile"))
COOKIE_FILE  = os.getenv("COOKIE_FILE",  str(_ROOT / ".cnki_cookies.json"))
IDLE_CLOSE_SECONDS = float(os.getenv("CNKI_IDLE_CLOSE_SECONDS", "20"))

# 模块级单例
_playwright: Optional[Playwright]      = None
_context:    Optional[BrowserContext]  = None
_lock = asyncio.Lock()
_idle_task: Optional[asyncio.Task]     = None
_login_page_active: bool               = False


class ProfileInUseError(RuntimeError):
    """持久化浏览器配置目录正被另一进程占用时抛出。"""


def _is_profile_lock_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    markers = (
        "processsingleton",
        "profile appears to be in use",
        "user data directory is already in use",
        "cannot create profile",
        "singletonlock",
    )
    return any(marker in text for marker in markers)


def set_login_page_active(active: bool) -> None:
    global _login_page_active
    _login_page_active = bool(active)


def cancel_idle_close() -> None:
    global _idle_task
    task = _idle_task
    _idle_task = None
    if task is not None and not task.done():
        task.cancel()


def schedule_idle_close(delay: Optional[float] = None) -> None:
    """空闲一段时间后自动关闭 Edge 释放 PROFILE_DIR 锁，避免常驻 MCP 与工作流冲突。"""
    global _idle_task
    cancel_idle_close()
    wait = IDLE_CLOSE_SECONDS if delay is None else float(delay)
    if wait <= 0:
        return

    async def _close_when_idle():
        global _idle_task
        try:
            await asyncio.sleep(wait)
            from . import verification
            if _lock.locked() or _login_page_active or verification.is_busy_or_waiting():
                return
            if _context is not None:
                await close_context()
        except asyncio.CancelledError:
            return
        finally:
            if _idle_task is asyncio.current_task():
                _idle_task = None

    try:
        _idle_task = asyncio.create_task(_close_when_idle())
    except RuntimeError:
        _idle_task = None


async def _context_alive(ctx: BrowserContext) -> bool:
    """探测上下文是否真正存活。

    仅访问 `.pages` 属性不可靠：上下文/浏览器已关闭时该属性仍可读取，
    不抛异常（这会导致后续 new_page 报 "context has been closed"）。
    通过浏览器本地上下文调用确认存活，避免反复创建可见空白页。
    """
    try:
        browser = ctx.browser
        if browser is not None and not browser.is_connected():
            return False
        # This calls the browser process without navigating or reading the site's cookies.
        await ctx.cookies("https://context-check.invalid/")
        return True
    except Exception:
        return False


def _clear_singleton_locks() -> None:
    """清理 Chrome 持久化 profile 的单例锁。

    浏览器被强制结束（例如 CNKI 在下载后关掉页面、或进程被 kill）后，
    profile 里常残留 SingletonLock/Cookie/Socket，导致下次 launch 直接失败或挂起。
    """
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = Path(PROFILE_DIR) / name
        try:
            if p.is_symlink() or p.exists():
                p.unlink()
        except Exception:
            pass


async def _launch_context() -> BrowserContext:
    """优先使用已安装的 Edge 或 Chrome，沿用浏览器的证书校验。"""
    assert _playwright is not None
    for channel in ("msedge", "chrome", None):
        try:
            return await _playwright.chromium.launch_persistent_context(
                PROFILE_DIR, channel=channel, headless=False,
                accept_downloads=True, locale="zh-CN", args=background_args(),
            )
        except Exception as exc:
            if _is_profile_lock_error(exc):
                raise ProfileInUseError(
                    "知网浏览器配置目录正被另一进程占用，请等待约 20 秒其空闲释放或关闭对应 Edge 窗口后重试。"
                ) from exc
            if channel is None or "not found" not in str(exc).lower() and "doesn't exist" not in str(exc).lower():
                raise


async def get_context() -> BrowserContext:
    """获取（或创建）全局浏览器上下文，启动一次后复用；失效则自动重建。"""
    global _playwright, _context
    cancel_idle_close()

    async with _lock:
        if _context is not None:
            if await _context_alive(_context):
                return _context
            # 旧上下文已死，清理后重建
            try:
                await _context.close()
            except Exception:
                pass
            _context = None

        if _playwright is None:
            _playwright = await async_playwright().start()

        Path(PROFILE_DIR).mkdir(parents=True, exist_ok=True)

        _context = await _launch_context()
        if _context.pages:
            await minimize_window(_context.pages[0])

        # 恢复 Cookie（cnki_save_cookies 写出的文件在没有显式 COOKIE_FILE 时也要生效）
        if Path(COOKIE_FILE).exists():
            await load_cookies(_context)

        # 静默忽略弹窗
        _context.on("page", lambda p: p.on("dialog", lambda d: asyncio.ensure_future(d.dismiss())))

        return _context


async def close_context():
    """关闭浏览器（服务器退出或空闲超时时调用）。"""
    global _playwright, _context, _login_page_active
    cancel_idle_close()
    _login_page_active = False
    async with _lock:
        ctx, pw = _context, _playwright
        _context = None
        _playwright = None
        try:
            if ctx:
                await ctx.close()
        except Exception:
            pass
        finally:
            if pw:
                try:
                    await pw.stop()
                except Exception:
                    pass


# ─── Cookie 管理 ────────────────────────────────────────────

async def save_cookies(context: BrowserContext) -> int:
    """保存当前上下文中所有 CNKI 相关 Cookie 到文件。"""
    all_cookies = await context.cookies()
    cnki_cookies = [
        c for c in all_cookies
        if "cnki" in c.get("domain", "").lower()
    ]
    Path(COOKIE_FILE).parent.mkdir(parents=True, exist_ok=True)
    with open(COOKIE_FILE, "w", encoding="utf-8") as f:
        json.dump(cnki_cookies, f, ensure_ascii=False, indent=2)
    return len(cnki_cookies)


async def load_cookies(context: BrowserContext) -> int:
    """从文件恢复 Cookie 到浏览器上下文。"""
    if not Path(COOKIE_FILE).exists():
        return 0
    try:
        with open(COOKIE_FILE, encoding="utf-8") as f:
            cookies = json.load(f)
        existing = {(c["domain"], c["path"], c["name"]) for c in await context.cookies()}
        cookies = [c for c in cookies if (c["domain"], c["path"], c["name"]) not in existing]
        if cookies:
            await context.add_cookies(cookies)
        return len(cookies)
    except Exception:
        return 0


# ─── 登录状态检测 ────────────────────────────────────────────

# 未登录时顶部可见的文字标志（2026 实测）。
# 注意：机构登录成功后，"机构登录"会被机构名替换，innerText 中不再出现；
# 而"个人登录"是另一套独立的个人账号登录，机构登录后仍可见 —— 不能作为未登录信号。
_LOGGED_OUT_TEXTS = ["机构登录"]

# 机构会话 Cookie 标志（2026-10-01 实测）。
# CARSI / FSSO 校外访问登录后会写入 `_shibsession_*`（Shibboleth 会话）等；
# 只靠首页有没有「机构登录」入口判定，会把这类登录**误判为未登录**。
_CARSI_COOKIE_PREFIX = "_shibsession_"
_SESSION_COOKIE_NAMES = ("Ecp_session", "SID_fsso", "TDC_itoken", "Ecp_LoginStuts", "LID", "c_m_LinID")
_ORG_COOKIE_NAME = "last_org"          # 值为机构名，如「河南工业大学」


def _org_from_login_status_cookie(raw_value: str) -> str:
    """Extract institution display name from CNKI's URL-encoded Ecp_LoginStuts JSON cookie."""
    if not raw_value:
        return ""
    try:
        data = json.loads(unquote(raw_value))
    except Exception:
        return ""
    if isinstance(data, dict):
        for key in ("ShowName", "UserName", "BShowName"):
            val = str(data.get(key) or "").strip()
            if val:
                return val
    return ""


async def _cookie_login_signals(ctx) -> dict:
    """从 Cookie 里提取机构登录信号（支持 CARSI 与校园网 IP 自动登录，忽略已过期条目）。"""
    try:
        cookies = await ctx.cookies()
    except Exception:
        return {"hit": False, "names": [], "org": ""}
    return _login_signals_from_cookies(cookies)


def _login_signals_from_cookies(cookies) -> dict:
    """根据 Cookie 列表判断机构会话（也用于只读取本地 Cookie 文件的轻量检查）。"""
    now = time.time()
    active_cookies = []
    for c in cookies or ():
        if not isinstance(c, dict):
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0 and exp < now:
            continue
        active_cookies.append(c)
    names = [c.get("name", "") for c in active_cookies]
    carsi = [n for n in names if n.startswith(_CARSI_COOKIE_PREFIX)]
    markers = [n for n in _SESSION_COOKIE_NAMES if n in names]
    org = ""
    for c in active_cookies:
        if c.get("name") == _ORG_COOKIE_NAME and c.get("value"):
            org = unquote(str(c["value"])).strip()
            break
    if not org:
        for c in active_cookies:
            if c.get("name") == "Ecp_LoginStuts" and c.get("value"):
                org = _org_from_login_status_cookie(str(c["value"]))
                if org:
                    break
    return {"hit": bool(carsi or markers), "names": carsi + markers, "org": org}


def _cookies_from_file() -> list:
    """离线读取上次保存的 Cookie 文件，避免为一次状态查询启动浏览器。"""
    if not Path(COOKIE_FILE).exists():
        return []
    try:
        data = json.loads(Path(COOKIE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


async def check_login_status(probe: bool | None = None) -> dict:
    """
    检查 CNKI 机构登录状态（下载权限来自机构登录）。

    轻量优先（2026-12 重构）：先只读本地 Cookie（内存上下文或 Cookie 文件），
    命中机构会话即毫秒级返回，不再为一次状态查询启动浏览器空转近两分钟。
      - 命中 `_shibsession_*` / `Ecp_session` / `SID_fsso` / `TDC_itoken` /
        `Ecp_LoginStuts` 等 Cookie → 直接 `logged_in: true`。
      - `probe=False` → 只看本地 Cookie，未命中返回 `login_state: "cookie_only"`。
      - `probe=True` 或默认 `probe=None` → 做一次轻量首页探测：单次访问
        `kns.cnki.net`（8 秒超时、0.8 秒静置），既不自动验证也不等待人工，
        发现验证页只报 `verification_required`。

    返回:
        {"logged_in": bool, "detail": str, "org": str, "captcha": bool,
         "probe": "cookie" | "cookie_file" | "none" | "page", "elapsed_seconds": float}
    """
    started = time.monotonic()

    def _elapsed() -> float:
        return round(time.monotonic() - started, 2)

    context = _context
    if context is not None and await _context_alive(context):
        sig = await _cookie_login_signals(context)
        source = "cookie"
    else:
        sig = _login_signals_from_cookies(_cookies_from_file())
        source = "cookie_file"
    org = sig["org"]

    if sig["hit"]:
        parts = [f"机构会话 Cookie 命中：{', '.join(sig['names'][:4])}"]
        if org:
            parts.append(f"机构 {org}")
        return {"logged_in": True, "captcha": False, "org": org, "status": "ok",
                "probe": source, "elapsed_seconds": _elapsed(),
                "detail": "；".join(parts)}

    if probe is False:
        return {"logged_in": False, "captcha": False, "org": org,
                "status": "login_unconfirmed", "probe": "none", "elapsed_seconds": _elapsed(),
                "detail": "未发现机构会话 Cookie；如需页面级确认，可传 probe=true 做一次轻量首页探测。"}

    ctx = await get_context()
    page = await background_page(ctx)
    verification = False
    goto_err = ""
    try:
        try:
            await page.goto("https://kns.cnki.net/kns8s/",
                            wait_until="domcontentloaded", timeout=8_000)
        except Exception as e:  # noqa: BLE001
            goto_err = f"{type(e).__name__}: {e}"
        from .verification import active, verification_url
        if not verification_url(page.url or ""):
            await asyncio.sleep(0.8)
        verification = verification_url(page.url or "") or await active(page)
        if verification:
            result = {
                "success": False, "status": "verification_required", "verification_required": True,
                "captcha": True, "logged_in": False, "org": org, "probe": "page",
                "already_paused": False, "verification_window_opened": False,
                "verification_waited": False, "elapsed_seconds": _elapsed(),
                "message": "知网检索入口返回安全验证页；登录态无法在轻量探测中确认，"
                           "检索/下载时会自动尝试通过或提示人工验证。",
            }
            result["detail"] = result["message"]
            return result
        try:
            body = await page.evaluate("document.body.innerText") or ""
        except Exception:
            body = ""
        login_entry = any(t in body for t in _LOGGED_OUT_TEXTS)
        if login_entry:
            return {"logged_in": False, "captcha": False, "org": org, "status": "login_required",
                    "probe": "page", "elapsed_seconds": _elapsed(),
                    "detail": "顶部仍有'机构登录'入口，且无机构会话 Cookie，未登录"}
        if goto_err:
            return {"logged_in": False, "captcha": False, "org": org, "status": "page_unavailable",
                    "probe": "page", "elapsed_seconds": _elapsed(),
                    "detail": f"页面无法访问且无会话 Cookie：{goto_err}"}
        return {"logged_in": True, "captcha": False, "org": org, "status": "ok",
                "probe": "page", "elapsed_seconds": _elapsed(),
                "detail": "页面无「机构登录」入口，已机构登录"}
    finally:
        if not verification and not page.is_closed():
            try:
                await page.close()
            except Exception:
                pass
