"""clickWord（点选文字）验证的自动尝试。

知网验证页按 ``captchaType`` 渲染三种组件（见 verify 前端 ``chunk_504``）：
``blockPuzzle`` → 滑块、``clickWord`` → 点选文字、``charWord`` → 输入文字。
滑块由 :mod:`cnki.captcha` 自动通过；点选文字此前一律转人工。

本模块把点选文字也做成"先试一次、失败立即交给人"的能力，流程与真人一致：

1. 从 ``.verify-bar-area .verify-msg`` 读出提示（``请依次点击【应,活,也】``）；
2. 取 ``.verify-img-panel img`` 的 data URL 背景图；
3. 纯色平涂 + 局部对比度筛出候选字块，再用系统字体按**字块原生尺寸**做多字体/多角度
   IoU 模板匹配，把提示里的每个字对应到唯一字块（穷举分配取总分最高）；
4. 按提示顺序、以拟人节奏（随机间隔 + 轻微位置抖动）依次点击；
5. 等页面显示"验证成功"或离开 ``/verify/``；失败就把新图留给人工。

默认关闭：``CNKI_AUTO_CLICKWORD=1`` 才会尝试（``CNKI_CLICKWORD_ATTEMPTS`` 控制尝试次数，
默认 1）。失败不会写暂停标记，也不会反复提交，交给 :mod:`cnki.verification` 的人工流程。

⚠️ 现状（2026-12 实测，量测脚本 ``scripts/clickword_eval.py``）：

- 纯模板匹配：12 张过 1 张（约 8%）；
- 加 ddddocr 逐字识别（两模型 × 两种预处理多数投票）后：36 个目标字里 25 个能被
  唯一识别（69%），但要求三个字全对时只有 3/12 张达标；站点真实校验 10 张里过 1 张，
  其余 9 张因置信度不足直接放弃。
- 卡点：验证码字块随机字体、旋转 ±30°、部分被背景遮挡或半透明，通用验证码 OCR
  对这类「孤立单字」的召回仍不够。

因此默认关闭；开启后也只在置信度足够时才点击，否则立即放弃，
既不提交错误坐标、也不制造失败次数。

后续如果要做，路线已整理成 issue（自建单字分类器：多字体合成样本 + 小 CNN + 置信度门限，
再用 ``scripts/clickword_eval.py`` 拿站点真值做回归）。模块启用 OCR 需要额外安装
``ddddocr``（不装则自动退回模板匹配）。
"""

import asyncio
import base64
import io
import os
import random
import re
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont

CANVAS = 128
ANGLES = (-30, -22, -14, -7, 0, 7, 14, 22, 30)
_MIN_SCORE = float(os.getenv("CNKI_CLICKWORD_MIN_SCORE", "0.55"))
_FONT_CANDIDATES = (
    ("msyhbd", r"msyhbd.ttc"),
    ("dengb", r"Dengb.ttf"),
    ("simhei", r"simhei.ttf"),
)
_PROMPT = re.compile(r"【([^】]{1,40})】")
_CLICK_TIMEOUT = float(os.getenv("CNKI_CLICKWORD_TIMEOUT", "8"))
_TEMPLATE_CACHE: dict[tuple[str, str, int, int, int], np.ndarray] = {}
_OCR_ENGINES = None
_OCR_FAILED = False
_FONT_CACHE: dict[str, str] = {}


def enabled() -> bool:
    return os.getenv("CNKI_AUTO_CLICKWORD", "0").strip().lower() in {"1", "true", "yes", "on"}


def attempts() -> int:
    try:
        return max(1, min(3, int(os.getenv("CNKI_CLICKWORD_ATTEMPTS", "1"))))
    except ValueError:
        return 1


def _windows_font(name: str) -> str | None:
    if name in _FONT_CACHE:
        return _FONT_CACHE[name] or None
    roots = [os.environ.get("WINDIR", r"C:\Windows") + r"\Fonts",
             "/System/Library/Fonts", "/usr/share/fonts/truetype", "/Library/Fonts"]
    for root in roots:
        candidate = os.path.join(root, name)
        if os.path.isfile(candidate):
            _FONT_CACHE[name] = candidate
            return candidate
    _FONT_CACHE[name] = ""
    return None


def _font(path: str, size: int):
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return None


