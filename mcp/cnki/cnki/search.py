"""
search.py — CNKI 文献检索

策略：表单交互检索（2026 验证可用）。
  1. 打开 kns8s 首页
  2. 在 #txt_search 填关键词，点 .search-btn
  3. 跳转到结果页，解析 .result-table-list 表格

注：CNKI 旧版 SKey GET 参数已失效，必须走表单提交。
"""

import asyncio
import re
from typing import List, Dict, Optional, Literal
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError

from .foreground import background_page
from .browser import get_context
from .quality import observed_order
from .verification import (
    DEFAULT_WAIT, active as _detect_captcha, guard_operation,
    pause_for_verification, pause_if_active, verification_result,
)

# 检索入口页
_SEARCH_HOME = "https://kns.cnki.net/kns8s/"

SOURCE_CATEGORIES = {
    "EI": ("EI", "EI来源期刊"),
    "北大核心": ("北大核心", "中文核心期刊", "北大核心期刊"),
    "CSCD": ("CSCD", "CSCD来源期刊"),
    "CSSCI": ("CSSCI", "CSSCI来源期刊"),
    "SCI": ("SCI", "SCI来源期刊"),
}


async def _result_signature(page):
    body = await page.locator("body").inner_text()
    match = re.search(r"共找到\s*([\d,]+)\s*条结果", body)
    if not match and any(marker in body for marker in _NO_RESULT_TEXTS):
        total = 0
    else:
        total = int(match[1].replace(",", "")) if match else None
    rows = await page.locator(".result-table-list tbody tr").evaluate_all(
        "rows => rows.slice(0, 5).map(row => row.querySelector('td.name a')?.getAttribute('href') || row.innerText)"
    )
    return total, rows


async def _wait_results_refresh(page, before, timeout: float = 2.0) -> None:
    """Wait briefly for result rows or total count to change after a facet or sort click."""
    if len(before[1]) <= 1 and before[0] is not None and before[0] <= 1:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await _detect_captcha(page):
            return
        after = await _result_signature(page)
        if after != before and (after[1] or after[0] == 0):
            return
        await asyncio.sleep(0.15)


def _basic_query_from_professional(query: str) -> str | None:
    """把「只由 SU 子句以 AND 连接」的专业检索式降级为基础检索词。

    知网专业检索结果页没有「来源类别」分面（该分面只存在于总库/高级检索视图），
    因此带 source_index 的专业检索无法在结果页二次筛选。对最常见的
    ``SU='A' and SU='B'`` 形式，改用 ``A B`` 做基础检索再去勾选分面，语义最接近。
    复合字段（TI/KY/AB 等）、含 OR/NOT 逻辑或括号语法的检索式不降级，避免悄悄改变检索含义。
    """
    if re.search(r"(?i)\b(?:or|not)\b|[()]", query):
        return None
    terms = [a or b for a, b in re.findall(r"SU\s*=\s*(?:'([^']+)'|\"([^\"]+)\")", query, flags=re.I)]
    if not terms:
        return None
    residual = re.sub(r"SU\s*=\s*(?:'[^']+'|\"[^\"]+\")", "", query, flags=re.I)
    residual = re.sub(r"(?i)\band\b|\s", "", residual)
    if residual:
        return None
    return " ".join(term.strip() for term in terms if term.strip()) or None


async def _expand_source_group(page, force: bool = False) -> bool:
    """展开「来源类别」分面分组，触发站点异步加载该组选项。

    切换到「学术期刊」等单库视图后，来源类别分组会被清空并折叠，
    只有点开分组标题才会重新拉取选项。`force=True` 时即使已有选项也点一次
    （用于选项存在但整组仍折叠、input 不可见的情形）。
    """
    toggle = page.locator('dl[groupid="LYBSM"] dt').first
    if not await toggle.count():
        toggle = page.locator("dl").filter(has_text="来源类别").locator("dt").first
    if not await toggle.count():
        return False
    try:
        empty = await page.evaluate("""() => {
            const dl = document.querySelector('dl[groupid="LYBSM"]')
                || [...document.querySelectorAll('dl')].find(d => (d.innerText || '').includes('来源类别'));
            if (!dl) return false;
            const box = dl.querySelector('.resultlist');
            return !box || box.querySelectorAll('input').length === 0;
        }""")
    except Exception:
        return False
    if not empty and not force:
        return True
    try:
        await toggle.click(timeout=4000)
    except Exception:
        return False
    await asyncio.sleep(1.0)
    return True


