"""
download.py — CNKI 论文 PDF / CAJ 下载

策略：
1. 打开论文详情页
2. 检测页面是否有验证码（下载前 + 点击后）
3. 若触发验证：保留页面并暂停知网请求，等待明确恢复
4. 点击 PDF 或 CAJ 下载按钮，监听下载事件
5. 将文件保存到 PDF_DIR

批量下载采用随机化间隔（默认 6-12 秒），降低触发 CNKI 风控的概率。
"""

import os
import re
import asyncio
import random
from pathlib import Path
from urllib.parse import urlsplit
from typing import Optional, Dict, Tuple

from .foreground import background_page
from .browser import get_context
from .verification import (
    DEFAULT_WAIT, active as _detect_captcha, guard_operation,
    pause_for_verification, pause_if_active, verification_result, verification_url,
)

PDF_DIR = os.getenv("PDF_DIR", str(Path(__file__).resolve().parent.parent / "downloads"))

# 与 skill 侧的 wos_delivery 保持同一套长路径预算：Windows 默认 MAX_PATH=260，
# 深目录 + 长中文题名会直接让 os.replace 报 FileNotFoundError。
_MAX_PATH_CHARS = int(os.getenv("PSP_MAX_PATH_CHARS", "230"))
_TITLE_CHARS = int(os.getenv("PSP_TITLE_CHARS", "90"))
_MIN_TITLE_CHARS = 24

# 下载按钮选择器（按优先级，2026 实测确认 #pdfDown / #cajDown 可用）
_DL_BUTTON_SELECTORS = [
    "a#pdfDown",            # PDF下载（首选）
    "li.btn-dlpdf a",
    "a#cajDown",            # CAJ下载（兜底）
    "li.btn-dlcaj a",
    "a:has-text('PDF下载')",
    "a:has-text('CAJ下载')",
    "a[href*='bar.cnki.net/bar/download']",
]