def _render(char: str):
    out = []
    for font_name, filename in _FONT_CANDIDATES:
        path = _windows_font(filename)
        if not path:
            continue
        font = _font(path, CANVAS * 2)
        if font is None:
            continue
        img = Image.new("L", (CANVAS * 3, CANVAS * 3), 0)
        ImageDraw.Draw(img).text((CANVAS, CANVAS), char, fill=255, font=font)
        box = img.getbbox()
        if box:
            out.append((font_name, img.crop(box)))
    return out


def _close(mask: np.ndarray, rounds: int = 1) -> np.ndarray:
    m = mask
    for _ in range(rounds):
        p = np.pad(m, 1, constant_values=False)
        m = (p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:])
    for _ in range(rounds):
        p = np.pad(m, 1, constant_values=True)
        m = (p[1:-1, 1:-1] & p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:])
    return m


def _label(mask: np.ndarray, min_area: int = 40):
    h, w = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    out = []
    for y in range(h):
        for x in range(w):
            if not mask[y, x] or seen[y, x]:
                continue
            stack = [(y, x)]
            seen[y, x] = True
            ys, xs = [], []
            while stack:
                cy, cx = stack.pop()
                ys.append(cy)
                xs.append(cx)
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        ny, nx = cy + dy, cx + dx
                        if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                            seen[ny, nx] = True
                            stack.append((ny, nx))
            if len(ys) >= min_area:
                out.append((min(xs), min(ys), max(xs) + 1, max(ys) + 1, len(ys)))
    return out


def _ring_contrast(arr, box, sub):
    x0, y0, x1, y1 = box
    pad = 4
    h, w = arr.shape[:2]
    rx0, ry0 = max(0, x0 - pad), max(0, y0 - pad)
    rx1, ry1 = min(w, x1 + pad), min(h, y1 + pad)
    region = arr[ry0:ry1, rx0:rx1]
    ring = np.ones(region.shape[:2], dtype=bool)
    ring[y0 - ry0:y0 - ry0 + sub.shape[0], x0 - rx0:x0 - rx0 + sub.shape[1]] = ~sub
    pixels = region[ring]
    return pixels


def candidates(img: Image.Image) -> list[dict]:
    """找出图里所有像"纯色平涂汉字"的字块。

    先按颜色把**所有**连通块（含很小的偏旁点画）取出来，按颜色 + 距离合并成一个字，
    再对合并后的整字做尺寸/填充率/对比度校验。否则「活、江、你」这类偏旁分离的字
    会丢掉偏旁、只剩半边，模板匹配必然认错。
    """
    arr = np.asarray(img.convert("RGB")).astype(np.int16)
    quant = (arr // 24) * 24 + 12
    colors, counts = np.unique(quant.reshape(-1, 3), axis=0, return_counts=True)
    raw: list[dict] = []
    for color, count in zip(colors, counts):
        if count < 100:
            continue
        high, low = int(color.max()), int(color.min())
        sat = 0.0 if high == 0 else (high - low) / high
        if sat < 0.35:
            continue
        mask = (np.abs(arr - color.reshape(1, 1, 3)).max(axis=2) <= 18)
        for x0, y0, x1, y1, area in _label(mask, min_area=18):
            raw.append({"box": (x0, y0, x1, y1), "area": area,
                        "color": tuple(int(v) for v in color)})
    found = []
    for item in _merge(raw):
        x0, y0, x1, y1 = item["box"]
        bw, bh = x1 - x0, y1 - y0
        if not (14 <= bh <= 46 and 8 <= bw <= 52 and item["area"] >= 100):
            continue
        region = arr[y0:y1, x0:x1]
        # 平涂判定只看"核心像素"：放宽容差会把抗锯齿边缘也算进来，方差失真。
        core = (np.abs(region - np.asarray(item["color"])).max(axis=2) <= 18)
        wide = (np.abs(region - np.asarray(item["color"])).max(axis=2) <= 34)
        values = region[core]
        if not len(values) or float(values.std(axis=0).mean()) > 2.5:
            continue
        fill = item["area"] / float(bw * bh)
        if not 0.08 <= fill <= 0.82:
            continue
        ring = _ring_contrast(arr, (x0, y0, x1, y1), wide)
        if len(ring) < 12:
            continue
        contrast = float(np.abs(np.median(ring, axis=0) - np.asarray(item["color"])).max())
        if contrast < 55:  # 半透明"幽灵字"与背景色差很小，不是可点击目标
            continue
        found.append(item)
    for item in found:
        item["glyph"] = _glyph_mask(arr, item)
    return [item for item in found if item["glyph"] is not None and item["glyph"].sum() > 60]


def _merge(boxes):
    """同一字符被背景切断的笔画按颜色与距离合并。"""
    boxes = sorted(boxes, key=lambda b: -b["area"])
    merged: list[dict] = []
    for box in boxes:
        x0, y0, x1, y1 = box["box"]
        target, best_gap = None, None
        for other in merged:
            ox0, oy0, ox1, oy1 = other["box"]
            if max(abs(a - b) for a, b in zip(box["color"], other["color"])) > 30:
                continue
            gap_x = max(0, max(x0, ox0) - min(x1, ox1))
            gap_y = max(0, max(y0, oy0) - min(y1, oy1))
            size = max(y1 - y0, oy1 - oy0)
            if gap_x <= size * 0.45 and gap_y <= size * 0.45:
                width = max(x1, ox1) - min(x0, ox0)
                height = max(y1, oy1) - min(y0, oy0)
                if width > 2.1 * max(height, 1):
                    continue
                if best_gap is None or gap_x + gap_y < best_gap:
                    best_gap = gap_x + gap_y
                    target = other
        if target is None:
            merged.append(dict(box=box["box"], area=box["area"], color=box["color"]))
        else:
            ox0, oy0, ox1, oy1 = target["box"]
            target["box"] = (min(x0, ox0), min(y0, oy0), max(x1, ox1), max(y1, oy1))
            target["area"] += box["area"]
    return merged


def _glyph_mask(arr, comp):
    x0, y0, x1, y1 = comp["box"]
    color = np.asarray(comp["color"])
    pad = 2
    rx0, ry0 = max(0, x0 - pad), max(0, y0 - pad)
    rx1, ry1 = min(arr.shape[1], x1 + pad), min(arr.shape[0], y1 + pad)
    region = arr[ry0:ry1, rx0:rx1]
    mask = _close(np.abs(region - color).max(axis=2) <= 34, 1)
    if not mask.any():
        return None
    ys, xs = np.nonzero(mask)
    return mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]