async def _source_filter_diagnostics(page) -> dict:
    """收集「来源类别」分面的现场状态，供失败时定位选择器/分面变化。"""
    try:
        return await page.evaluate("""() => {
            const dls = [...document.querySelectorAll('dl')];
            const source = dls.find(d => (d.querySelector('dt')?.innerText || '').includes('来源类别'))
                || document.querySelector('dl[groupid="LYBSM"]');
            const box = source ? source.querySelector('.resultlist') : null;
            const labels = box ? [...box.querySelectorAll('input[type=checkbox]')]
                .map(c => c.getAttribute('title') || c.getAttribute('text') || '').filter(Boolean) : [];
            const allCbTitles = [...document.querySelectorAll('input[type=checkbox]')]
                .map(c => c.getAttribute('title') || '').filter(Boolean);
            const url = location.href;
            const totals = (document.body.innerText.match(/共找到\\s*[\\d,]+\\s*条结果/) || [null])[0];
            return {
                facet_found: Boolean(source),
                facet_groupid: source ? source.getAttribute('groupid') : null,
                facet_class: source ? source.className : null,
                option_count: labels.length,
                option_labels: labels.slice(0, 12),
                checkbox_titles_containing_core: allCbTitles.filter(t => /核心|CSSCI|CSCD|EI|SCI/.test(t)).slice(0, 12),
                selected_tags: [...document.querySelectorAll('.selected, .sel-list a, .condition a')]
                    .map(e => (e.innerText || '').trim()).filter(Boolean).slice(0, 10),
                total_text: totals,
                search_mode_hint: url.includes('AdvSearch') ? 'professional' : 'basic',
                url,
            };
        }""")
    except Exception as error:  # noqa: BLE001
        return {"diagnostics_error": f"{type(error).__name__}: {error}"}


async def _apply_source_category(page, category):
    aliases = SOURCE_CATEGORIES[category]

    def checkbox_locator():
        return page.locator(", ".join(f'input[type=checkbox][title="{label}"]' for label in aliases))

    # 侧栏分面是异步渲染的：结果表先出现时来源类别可能还没加载完，等一下再判定不可用。
    checkbox = checkbox_locator()
    expanded = False
    for attempt in range(40):
        if await checkbox.count() >= 1:
            break
        if await _detect_captcha(page):
            return {"status": "verification_required", "label": category}
        if not expanded and attempt in (4, 10, 18):
            expanded = await _expand_source_group(page)
        await asyncio.sleep(0.25)
    if await checkbox.count() == 0:
        # Some views expose the option through its associated label.
        label = re.compile(r"^(?:" + "|".join(map(re.escape, aliases)) + r")(?:\s*\([\d,]+\))?$")
        checkbox = page.get_by_role("checkbox", name=label)
        for _ in range(12):
            if await checkbox.count() >= 1:
                break
            await asyncio.sleep(0.25)
    matches = await checkbox.count()
    if matches == 0:
        return {"status": "source_filter_unavailable", "label": category,
                "diagnostics": await _source_filter_diagnostics(page)}
    if matches > 1:
        # 同一分面会同时渲染「CSSCI」与「CSSCI来源期刊」两个 checkbox，
        # 多匹配会让 Locator 进入 strict mode 而点不动；优先精确 title，其次取第一个。
        exact = page.locator(f'input[type=checkbox][title="{category}"]')
        checkbox = exact if await exact.count() == 1 else checkbox.first
    if await checkbox.is_checked():
        return {"status": "confirmed", "label": category, "basis": "site_checkbox"}
    before = await _result_signature(page)
    anchor = checkbox.locator("..").locator("a").first
    parent = checkbox.locator("..").first
    click_error = ""
    try:
        if not await checkbox.is_visible():
            # 分组折叠时 input 存在但不可见；先滚动到可视区，再尝试展开分组。
            try:
                await checkbox.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            if not await checkbox.is_visible():
                await _expand_source_group(page, force=True)
                await asyncio.sleep(0.3)
        # 依次尝试：可见的 <a>、可见的父元素、可见的 input、最后 DOM click。
        for locator, action in ((anchor, "click"), (parent, "click"), (checkbox, "check")):
            try:
                if not await locator.count() or not await locator.is_visible():
                    continue
                if action == "check":
                    await checkbox.check(timeout=4000)
                else:
                    await locator.click(timeout=4000)
                break
            except Exception as error:  # noqa: BLE001
                click_error = f"{type(error).__name__}: {error}"[:140]
        else:
            # CNKI 的分面项是自定义样式的隐藏 input，DOM click 也能触发 change。
            await checkbox.evaluate("el => el.click()")
    except Exception as error:  # noqa: BLE001
        click_error = click_error or f"{type(error).__name__}: {error}"[:140]
    checked_after_click = None
    after = before
    for _ in range(24):
        if await _detect_captcha(page):
            break
        if checked_after_click is None:
            try:
                checked_after_click = bool(await checkbox.count()) and await checkbox.is_checked()
            except Exception:
                checked_after_click = None
        after = await _result_signature(page)
        # 站点应用分组后会重建侧栏，原 checkbox 节点可能被替换掉；
        # 因此以「结果总数或首屏条目发生变化」作为唯一可信证据。
        if after != before and (after[1] or after[0] == 0):
            return {"status": "confirmed", "label": category,
                    "basis": "site_checkbox_and_results_refresh"}
        await asyncio.sleep(0.25)
    return {"status": "source_filter_unconfirmed", "label": category,
            "checked_after_click": checked_after_click,
            "click_error": click_error,
            "before_total": (before[0], len(before[1])),
            "after_total": (after[0], len(after[1])),
            "diagnostics": await _source_filter_diagnostics(page)}

