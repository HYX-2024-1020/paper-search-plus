"""captcha.py — 知网滑块拼图（blockPuzzle）自动验证。

知网对 kns.cnki.net 的检索入口启用风控：任何未持有通行 Cookie 的请求都会被
302 到 ``/verify/home?captchaType=blockPuzzle``，需要把拼图块拖到缺口处才放行。

本模块读取验证页里的背景图与拼图块，用掩膜模板匹配求出缺口横坐标，再用
带缓动的鼠标轨迹把滑块拖过去。验证通过后站点会把通行 Cookie 写入当前持久化
浏览器配置，后续检索、详情与下载都不再触发验证。

可通过环境变量 ``CNKI_AUTO_CAPTCHA=0`` 关闭自动验证（退回人工处理）。
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import random
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import numpy as np
from PIL import Image
from playwright.async_api import Error as BrowserError

_MAX_ATTEMPTS = 4
# 反爬策略：短时间连续解题会直接把风控从滑块升级为点选文字（clickWord），
# 因此解题成功后先冷却，并在时间窗内限制解题次数。
_SOLVE_COOLDOWN = float(os.getenv("CNKI_CAPTCHA_COOLDOWN", "6"))
_SOLVE_WINDOW_SECONDS = float(os.getenv("CNKI_CAPTCHA_WINDOW", "300"))
_SOLVE_WINDOW_LIMIT = int(os.getenv("CNKI_CAPTCHA_WINDOW_LIMIT", "3"))
_solve_history: list[float] = []
# 拼图块只取不透明的部分参与匹配，避免边缘半透明像素干扰。
_ALPHA_THRESHOLD = 200
# 匹配置信度阈值：代价过高或与次优解差距过小时视为不可信，换图重试。
_MAX_MATCH_COST = 45.0
_MIN_MATCH_MARGIN = 6.0

_CHALLENGE_HINTS = ("/verify/", "/captcha", "/robot")
_PUZZLE_SELECTOR = ".verify-move-block"
_BG_SELECTOR = ".verify-img-panel img"
_PIECE_SELECTOR = ".verify-sub-block img"

_READ_SELECTORS_JS = """([bgSel, pieceSel]) => {
    const bg = document.querySelector(bgSel);
    const piece = document.querySelector(pieceSel);
    const panel = document.querySelector('.verify-img-panel');
    const block = document.querySelector('.verify-move-block');
    const rect = panel ? panel.getBoundingClientRect() : null;
    return {
        bg: bg ? bg.getAttribute('src') : null,
        piece: piece ? piece.getAttribute('src') : null,
        naturalWidth: bg ? bg.naturalWidth : 0,
        panelWidth: rect ? rect.width : 0,
        blockLeft: block ? block.getBoundingClientRect().left : 0,
        panelLeft: rect ? rect.left : 0,
    };
}"""


def enabled() -> bool:
    """自动验证开关（默认开启）。"""
    return os.getenv("CNKI_AUTO_CAPTCHA", "1").strip().lower() not in {"0", "false", "no", "off"}


def is_challenge_url(url: str) -> bool:
    path = urlsplit(url or "").path.lower()
    return any(part in path for part in _CHALLENGE_HINTS)


def challenge_type(url: str) -> str | None:
    """从验证页 URL 读出验证码形态（blockPuzzle / clickWord …）。"""
    try:
        values = parse_qs(urlsplit(url or "").query).get("captchaType")
    except ValueError:
        return None
    return values[0] if values else None


def _decode_data_url(src: str) -> Image.Image | None:
    if not src or "," not in src:
        return None
    try:
        raw = base64.b64decode(src.split(",", 1)[1])
        return Image.open(io.BytesIO(raw)).convert("RGBA")
    except Exception:
        return None


def find_gap_offset(background: Image.Image, piece: Image.Image) -> dict:
    """在背景图里定位拼图缺口，返回 {x, y, cost, margin, width, height}。

    拼图块可能来自背景的任意纵向位置，只在 y=0 处横向滑动会错位，
    因此这里在 (x, y) 二维上做带掩膜的 SSD，用 FFT 计算互相关以保持速度。
    """
    bg = np.asarray(background.convert("L")).astype(np.float32)
    piece_rgba = piece.convert("RGBA")
    arr = np.asarray(piece_rgba)
    mask = arr[..., 3] > _ALPHA_THRESHOLD
    if not mask.any():
        raise ValueError("拼图块没有不透明像素")
    ys, xs = np.nonzero(mask)
    piece_rgba = piece_rgba.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))
    pa_rgba = np.asarray(piece_rgba)
    patch = np.asarray(piece_rgba.convert("L")).astype(np.float32)
    mask = pa_rgba[..., 3] > _ALPHA_THRESHOLD
    ph, pw = patch.shape
    height, width = bg.shape
    if ph > height or pw > width:
        raise ValueError("拼图块大于背景图")
    mask_f = mask.astype(np.float32)
    ink = float(mask_f.sum())
    if ink <= 0:
        raise ValueError("拼图块没有不透明像素")

    fh, fw = height + ph, width + pw
    spectrum = np.conj(np.fft.rfft2(patch * mask_f, (fh, fw)))
    corr = np.fft.irfft2(np.fft.rfft2(bg, (fh, fw)) * spectrum, (fh, fw))[ph - 1:height, pw - 1:width]
    ones = np.ones((ph, pw), dtype=np.float32)
    ones_spectrum = np.conj(np.fft.rfft2(ones, (fh, fw)))
    win = np.fft.irfft2(np.fft.rfft2(mask_f, (fh, fw)) * ones_spectrum, (fh, fw))[ph - 1:height, pw - 1:width]
    sum_bg = np.fft.irfft2(np.fft.rfft2(bg, (fh, fw)) * ones_spectrum, (fh, fw))[ph - 1:height, pw - 1:width]
    sum_bg2 = np.fft.irfft2(np.fft.rfft2(bg ** 2, (fh, fw)) * ones_spectrum, (fh, fw))[ph - 1:height, pw - 1:width]
    pc2 = float((patch[mask] ** 2).sum())
    ssd = sum_bg2 - 2.0 * corr + pc2
    ssd = np.abs(ssd) / max(1.0, ink)
    idx = int(np.argmin(ssd))
    y, x = np.unravel_index(idx, ssd.shape)
    flat = ssd.ravel()
    second = np.partition(flat, 1)[1] if flat.size > 1 else float(ssd[y, x])
    return {"x": int(x), "y": int(y), "cost": float(ssd[y, x]),
            "margin": float(second - ssd[y, x]), "width": int(pw), "height": int(ph)}


def _match_scores(background: Image.Image, piece: Image.Image) -> list[tuple[float, int]]:
    """返回按代价升序排列的 (代价, 横坐标) 列表。

    浏览器里 ``.verify-sub-block img`` 显示的就是缺口位置的拼图块（纵向已对齐），
    所以这里只在 y=0 处横向滑动；接口返回的整幅拼图请用 :func:`find_gap_offset`。
    """
    bg = np.asarray(background.convert("RGB")).astype(np.float32)
    pa = np.asarray(piece.convert("RGBA")).astype(np.float32)
    rgb, alpha = pa[..., :3], pa[..., 3]
    mask = alpha > _ALPHA_THRESHOLD
    if not mask.any():
        raise ValueError("拼图块没有不透明像素")
    height, width = bg.shape[:2]
    ph, pw = rgb.shape[:2]
    scores: list[tuple[float, int]] = []
    for x in range(0, max(1, width - pw + 1)):
        patch = bg[0:ph, x : x + pw]
        if patch.shape[:2] != rgb.shape[:2]:
            continue
        diff = np.abs(patch - rgb).mean(axis=2)
        scores.append((float(diff[mask].mean()), x))
    scores.sort()
    return scores


def swap_challenge_type(url: str, captcha_type: str = "blockPuzzle") -> str:
    """把验证页 URL 的 ``captchaType`` 换成滑块，保留 ident/captchaId/returnUrl。

    知网按 URL 参数决定渲染哪个组件，并向 ``/verify-api/get`` 请求对应类型；
    实测接口会照单发滑块挑战，而 ``/verify-api/web/check`` 只看本次 get 拿到的
    token，因此点选/输入类挑战可以改判成滑块来解。
    """
    parts = urlsplit(url or "")
    if "/verify/" not in parts.path:
        return url
    query = parse_qs(parts.query, keep_blank_values=True)
    query["captchaType"] = [captcha_type]
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query, doseq=True), parts.fragment))


async def switch_to_block_puzzle(page) -> bool:
    """点选/输入类验证页 → 以 blockPuzzle 重新打开，等滑块控件出现。"""
    if not enabled():
        return False
    target = swap_challenge_type(getattr(page, "url", ""))
    if target == getattr(page, "url", ""):
        return False
    try:
        await page.goto(target, wait_until="domcontentloaded", timeout=20000)
    except BrowserError:
        return False
    for _ in range(20):
        if await _visible(page, _PUZZLE_SELECTOR):
            return True
        if not is_challenge_url(page.url):
            return False
        await asyncio.sleep(0.25)
    return False


async def _read_state(page) -> dict | None:
    try:
        state = await page.evaluate(_READ_SELECTORS_JS, [_BG_SELECTOR, _PIECE_SELECTOR])
    except BrowserError:
        return None
    if not state or not state.get("bg") or not state.get("piece"):
        return None
    return state


async def _visible(page, selector: str) -> bool:
    try:
        return await page.locator(selector).first.is_visible(timeout=800)
    except Exception:
        return False


async def _drag(page, distance: float, block_left: float, panel_left: float) -> None:
    box = await page.locator(_PUZZLE_SELECTOR).first.bounding_box()
    if not box:
        raise BrowserError("找不到滑块位置")
    # 拖动起点取滑块中心，位移量与图片像素一一对应（1:1 显示时即缺口横坐标）。
    inset = block_left - panel_left
    start_x = box["x"] + box["width"] / 2
    start_y = box["y"] + box["height"] / 2
    await page.mouse.move(start_x, start_y)
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.10, 0.18))
    steps = random.randint(22, 32)
    for index in range(1, steps + 1):
        ratio = index / steps
        # 先快后慢，模拟人手收尾时的减速。
        eased = 1 - (1 - ratio) ** 2.2
        await page.mouse.move(
            start_x + distance * eased + random.uniform(-0.5, 0.5),
            start_y + random.uniform(-0.4, 0.4),
        )
        await asyncio.sleep(random.uniform(0.008, 0.028))
    await page.mouse.move(start_x + distance, start_y)
    await asyncio.sleep(random.uniform(0.05, 0.12))
    await page.mouse.up()


async def _wait_settled(page) -> None:
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=8000)
    except Exception:
        pass


async def _left_challenge(page, timeout: float = 10.0) -> bool:
    """等待页面真正离开验证页（站点验证成功后会自动跳回 returnUrl）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if not is_challenge_url(page.url):
            await _wait_settled(page)
            if not is_challenge_url(page.url):
                return True
        await asyncio.sleep(0.2)
    return not is_challenge_url(page.url)