def _normalize(mask: np.ndarray, size=None) -> np.ndarray:
    target = size if size else (mask.shape[1], mask.shape[0])
    pil = Image.fromarray((mask * 255).astype(np.uint8))
    return np.asarray(pil.resize(target, Image.LANCZOS)) > 96


def _template_masks(char: str, width: int, height: int):
    """按字块的实际尺寸（原生尺度）渲染模板：放大字块会糊掉笔画细节。"""
    width = max(8, int(width))
    height = max(8, int(height))
    out = []
    for font_name, glyph in _render(char):
        base = glyph.resize((CANVAS, CANVAS), Image.LANCZOS)
        for angle in ANGLES:
            key = (char, font_name, angle, width, height)
            mask = _TEMPLATE_CACHE.get(key)
            if mask is None:
                rotated = base.rotate(angle, resample=Image.BICUBIC, expand=False)
                mask = np.asarray(rotated.resize((width, height), Image.LANCZOS)) > 96
                _TEMPLATE_CACHE[key] = mask
            if mask.sum() >= 20:
                out.append(mask)
    return out


def _iou(a: np.ndarray, b: np.ndarray) -> float:
    union = np.logical_or(a, b).sum()
    if not union:
        return 0.0
    return float(np.logical_and(a, b).sum()) / float(union)


def _score(glyph: np.ndarray, word: str) -> float:
    height, width = glyph.shape
    best = 0.0
    for mask in _template_masks(word, width, height):
        best = max(best, _iou(glyph, mask))
    return best




def _ocr_engines():
    """ddddocr 的两个模型（beta / 标准）；不可用时返回空列表。"""
    global _OCR_ENGINES, _OCR_FAILED
    if _OCR_ENGINES is not None or _OCR_FAILED:
        return _OCR_ENGINES or []
    try:
        import ddddocr
        _OCR_ENGINES = [ddddocr.DdddOcr(show_ad=False, beta=True),
                        ddddocr.DdddOcr(show_ad=False, beta=False)]
    except Exception as error:  # noqa: BLE001
        _OCR_FAILED = True
        print(f"点选文字 OCR 不可用（{error}），退回模板匹配", file=sys.stderr, flush=True)
        _OCR_ENGINES = []
    return _OCR_ENGINES