# 检索框 / 检索按钮选择器
_INPUT_SELECTORS = ["input#txt_search", "input.search-input", "input[name='kw']"]
_BUTTON_SELECTORS = ["input.search-btn", ".search-btn", "button.search-btn"]

# 结果页有结果时的标志选择器
_RESULT_MARKERS = [
    ".result-table-list",
    "#gridTable",
    ".brief-list",
]

# 结果页"零结果"的文字标志（命中=到达结果页但无文献，≠ 加载失败）。
# CNKI 检索无命中时正文极短并出现"抱歉"等字样，无 .result-table-list 容器。
_NO_RESULT_TEXTS = ["抱歉", "没有找到", "未检索到", "检索结果为空", "未找到", "共找到 0"]

# 结果行选择器（按优先级）
_ROW_SELECTORS = [
    ".result-table-list tbody tr",
    "#gridTable tbody tr",
    "table.result-table-list tr",
]

# 字段选择器（已在 2026 实测确认）
_FIELD_SELECTORS: Dict[str, List[str]] = {
    "title":     ["td.name a", "a.fz14", ".name a"],
    "year":      ["td.date", ".date"],
    "journal":   ["td.source", ".source"],
    "authors":   ["td.author", ".author"],
    "citations": ["td.quote", ".quote", "td.cited", ".cited"],
}

# 数据库标签页（按 db_code 限定文献类型）
_DB_TAB_TEXT = {
    "CJFD": "学术期刊",
    "CDFD": "博士",
    "CMFD": "硕士",
    "CPFD": "会议",
}

# 排序按钮选择器
_SORT_SELECTORS: Dict[str, List[str]] = {
    "citations": [
        "#orderList li#CF",
        "a:has-text('被引量')",
        "a:has-text('被引')",
        "li a:has-text('被引')",
        ".sort-list a:has-text('被引')",
    ],
    "time": [
        "#orderList li#PT",
        "a:has-text('发表时间')",
        "li a:has-text('发表时间')",
        ".sort-list a:has-text('时间')",
        "a:has-text('时间')",
    ],
}


async def _fill_and_search(page, query: str) -> str:
    """在检索框输入关键词并提交。

    返回三态字符串：
      "ok"        到达结果页且有结果容器
      "no_result" 到达结果页但零命中（出现"抱歉/没有找到"等，无结果容器）
      "fail"      未能填表/提交/到达结果页（疑似登录失效或 DOM 变更）
    """
    # 填检索框
    filled_input = None
    for sel in _INPUT_SELECTORS:
        try:
            field = page.locator(sel).filter(visible=True).first
            if await field.count():
                await field.fill(query)
                filled_input = field
                break
        except Exception:
            pass
    if filled_input is None:
        return "fail"

    # 点检索按钮（失败则回车兜底）
    clicked = False
    for sel in _BUTTON_SELECTORS:
        if await _detect_captcha(page):
            return "verification_required"
        try:
            button = page.locator(sel).filter(visible=True).first
            if await button.count() > 0:
                await button.click(timeout=4000)
                clicked = True
                break
        except Exception:
            pass
    if not clicked:
        if await _detect_captcha(page):
            return "verification_required"
        try:
            await filled_input.press("Enter")
        except Exception:
            return "fail"

    # 等结果容器或零命中出现
    markers_loc = page.locator(", ".join(_RESULT_MARKERS)).filter(visible=True)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 8.0
    while True:
        if await _detect_captcha(page):
            return "verification_required"
        try:
            if await markers_loc.count() > 0:
                return "ok"
        except Exception:
            pass
        try:
            body = await page.evaluate("document.body.innerText")
        except Exception:
            body = ""
        on_result_page = "/search" in (page.url or "")
        if on_result_page and any(t in body for t in _NO_RESULT_TEXTS):
            return "no_result"
        if loop.time() >= deadline:
            break
        await asyncio.sleep(0.2)
    return "fail"