def _safe_filename(title: str, suffix: str = ".pdf", directory=None) -> str:
    """将论文标题转换为安全文件名（去除特殊字符），并按完整路径长度截断题名。"""
    name = re.sub(r'[\\/:*?"<>|]', "_", title).strip().rstrip(".")
    limit = _TITLE_CHARS
    if directory is not None:
        room = _MAX_PATH_CHARS - len(str(directory)) - 1 - len(suffix) - 2
        limit = min(_TITLE_CHARS, max(_MIN_TITLE_CHARS, room))
    if len(name) > limit:
        cut = name[:limit]
        boundary = max(cut.rfind(" "), cut.rfind("，"), cut.rfind("、"))
        if boundary >= max(8, limit // 2):
            cut = cut[:boundary]
        name = cut.rstrip(" .,;:-_")
    return (name or "paper") + suffix


# ─── 下载按钮查找 ────────────────────────────────────────────

async def _find_download_btn(page) -> Tuple[Optional[object], str]:
    """
    在页面上查找下载按钮，返回 (element, format_str)。
    format_str 为 'pdf' 或 'caj'。
    """
    for sel in _DL_BUTTON_SELECTORS:
        try:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                text = await el.text_content() or ""
                fmt = "caj" if ("caj" in sel.lower() or "CAJ" in text) else "pdf"
                return el, fmt
        except Exception:
            pass
    return None, "pdf"


# ─── 核心下载（单次尝试） ────────────────────────────────────

async def _do_download(page, detail_url: str, title: Optional[str], timeout_ms: int,
                       output_dir=None, already_loaded: bool = False) -> Dict:
    """
    在已打开的 page 上完成一次完整的下载尝试（导航→找按钮→点击→等待下载事件）。
    不关闭 page（由调用方管理）。
    """
    destination = Path(output_dir or PDF_DIR).resolve()
    destination.mkdir(parents=True, exist_ok=True)

    if not detail_url.startswith("http"):
        detail_url = f"https://kns.cnki.net{detail_url}"

    response = None
    if not already_loaded:
        response = await page.goto(detail_url, wait_until="domcontentloaded", timeout=30_000)

    if response and response.status == 429:
        return {"success": False, "status": "rate_limited",
                "retry_after": response.headers.get("retry-after"), "file_path": ""}
    if response and response.status == 401:
        return {"success": False, "status": "login_required", "file_path": ""}
    if not already_loaded and not verification_url(page.url or ""):
        loop = asyncio.get_running_loop()
        settle_until = loop.time() + 3.0
        while loop.time() < settle_until:
            if await _detect_captcha(page):
                break
            btn_ready, _ = await _find_download_btn(page)
            if btn_ready is not None:
                break
            await asyncio.sleep(0.25)
    # 导航后先检测验证码
    if await pause_if_active(page):
        return {
            **verification_result(),
            "file_name": "", "format": "",
        }

    if (response and response.status == 403) or urlsplit(page.url).path.rstrip("/").endswith("/403"):
        return {"success": False, "status": "access_denied", "file_path": ""}

    btn, fmt = await _find_download_btn(page)
    if btn is None:
        snippet = (await page.evaluate("document.body.innerText") or "")[:200].replace("\n", " ")
        return {
            "success": False, "captcha": False,
            "file_path": "", "file_name": "", "format": "",
            "status": "download_link_unavailable",
            "message": f"未找到下载按钮。页面片段: {snippet!r}",
        }

    safe_name = _safe_filename(title or f"paper_{hash(detail_url) % 100_000}", f".{fmt}",
                               destination)
    save_path = destination / safe_name

    # 使用浏览器本身的下载会话，支持下载按钮打开新标签页。
    import tempfile
    ctx = page.context
    completed = asyncio.get_running_loop().create_future()
    watched = []

    def receive(download):
        if not completed.done():
            completed.set_result(download)

    def watch(tab):
        watched.append(tab)
        tab.on("download", receive)

    def watch_popup(tab):
        watch(tab)
        tab.on("popup", watch_popup)

    watch_popup(page)
    tmp_path = None
    pending_tab = None
    try:
        await btn.click(timeout=timeout_ms)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000
        while not completed.done():
            for tab in tuple(watched):
                if tab.is_closed():
                    continue
                try:
                    challenge = await _detect_captcha(tab)
                except Exception:
                    continue
                if challenge:
                    if await pause_if_active(tab):
                        pending_tab = tab
                        return {"success": False, "captcha": True, "verification_required": True,
                                "status": "verification_required", "_verification_tab": tab,
                                "file_path": "", "message": "知网访问已暂停，明确恢复后可重试此篇。"}
                    continue
            remaining = deadline - loop.time()
            if remaining <= 0 and not completed.done():
                raise TimeoutError("未收到浏览器下载事件")
            await asyncio.wait([completed], timeout=max(0, min(0.4, remaining)))
        dl = completed.result()
        with tempfile.NamedTemporaryFile(dir=destination, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        await dl.save_as(str(tmp_path))
        with tmp_path.open("rb") as stream:
            header = stream.read(16)
        if header.startswith(b"%PDF"):
            fmt = "pdf"
        elif header.startswith((b"CAJ", b"HN", b"KDH")):
            fmt = "caj"
        else:
            raise ValueError("文件格式无法确认")
        save_path = save_path.with_suffix("." + fmt)
        tmp_path.replace(save_path)
        return {"success": True, "captcha": False, "file_path": str(save_path),
                "file_name": save_path.name, "format": fmt, "message": "下载已完成"}
    except Exception as exc:
        err = str(exc) or "未收到浏览器下载事件"
    finally:
        for tab in watched:
            tab.remove_listener("download", receive)
            tab.remove_listener("popup", watch_popup)
            if tab is not page and tab is not pending_tab and not tab.is_closed():
                await tab.close()
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    is_captcha = False
    try:
        is_captcha = await _detect_captcha(page)
    except Exception:
        pass
    if is_captcha:
        if await pause_if_active(page):
            return verification_result()
        return {"success": False, "captcha": False, "file_path": "", "file_name": "",
                "format": fmt, "message": f"知网验证已自动通过，但下载未完成: {err}"}
    return {
        "success": False, "captcha": is_captcha,
        "file_path": "", "file_name": "", "format": fmt,
        "message": f"下载失败{'（验证码）' if is_captcha else ''}: {err}",
    }


# ─── 公共接口 ────────────────────────────────────────────────

_pending_downloads = {}


@guard_operation
async def download_paper(
    detail_url: str,
    title: Optional[str] = None,
    timeout_ms: int = 60_000,
    captcha_wait: int = DEFAULT_WAIT,
    output_dir: Optional[str] = None,
) -> Dict:
    """
    下载一篇论文的 PDF 或 CAJ 文件。

    验证码处理策略：
    - 若下载过程中（导航后或点击按钮后）检测到人机验证，
      自动暂停并在控制台提示用户在浏览器窗口中手动完成验证。
    - 保留验证标签页并暂停当前知网配置的后续请求。

    Args:
        detail_url:   论文详情页 URL
        title:        论文标题（用于文件命名）
        timeout_ms:   下载等待超时（毫秒）
        captcha_wait: 兼容旧调用保留。检测到验证时立即暂停

    Returns:
        {
          "success": bool,
          "captcha": bool,      # 是否触发了验证码
          "file_path": str,
          "file_name": str,
          "format": str,        # "pdf" 或 "caj"
          "message": str,
        }
    """
    ctx = await get_context()
    pending = _pending_downloads.pop(detail_url, None)
    reused_page = None
    if pending is not None and not pending.is_closed() and pending.context is ctx:
        if await pause_if_active(pending):
            _pending_downloads[detail_url] = pending
            return verification_result()
        btn_ready, _ = await _find_download_btn(pending)
        if btn_ready is not None:
            reused_page = pending
        else:
            try:
                await pending.close()
            except Exception:
                pass
    page = reused_page or await background_page(ctx)
    try:
        result = await _do_download(page, detail_url, title, timeout_ms, output_dir,
                                    already_loaded=reused_page is not None)
        if result.get("verification_required"):
            _pending_downloads[detail_url] = result.pop("_verification_tab", page)
        return result

    except Exception as e:
        if not page.is_closed() and await _detect_captcha(page):
            if await pause_if_active(page):
                _pending_downloads[detail_url] = page
                return verification_result()
        return {
            "success": False, "captcha": False,
            "file_path": "", "file_name": "", "format": "",
            "message": f"下载失败: {e}",
        }
    finally:
        # CNKI 下载后常会关掉页面、甚至整个浏览器；此时 close() 会抛 TargetClosedError，
        # 属正常现象，吞掉即可（不该影响已拿到的结果）。
        try:
            if _pending_downloads.get(detail_url) is not page and not page.is_closed():
                await page.close()
        except Exception:  # noqa: BLE001
            pass


async def batch_download(
    papers: list,
    timeout_ms: int = 60_000,
    min_delay: float = 6.0,
    max_delay: float = 12.0,
    captcha_wait: int = DEFAULT_WAIT,
    output_dir: Optional[str] = None,
) -> Dict:
    """
    批量下载论文列表（顺序下载，随机化间隔，内置验证码等待）。

    Args:
        papers:       [{"title": ..., "url": ...}, ...] 列表
        timeout_ms:   每篇下载超时（毫秒）
        min_delay:    两篇之间最小间隔秒数（默认 6 秒）
        max_delay:    两篇之间最大间隔秒数（默认 12 秒）
        captcha_wait: 兼容旧调用保留。检测到验证时立即暂停

    Returns:
        {"success_count": int, "fail_count": int, "captcha_count": int, "results": [...]}
    """
    results = []
    for i, p in enumerate(papers):
        result = await download_paper(
            detail_url=p.get("url") or p.get("href", ""),
            title=p.get("title"),
            timeout_ms=timeout_ms,
            captcha_wait=captcha_wait,
            output_dir=output_dir,
        )
        result["title"] = p.get("title", "")
        results.append(result)

        if result.get("verification_required"):
            break
        if i < len(papers) - 1:
            # 验证码后额外加长间隔，给服务端充分冷却时间
            if result.get("captcha"):
                delay = max_delay * 2
            else:
                delay = random.uniform(min_delay, max_delay)
            await asyncio.sleep(delay)

    success    = [r for r in results if r["success"]]
    captcha_ct = sum(1 for r in results if r.get("captcha"))
    return {
        "success_count": len(success),
        "fail_count":    len(results) - len(success),
        "captcha_count": captcha_ct,
        "verification_required": any(r.get("verification_required") for r in results),
        "remaining": len(papers) - len(results),
        "results":       results,
    }