def _ocr_payloads(mask: np.ndarray):
    ys, xs = np.nonzero(mask)
    if not len(ys):
        return []
    crop = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    height, width = crop.shape
    scale = max(2, int(round(64 / max(height, 1))))
    big = Image.fromarray((crop * 255).astype(np.uint8)).resize(
        (width * scale, height * scale), Image.LANCZOS)
    payloads = []
    for invert in (False, True):
        canvas = Image.new("L", (big.width + 20, big.height + 20), 0 if invert else 255)
        glyph = big.point(lambda v: 255 - v) if invert else big
        canvas.paste(glyph, (10, 10))
        buffer = io.BytesIO()
        canvas.convert("RGB").save(buffer, format="PNG")
        payloads.append(buffer.getvalue())
    return payloads


def _recognize(mask: np.ndarray) -> tuple[str, float]:
    """多模型、多种预处理的多数投票；返回 (文本, 投票占比)。"""
    engines = _ocr_engines()
    if not engines:
        return "", 0.0
    votes: dict[str, int] = {}
    confidences: dict[str, float] = {}
    for engine in engines:
        for payload in _ocr_payloads(mask):
            try:
                result = engine.classification(payload, probability=True)
            except Exception:  # noqa: BLE001
                continue
            text = (result.get("text") if isinstance(result, dict) else str(result)) or ""
            text = text.strip()
            if not text:
                continue
            confidence = float((result or {}).get("confidence") or 0.0) if isinstance(result, dict) else 0.0
            votes[text] = votes.get(text, 0) + 1
            confidences[text] = max(confidences.get(text, 0.0), confidence)
    if not votes:
        return "", 0.0
    best = max(votes, key=lambda t: (votes[t], confidences.get(t, 0.0)))
    total = sum(votes.values())
    return best, votes[best] / total if total else 0.0

def _assign(words: list[str], comps: list[dict]) -> tuple[dict, float]:
    n = len(comps)
    best = ({}, -1.0)

    def walk(index, used, chosen, total):
        nonlocal best
        if index == len(words):
            if total > best[1]:
                best = (dict(chosen), total)
            return
        word = words[index]
        for ci in range(n):
            if ci in used:
                continue
            used.add(ci)
            chosen[word] = ci
            walk(index + 1, used, chosen, total + comps[ci]["scores"].get(word, 0.0))
            del chosen[word]
            used.discard(ci)

    walk(0, set(), {}, 0.0)
    return best


def solve_image(image: Image.Image, words: list[str],
                debug_path: str | None = None) -> dict:
    """在验证码图片里定位 words 中每个字，返回按顺序的点击坐标（图片像素空间）。"""
    comps = candidates(image)
    for comp in comps:
        comp["mask"] = _normalize(comp["glyph"])
        comp["ocr"], comp["vote"] = _recognize(comp["glyph"])
        comp["scores"] = {}
        for word in words:
            text = comp["ocr"]
            if text == word:
                ocr_score = 1.0
            elif text and (word in text or text in word):
                ocr_score = 0.9
            else:
                ocr_score = 0.0
            template_score = _score(comp["mask"], word)
            comp["scores"][word] = max(ocr_score, template_score)
    chosen, total = _assign(words, comps)
    result = {"words": words, "candidates": [list(c["box"]) for c in comps],
              "chosen": {}, "total": round(total, 3)}
    for word, ci in chosen.items():
        x0, y0, x1, y1 = comps[ci]["box"]
        result["chosen"][word] = {"box": [x0, y0, x1, y1],
                                  "center": [round((x0 + x1) / 2, 1), round((y0 + y1) / 2, 1)],
                                  "score": round(comps[ci]["scores"][word], 3),
                                  "ocr": comps[ci]["ocr"]}
    weak = [w for w, info in result["chosen"].items() if info["score"] < _MIN_SCORE]
    result["complete"] = (len(chosen) == len(words)
                          and len(set(chosen.values())) == len(words)
                          and not weak)
    result["weak"] = weak
    if debug_path:
        canvas = image.copy()
        draw = ImageDraw.Draw(canvas)
        for comp in comps:
            draw.rectangle(comp["box"], outline=(0, 0, 255))
        for word, info in result["chosen"].items():
            x0, y0, x1, y1 = info["box"]
            draw.rectangle((x0, y0, x1, y1), outline=(255, 0, 0), width=2)
            draw.text((max(0, x0), max(0, y0 - 10)), word, fill=(255, 0, 0))
        canvas.resize((canvas.width * 3, canvas.height * 3), Image.NEAREST).save(debug_path)
    return result