async def _selected(locator) -> bool:
    return await locator.evaluate("""e => [e,e.parentElement,e.closest('li')].some(n => n && (
        ['true','page'].includes(n.getAttribute('aria-current')) ||
        n.getAttribute('aria-selected') === 'true' ||
        /(?:^|\\s)(?:active|current|selected|cur|on)(?:\\s|$)/i.test(n.className || '')
    ))""")


async def _restrict_to_db(page, db: str) -> bool:
    label = _DB_TAB_TEXT.get(db)
    if not label:
        return False
    codes = {"CJFD": "JOURNAL", "CPFD": "CONFERENCE"}
    tab = (page.locator(f'a[name="classify"][resource="{codes[db]}"]:visible') if db in codes
           else page.get_by_text(label, exact=True).filter(visible=True))
    if not await tab.count():
        tab = page.get_by_text(label, exact=True).filter(visible=True)
    if await tab.count() != 1:
        return False
    try:
        if not await _selected(tab):
            before = await _result_signature(page)
            await tab.click(timeout=3500)
            for _ in range(12):
                if await _selected(tab):
                    break
                await asyncio.sleep(0.25)
            if await _selected(tab):
                await _wait_results_refresh(page, before, timeout=1.5)
        return await _selected(tab)
    except Exception:
        return False


async def _professional_search(page, query: str) -> str:
    tab = page.get_by_text("专业检索", exact=True).filter(visible=True)
    try:
        if await tab.count() == 1:
            await tab.click(timeout=4000)
        box = page.locator("textarea.majorSearch:visible")
        await box.first.wait_for(timeout=4500)
        if await box.count() != 1:
            return "search_mode_unavailable"
        await box.fill(query)
        submit = page.locator("input.btn-search:visible")
        if await submit.count() != 1:
            return "search_mode_unavailable"
        await submit.click(timeout=4000)
        for _ in range(24):
            if await _detect_captcha(page):
                return "verification_required"
            if await page.locator(", ".join(_RESULT_MARKERS)).filter(visible=True).count():
                return "ok"
            body = await page.locator("body").inner_text()
            if any(marker in body for marker in _NO_RESULT_TEXTS) and "结果中检索" in body:
                return "no_result"
            await asyncio.sleep(0.35)
    except Exception:
        return "verification_required" if await _detect_captcha(page) else "search_mode_unavailable"
    return "search_mode_unavailable"


async def _has_search_form(page, search_mode: str) -> bool:
    try:
        if search_mode == "professional":
            return bool(await page.locator("textarea.majorSearch:visible").count()
                        or await page.get_by_text("专业检索", exact=True).filter(visible=True).count())
        for sel in _INPUT_SELECTORS:
            if await page.locator(sel).filter(visible=True).count():
                return True
    except Exception:
        return False
    return False


async def _try_navigate_search(page, query: str, year_start: int, year_end: int, db: str, search_mode: str = 'basic') -> str:
    """打开检索首页并提交检索。

    返回 _fill_and_search 的三态："ok" / "no_result" / "fail"。
    """
    target_url = _SEARCH_HOME + ("AdvSearch" if search_mode == "professional" else "")
    if page.url == "about:blank":
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=25_000)
            await page.wait_for_timeout(1500)
        except BrowserError:
            return "verification_required" if not page.is_closed() and await pause_if_active(page) else "fail"

    if await pause_if_active(page):
        return "verification_required"
    markers = page.locator(", ".join(_RESULT_MARKERS)).filter(visible=True).first
    if not await markers.is_visible():
        # A reused tab after verification may have redirected away from the expected search form.
        if page.url != "about:blank" and not await _has_search_form(page, search_mode):
            try:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=25_000)
                await page.wait_for_timeout(1500)
            except BrowserError:
                return "verification_required" if not page.is_closed() and await pause_if_active(page) else "fail"
            if await pause_if_active(page):
                return "verification_required"
        if not await markers.is_visible():
            status = await (_professional_search(page, query) if search_mode == "professional"
                            else _fill_and_search(page, query))
            if status == "verification_required":
                if await pause_if_active(page):
                    return status
                status = "ok"
            if await pause_if_active(page):
                return "verification_required"
            if status != "ok":
                return status

    # 限定文献类型（期刊/学位论文）
    selected = await _restrict_to_db(page, db)
    if await pause_if_active(page):
        return "verification_required"
    return "ok" if selected else "row_type_required"


async def _descending_sort(locator) -> bool:
    if not await _selected(locator):
        return False
    identifier = await locator.get_attribute("id")
    if identifier in {"CF", "PT"}:
        return "DESC" in (await locator.get_attribute("class") or "").split()
    return True