async def _wait_new_puzzle(page, previous_bg: str | None, timeout: float = 6.0) -> bool:
    """验证失败后站点会换一张图；等背景图真正换掉再重试，避免读到新旧混搭。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        state = await _read_state(page)
        if state and state.get("bg") and state["bg"] != previous_bg:
            await asyncio.sleep(0.35)
            return True
        await asyncio.sleep(0.25)
    return False


async def _refresh_puzzle(page) -> None:
    """点击验证图右上角的刷新按钮，换一张更易识别的图。"""
    try:
        loc = page.locator(".verify-refresh").first
        if await loc.count():
            await loc.click(timeout=2000)
            await asyncio.sleep(0.8)
    except Exception:
        pass


async def solve_block_puzzle(page, attempts: int = _MAX_ATTEMPTS) -> bool:
    """尝试自动通过滑块拼图。返回是否已放行。"""
    if not enabled():
        return False
    now = time.monotonic()
    recent = [stamp for stamp in _solve_history if now - stamp < _SOLVE_WINDOW_SECONDS]
    _solve_history[:] = recent
    if len(recent) >= _SOLVE_WINDOW_LIMIT:
        print(
            f"知网滑块验证：{_SOLVE_WINDOW_SECONDS:.0f} 秒内已解题 {len(recent)} 次，"
            "为避免风控升级为点选文字验证，本次转入人工流程。",
            file=sys.stderr, flush=True,
        )
        return False
    previous_bg = None
    for attempt in range(1, attempts + 1):
        ctype = challenge_type(page.url)
        if ctype and ctype != "blockPuzzle":
            print(f"知网滑块验证：当前为 {ctype} 验证（非滑块拼图），转入人工流程",
                  file=sys.stderr, flush=True)
            return False
        print(f"知网滑块验证：开始第 {attempt} 次（{page.url.split('?')[0]}）", file=sys.stderr, flush=True)
        if not is_challenge_url(page.url) and not await _visible(page, ".verifybox"):
            return True
        if not await _visible(page, _PUZZLE_SELECTOR):
            print("知网滑块验证：未发现滑块控件，转入人工流程", file=sys.stderr, flush=True)
            # 不是滑块拼图（例如点选文字），交给人工流程。
            return False
        state = await _read_state(page)
        print(f"知网滑块验证：读取图像={'成功' if state else '失败'}", file=sys.stderr, flush=True)
        if state is None:
            await asyncio.sleep(0.4)
            continue
        previous_bg = state["bg"]
        background = _decode_data_url(state["bg"])
        piece = _decode_data_url(state["piece"])
        if background is None or piece is None:
            await asyncio.sleep(0.4)
            continue
        try:
            scores = _match_scores(background, piece)
        except Exception as error:  # noqa: BLE001
            print(f"知网滑块定位失败：{error}", file=sys.stderr, flush=True)
            return False
        if not scores:
            return False
        cost, offset = scores[0]
        margin = scores[1][0] - cost if len(scores) > 1 else 999.0
        # 显示宽度与图片原始宽度不一致时按比例换算拖拽距离。
        display = state.get("panelWidth") or background.width
        distance = offset * (display / background.width)
        print(
            f"知网滑块验证：第 {attempt} 次，缺口 x={offset}（代价 {cost:.1f}，"
            f"与次优差 {margin:.1f}，拖拽 {distance:.0f}px）",
            file=sys.stderr, flush=True,
        )
        try:
            await _drag(page, distance, state.get("blockLeft", 0.0), state.get("panelLeft", 0.0))
        except BrowserError as error:
            print(f"知网滑块拖动失败：{error}", file=sys.stderr, flush=True)
            return False
        if await _left_challenge(page):
            _solve_history.append(time.monotonic())
            print("知网滑块验证：已通过", file=sys.stderr, flush=True)
            if _SOLVE_COOLDOWN > 0:
                await asyncio.sleep(_SOLVE_COOLDOWN)
            return True
        # 失败后站点一般会自动换图；没换就点刷新按钮，再来一次。
        if not await _wait_new_puzzle(page, previous_bg, timeout=3.0):
            await _refresh_puzzle(page)
            await asyncio.sleep(0.5)
        previous_bg = None
    return False


async def solve_if_challenged(page) -> bool:
    """页面处于知网验证页时尝试自动通过；不在验证页返回 False。"""
    if not enabled():
        return False
    if not is_challenge_url(page.url) and not await _visible(page, ".verifybox"):
        return False
    return await solve_block_puzzle(page)


async def probe_page(page) -> dict:
    """诊断用：返回当前页面是否处于知网验证及可识别的控件状态。"""
    try:
        return await page.evaluate("""() => ({
            url: location.href,
            title: document.title,
            puzzle: !!document.querySelector('.verify-move-block'),
            bg: !!document.querySelector('.verify-img-panel img'),
            piece: !!document.querySelector('.verify-sub-block img'),
            box: !!document.querySelector('.verifybox'),
            body: (document.body.innerText || '').slice(0, 120)
        })""")
    except Exception as error:  # noqa: BLE001
        return {"error": f"{type(error).__name__}: {error}", "url": page.url}