def parse_prompt(text: str) -> list[str]:
    match = _PROMPT.search(text or "")
    if not match:
        return []
    return [part.strip() for part in re.split(r"[,，、\s]+", match.group(1)) if part.strip()]


async def solve(page, debug_dir: str | None = None) -> dict:
    """在打开的 clickWord 验证页上尝试点选；返回 {solved, words, points, reason}。"""
    try:
        text = await page.locator(".verify-bar-area .verify-msg").first.inner_text(timeout=1200)
    except Exception:  # noqa: BLE001
        text = ""
    words = parse_prompt(text)
    if not words:
        return {"solved": False, "reason": "prompt_unparsed", "prompt": text}
    if len(words) != 3:
        # 组件的 checkNum 固定为 3，点多/点少都不会触发提交，别浪费尝试次数。
        return {"solved": False, "reason": "unsupported_word_count", "prompt": text,
                "words": words}
    image = page.locator(".verify-img-panel img").first
    src = await image.get_attribute("src") or ""
    if "base64," not in src:
        return {"solved": False, "reason": "image_missing"}
    data = base64.b64decode(src.split("base64,", 1)[1])
    try:
        img = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:  # noqa: BLE001
        return {"solved": False, "reason": "image_undecodable"}
    debug_path = None
    if debug_dir:
        debug_path = os.path.join(debug_dir, f"clickword_{int(asyncio.get_running_loop().time())}.png")
    solved = solve_image(img, words, debug_path=debug_path)
    if not solved["complete"]:
        return {"solved": False, "reason": "incomplete", "words": words, "detail": solved}
    box = await image.bounding_box()
    if not box:
        return {"solved": False, "reason": "image_not_visible"}
    scale_x = box["width"] / img.width
    scale_y = box["height"] / img.height
    points = []
    for word in words:
        cx, cy = solved["chosen"][word]["center"]
        points.append((box["x"] + cx * scale_x, box["y"] + cy * scale_y))
    # 拟人节奏：先移动再点击，字间随机停顿，落点带 1–2 像素抖动。
    for index, (x, y) in enumerate(points):
        jitter_x = x + random.uniform(-2.0, 2.0)
        jitter_y = y + random.uniform(-2.0, 2.0)
        await page.mouse.move(jitter_x - random.uniform(6, 14), jitter_y - random.uniform(4, 10),
                              steps=random.randint(4, 8))
        await asyncio.sleep(random.uniform(0.08, 0.22))
        await page.mouse.click(jitter_x, jitter_y, delay=random.randint(40, 110))
        if index < len(points) - 1:
            await asyncio.sleep(random.uniform(0.35, 0.85))
    ok = await _wait_outcome(page)
    return {"solved": ok, "words": words, "points": [[round(x, 1), round(y, 1)] for x, y in points],
            "reason": "ok" if ok else "rejected"}


async def _wait_outcome(page) -> bool:
    deadline = asyncio.get_running_loop().time() + _CLICK_TIMEOUT
    while asyncio.get_running_loop().time() < deadline:
        url = page.url or ""
        if "/verify/" not in url:
            return True
        try:
            text = await page.locator(".verify-bar-area .verify-msg").first.inner_text(timeout=500)
        except Exception:  # noqa: BLE001
            text = ""
        if "验证成功" in text:
            return True
        if "验证失败" in text:
            return False
        await asyncio.sleep(0.3)
    return "/verify/" not in (page.url or "")


async def is_click_word(page) -> bool:
    """URL 带 captchaType=clickWord，或页面渲染了点选组件（有图无滑块 + 含"点击"提示）。"""
    url = getattr(page, "url", "") or ""
    if "captchaType=clickWord" in url:
        return True
    try:
        has_image = await page.locator(".verify-img-panel img").count()
        slider = await page.locator(".verify-move-block").count()
        prompt = await page.locator(".verify-bar-area .verify-msg").first.inner_text(timeout=800)
    except Exception:  # noqa: BLE001
        return False
    return bool(has_image and not slider and "点击" in (prompt or ""))