async def _click_sort(page, sort_by: str) -> bool:
    """点击排序按钮（'citations' 或 'time'），等待结果重新加载。返回是否成功点击。"""
    for sel in _SORT_SELECTORS.get(sort_by, []):
        if await _detect_captcha(page):
            break
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible(timeout=2000):
                if await _descending_sort(loc):
                    return True
                before = await _result_signature(page)
                await loc.click(timeout=3500)
                for _ in range(12):
                    if await _detect_captcha(page):
                        return False
                    if await _descending_sort(loc):
                        await _wait_results_refresh(page, before, timeout=2.0)
                        return True
                    await asyncio.sleep(0.25)
        except Exception:
            pass
    return False


async def _extract_rows(page, max_count: int) -> List[Dict]:
    """从当前结果页提取论文列表（含引用量）。"""

    async def first_text(row, selectors: List[str]) -> str:
        for sel in selectors:
            try:
                el = await row.query_selector(sel)
                if el:
                    text = (await el.text_content() or "").strip()
                    if text:
                        return text
            except Exception:
                pass
        return ""

    papers = []

    for row_sel in _ROW_SELECTORS:
        rows = await page.query_selector_all(row_sel)
        if not rows:
            continue

        for row in rows:
            if len(papers) >= max_count:
                break
            try:
                # 标题（必须有）
                title_el = None
                for sel in _FIELD_SELECTORS["title"]:
                    title_el = await row.query_selector(sel)
                    if title_el:
                        break
                if not title_el:
                    continue

                title = (await title_el.text_content() or "").strip()
                if not title or len(title) < 4:
                    continue

                href  = (await title_el.get_attribute("href") or "").strip()
                year      = await first_text(row, _FIELD_SELECTORS["year"])
                journal   = await first_text(row, _FIELD_SELECTORS["journal"])
                authors   = await first_text(row, _FIELD_SELECTORS["authors"])
                cite_text = await first_text(row, _FIELD_SELECTORS["citations"])

                publication_date = year
                raw_doc_type = await first_text(row, ["td.data"])
                m = re.search(r"\d{4}", year)
                year = m.group() if m else ""

                # 引用量：提取数字
                cm = re.search(r"\d[\d,]*", cite_text)
                citations = int(cm.group().replace(",", "")) if cm else None

                papers.append({
                    "title":     title,
                    "href":      href,
                    "year":      year,
                    "publication_date": publication_date or None,
                    "site_document_type": raw_doc_type or None,
                    "journal":   journal,
                    "authors":   authors,
                    "citations": citations,
                    "url":       href if href.startswith("http") else f"https://kns.cnki.net{href}",
                })
            except Exception:
                pass

        if papers:
            break  # 第一个有效选择器命中后停止

    return papers


def _filter_by_year(papers: List[Dict], year_start: int, year_end: int, max_n: int) -> List[Dict]:
    """只保留能确认位于指定年份范围内的记录。"""
    filtered = []
    for p in papers:
        y = p.get("year", "")
        if not y.isdigit() or not (year_start <= int(y) <= year_end):
            continue
        filtered.append(p)
    return filtered[:max_n]


def _matching_type(paper, db_code, site_selected):
    label = paper.get("site_document_type")
    if not label:
        return site_selected
    terms = {"CJFD": ("期刊",), "CPFD": ("会议",), "CDFD": ("博士",), "CMFD": ("硕士",)}
    return any(term in label for term in terms.get(db_code, ()))


def _dedup_by_title(lists: List[List[Dict]]) -> List[Dict]:
    """将多个论文列表合并去重（按标题归一化后判断）。"""
    seen = set()
    result = []
    for papers in lists:
        for p in papers:
            key = re.sub(r"\s+", "", p.get("title", "")).lower()
            if key and key not in seen:
                seen.add(key)
                result.append(p)
    return result


# 仅在等待人工验证时保留页面。恢复时必须匹配原查询与浏览器会话。
_pending_pages = {}

async def _search_page(ctx, key):
    page = _pending_pages.pop(key, None)
    if page is not None and not page.is_closed() and page.context is ctx:
        return page
    return await background_page(ctx)


@guard_operation
async def search_papers(
    query: str,
    year_start: int = 2018,
    year_end: int = 2026,
    max_results: int = 6,
    db_code: str = "CJFD",
    source_index: Optional[str] = None,
    captcha_wait: int = DEFAULT_WAIT,
    search_mode: Literal['basic', 'professional'] = 'basic',
    sort_by: Literal['relevance', 'time', 'citations'] = 'relevance',
    max_pages: int = 4,
) -> Dict:
    """
    搜索 CNKI 期刊论文（按相关度）。

    Args:
        query:       检索词（主题检索，支持空格分隔多词）
        year_start:  起始年份
        year_end:    结束年份
        max_results: 最多返回论文数
        db_code:     数据库代码（CJFD=期刊, CDFD=博士论文, CMFD=硕士论文）

    Returns:
        {
          "success": bool,
          "query": str,
          "count": int,
          "papers": [{"title", "authors", "year", "journal", "citations", "url", "href"}, ...]
          "message": str
        }
    """
    if not query.strip() or year_start > year_end or not 1 <= max_results <= 250 or not 1 <= max_pages <= 10:
        raise ValueError("Invalid query, year range, result limit or page limit")
    if source_index:
        source_index = source_index.strip().upper()
        if source_index not in SOURCE_CATEGORIES:
            raise ValueError("Unsupported CNKI source category: " + source_index)
    # 专业检索结果页没有来源类别分面；只由 SU 子句组成的检索式降级为基础检索，
    # 这样 source_index 才能真正生效（否则只会白等超时）。
    original_query = None
    search_mode_fallback = None
    if search_mode == "professional" and source_index:
        basic_query = _basic_query_from_professional(query)
        if basic_query:
            original_query = query
            query = basic_query
            search_mode = "basic"
            search_mode_fallback = "professional_source_filter"
    ctx = await get_context()
    key = (query, year_start, year_end, db_code, source_index, search_mode, sort_by)
    page = await _search_page(ctx, key)
    status = None
    traffic = {}

    def observe_response(response):
        if (urlsplit(response.url).hostname == "kns.cnki.net"
                and response.request.resource_type in {"document", "fetch", "xhr"}
                and response.status in {401, 403, 429}):
            traffic["status"] = response.status
            traffic["retry_after"] = response.headers.get("retry-after")

    page.on("response", observe_response)
    try:
        status = await _try_navigate_search(page, query, year_start, year_end, db_code, search_mode)

        if status in {"fail", "search_mode_unavailable", "row_type_required"}:
            if traffic.get("status") == 429:
                status = "rate_limited"
            elif traffic.get("status") == 401:
                status = "login_required"
            elif traffic.get("status") == 403:
                status = "access_denied"
        if status == "no_result":
            # 检索成功执行，但 CNKI 零命中（查新中这是高新颖性信号）
            return {
                "success": True,
                "status": "zero_hits",
                "search_mode": search_mode,
                "search_mode_fallback": search_mode_fallback,
                "original_query": original_query,
                "query": query,
                "count": 0,
                "site_total": 0,
                "pages_read": 0,
                "rows_read": 0,
                "candidates_read": 0,
                "eligible_count": 0,
                "papers": [],
                "message": f"检索成功，CNKI 无匹配文献（零命中），年份 {year_start}-{year_end}。",
            }

        if status not in {"ok", "row_type_required"}:
            return {
                "success": False,
                "status": status,
                "search_mode": search_mode,
                "search_mode_fallback": search_mode_fallback,
                "original_query": original_query,
                "query": query,
                "count": 0,
                "papers": [],
                "verification_required": status == "verification_required",
                "retry_after": traffic.get("retry_after") if status == "rate_limited" else None,
                "message": {
                    "verification_required": "知网访问已暂停，明确恢复后可重试此检索。",
                    "document_type_unconfirmed": "未能确认知网文献类型筛选，结果暂不纳入。",
                    "search_mode_unavailable": "未能确认专业检索入口或提交结果。",
                    "rate_limited": "知网暂时限制检索频率。",
                    "login_required": "知网要求机构登录。",
                    "access_denied": "知网拒绝访问当前入口。",
                }.get(status, "未能到达可识别的知网结果页。"),
            }

        confirmed_site_type = status == "ok"
        source_filter = None
        if source_index:
            source_filter = await _apply_source_category(page, source_index)
            if source_filter["status"] == "verification_required" or await pause_if_active(page):
                status = "verification_required"
                return {**verification_result(), "query": query, "search_mode": search_mode}
            if source_filter["status"] != "confirmed":
                return {"success": False, "status": source_filter["status"], "papers": [],
                        "source_index": source_index, "source_filter": source_filter}
            filtered_total, filtered_rows = await _result_signature(page)
            if filtered_total == 0 and not filtered_rows:
                return {"success": True, "status": "zero_hits", "query": query, "papers": [],
                        "source_index": source_index, "source_filter": source_filter,
                        "site_total": 0, "count": 0, "candidates_read": 0, "eligible_count": 0}
        if sort_by == "relevance":
            relevance = page.locator("#orderList li#FFD:visible")
            site_sort = bool(await relevance.count()) and await _selected(relevance)
            if not site_sort and await relevance.count():
                before = await _result_signature(page)
                await relevance.click(timeout=3500)
                for _ in range(12):
                    if await _detect_captcha(page):
                        break
                    if await _selected(relevance):
                        site_sort = True
                        await _wait_results_refresh(page, before, timeout=1.5)
                        break
                    await asyncio.sleep(0.25)
        else:
            site_sort = await _click_sort(page, sort_by)
        if await pause_if_active(page):
            status = "verification_required"
            return {**verification_result(), "query": query, "search_mode": search_mode}
        total_text = await page.locator("body").inner_text()
        total = re.search(r"共找到\s*([\d,]+)\s*条结果", total_text)
        total = int(total[1].replace(",", "")) if total else None
        raw = []
        pages_read = 0
        for _ in range(max_pages):
            batch = await _extract_rows(page, max_results * 4)
            if not batch or (raw and batch[0]["url"] == raw[-1][0]["url"]):
                break
            raw.append(batch)
            pages_read += 1
            if site_sort and len(_filter_by_year(
                    [paper for paper in _dedup_by_title(raw) if _matching_type(paper, db_code, confirmed_site_type)],
                    year_start, year_end, max_results)) >= max_results:
                break
            next_page = page.locator("#PageNext:visible")
            if not await next_page.count():
                next_page = page.get_by_text("下一页", exact=True).filter(visible=True)
            if pages_read == max_pages or await next_page.count() != 1 or not await next_page.is_enabled():
                break
            first = batch[0]["title"]
            await next_page.click(timeout=4000)
            for _ in range(20):
                if await pause_if_active(page):
                    status = "verification_required"
                    break
                check = await _extract_rows(page, 1)
                if check and check[0]["title"] != first:
                    break
                await asyncio.sleep(0.25)
            if status == "verification_required":
                break
        candidates = _dedup_by_title(raw)
        typed = [paper for paper in candidates if _matching_type(paper, db_code, confirmed_site_type)]
        papers = _filter_by_year(typed, year_start, year_end, len(typed))
        observed = observed_order(candidates, sort_by)
        eligible_count = len(papers)
        if status != "verification_required":
            status = "ok" if typed or confirmed_site_type else "document_type_unconfirmed"
        sort_usable = site_sort and observed["status"] != "contradicted"
        if not sort_usable and sort_by == "citations":
            papers.sort(key=lambda p: p["citations"] if p["citations"] is not None else -1, reverse=True)
        if not sort_usable and sort_by == "time":
            papers.sort(key=lambda p: p["year"], reverse=True)
        for paper in papers:
            paper["document_type"] = db_code
            if source_filter:
                paper["source_category"] = source_filter["label"]
                paper["source_category_evidence"] = source_filter["basis"]
        papers = papers[:max_results]
        return {
            "success": status == "ok",
            "status": status,
            "verification_required": status == "verification_required",
            "query": query,
            "original_query": original_query,
            "search_mode": search_mode,
            "search_mode_fallback": search_mode_fallback,
            "source_index": source_index,
            "source_filter": source_filter,
            "document_type_confirmed": db_code if (typed or confirmed_site_type) else None,
            "document_type_evidence": "site_facet" if confirmed_site_type else "result_row",
            "site_total": total,
            "sort_requested": sort_by,
            "sort_control_confirmed": site_sort,
            "sort_observed": observed,
            "sort_applied": "site" if sort_usable else (
                "unconfirmed" if sort_by == "relevance" else "captured_candidates_only"
            ),
            "pages_read": pages_read,
            "rows_read": sum(map(len, raw)),
            "candidates_read": len(candidates),
            "eligible_count": eligible_count,
            "excluded_by_type": len(candidates) - len(typed),
            "excluded_by_year": len(typed) - eligible_count,
            "count": len(papers),
            "papers": papers,
        }
    except BrowserError:
        if not page.is_closed() and await _detect_captcha(page):
            if await pause_if_active(page):
                status = "verification_required"
                return {**verification_result(), "query": query, "search_mode": search_mode}
            status = None
        raise
    finally:
        try:
            page.remove_listener("response", observe_response)
        except Exception:
            pass
        if status == "verification_required":
            _pending_pages[key] = page
        elif not page.is_closed():
            try:
                await page.close()
            except Exception:
                pass


@guard_operation
async def search_multi_sort(
    query: str,
    year_start: int = 2018,
    year_end: int = 2026,
    top_n_by_time: int = 50,
    top_n_by_citations: int = 50,
    db_code: str = "CJFD",
    captcha_wait: int = DEFAULT_WAIT,
) -> Dict:
    """
    搜索 CNKI 论文，分别按发表时间和引用量排序取前 N 篇，合并去重后返回。

    Args:
        query:              检索词
        year_start:         起始年份
        year_end:           结束年份
        top_n_by_time:      按发表时间取前 N 篇（0 = 禁用此排序）
        top_n_by_citations: 按引用量取前 N 篇（0 = 禁用此排序）
        db_code:            数据库代码

    Returns:
        {
          "success": bool,
          "papers": [...],            # 合并去重后列表
          "by_time_count": int,
          "by_citations_count": int,
          "total_after_dedup": int,
          "sort_used": {"time": bool, "citations": bool},  # 是否成功使用 CNKI 排序
          "message": str,
        }
    """
    ctx = await get_context()
    key = (query, year_start, year_end, db_code)
    page = await _search_page(ctx, key)
    status = None
    try:
        status = await _try_navigate_search(page, query, year_start, year_end, db_code)
        if status == "no_result":
            return {
                "success": True,
                "papers": [],
                "by_time_count": 0,
                "by_citations_count": 0,
                "total_after_dedup": 0,
                "sort_used": {"time": False, "citations": False},
                "message": "检索成功，CNKI 无匹配文献（零命中）。",
            }
        if status not in {"ok", "row_type_required"}:
            return {
                "success": False,
                "papers": [],
                "by_time_count": 0,
                "by_citations_count": 0,
                "total_after_dedup": 0,
                "sort_used": {"time": False, "citations": False},
                "verification_required": status == "verification_required",
                "message": "知网访问已暂停，明确恢复后可重试此检索。" if status == "verification_required" else (
                    "未能到达搜索结果页。可能原因：\n"
                    "1. 未登录 CNKI —— 请先调用 cnki_open_login_page 完成登录\n"
                    "2. 网络不通 —— 请确认校园网 VPN 已连接\n"
                    "3. CNKI URL 格式已变更"
                ),
            }

        confirmed_site_type = status == "ok"
        by_citations: List[Dict] = []
        by_time:      List[Dict] = []
        sort_used = {"time": False, "citations": False}

        # ── 按引用量排序 ──────────────────────────────────────────
        if top_n_by_citations > 0:
            clicked = await _click_sort(page, "citations")
            if await pause_if_active(page):
                status = "verification_required"
                return verification_result()
            sort_used["citations"] = clicked
            raw = await _extract_rows(page, top_n_by_citations * 3)
            raw = [p for p in raw if _matching_type(p, db_code, confirmed_site_type)]
            filtered = _filter_by_year(raw, year_start, year_end, len(raw))
            if not clicked:
                # 客户端兜底排序：按 citations 字段降序
                filtered = sorted(filtered, key=lambda p: (p.get("citations") if p.get("citations") is not None else -1), reverse=True)
            by_citations = filtered[:top_n_by_citations]

        # ── 按发表时间排序 ────────────────────────────────────────
        if top_n_by_time > 0:
            clicked = await _click_sort(page, "time")
            if await pause_if_active(page):
                status = "verification_required"
                return verification_result()
            sort_used["time"] = clicked
            raw = await _extract_rows(page, top_n_by_time * 3)
            raw = [p for p in raw if _matching_type(p, db_code, confirmed_site_type)]
            filtered = _filter_by_year(raw, year_start, year_end, len(raw))
            if not clicked:
                # 客户端兜底排序：按年份降序
                filtered = sorted(
                    filtered,
                    key=lambda p: int(p.get("year") or "0"),
                    reverse=True,
                )
            by_time = filtered[:top_n_by_time]

        # ── 两项均未请求时，按相关度取前 50 ──────────────────────
        if top_n_by_citations == 0 and top_n_by_time == 0:
            raw = await _extract_rows(page, 150)
            raw = [p for p in raw if _matching_type(p, db_code, confirmed_site_type)]
            by_time = _filter_by_year(raw, year_start, year_end, 50)

        # ── 合并去重 ──────────────────────────────────────────────
        papers = _dedup_by_title([by_citations, by_time])

        parts = []
        if top_n_by_citations > 0:
            parts.append(f"被引排序 {len(by_citations)} 篇" if sort_used["citations"] else f"当前页按被引重排 {len(by_citations)} 篇")
        if top_n_by_time > 0:
            parts.append(f"时间排序 {len(by_time)} 篇" if sort_used["time"] else f"当前页按年份重排 {len(by_time)} 篇")

        return {
            "success": True,
            "papers": papers,
            "by_time_count": len(by_time),
            "by_citations_count": len(by_citations),
            "total_after_dedup": len(papers),
            "sort_used": sort_used,
            "message": (
                f"搜索成功：{'、'.join(parts) if parts else '相关度前50篇'}，"
                f"合并去重后共 {len(papers)} 篇"
            ),
        }
    except BrowserError:
        if not page.is_closed() and await _detect_captcha(page):
            if await pause_if_active(page):
                status = "verification_required"
                return verification_result()
            status = None
        raise
    finally:
        if status == "verification_required":
            _pending_pages[key] = page
        elif not page.is_closed():
            try:
                await page.close()
            except Exception:
                pass
