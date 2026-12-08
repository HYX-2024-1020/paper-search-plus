"""Search WoS Core Collection using a dedicated Playwright browser profile."""
from wos_delivery import deliver
from cnki.foreground import background_args, bring_to_front, current_desktop_name, is_interactive_desktop, minimize_window
from cnki.quality import observed_order
import asyncio
import httpx
from contextlib import asynccontextmanager
import json
import os
import re
import sys
from pathlib import Path
from typing import Literal
from weakref import WeakSet
from pydantic import BaseModel
from playwright.async_api import expect
from urllib.parse import quote, urlencode, urlsplit

from playwright.async_api import async_playwright, Error as BrowserError, TimeoutError as BrowserTimeout

HOME = "https://www.webofscience.com/wos/woscc"
SEARCH_URL = HOME + "/basic-search"
WOS_HOST = urlsplit(HOME).hostname
CLARIVATE_LOGIN_HOST = "access.clarivate.com"

# 站点壳层的标题文本，绝不能当论文题名写入文件名或 RIS。
_SHELL_TITLES = {
    "wos top header", "web of science", "web of science core collection",
    "search results", "full record", "record", "sign in", "access clarivate",
}


def usable_title(value: str | None) -> str | None:
    """过滤站点壳层标题，返回可当作论文题名的字符串。"""
    if not value:
        return None
    title = re.sub(r"\s+", " ", str(value)).strip(" .;|")
    if not title or title.casefold() in _SHELL_TITLES:
        return None
    return title
LOGIN_URL = os.environ.get("WOS_LOGIN_URL")
STATE_ROOT = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME")
                  or Path.home() / ".local" / "state")
PROFILE = Path(os.environ.get("WOS_PROFILE_DIR") or STATE_ROOT / "paper-search-plus" / "wos-profile").expanduser()
BROWSER_CHANNEL = os.environ.get("WOS_BROWSER_CHANNEL") or None
IDLE_CLOSE_SECONDS = float(os.environ.get("WOS_IDLE_CLOSE_SECONDS", "20"))


_session_lock = asyncio.Lock()
_pending_session = None
_idle_session = None
_idle_close_task = None
_handled_pages: WeakSet = WeakSet()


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


class ProfileInUseError(RuntimeError):
    """Raised when the dedicated Chromium profile directory is locked by another process."""


async def _context_alive(context) -> bool:
    try:
        browser = context.browser
        if browser is not None and not browser.is_connected():
            return False
        await context.cookies("https://context-check.invalid/")
        return True
    except Exception:
        return False


def _cancel_idle_close() -> None:
    global _idle_close_task
    task = _idle_close_task
    _idle_close_task = None
    if task is not None and not task.done():
        task.cancel()


async def _close_pair(pair) -> None:
    if not pair:
        return
    engine, context = pair
    try:
        if context is not None:
            await context.close()
    except Exception:
        pass
    finally:
        try:
            if engine is not None:
                await engine.stop()
        except Exception:
            pass


async def close_wos_session() -> None:
    """Close any cached idle or pending WoS browser session and release the profile lock."""
    global _pending_session, _idle_session
    _cancel_idle_close()
    async with _session_lock:
        pending, idle = _pending_session, _idle_session
        _pending_session = None
        _idle_session = None
        await _close_pair(pending)
        if idle is not pending:
            await _close_pair(idle)


def _schedule_idle_close() -> None:
    global _idle_close_task
    _cancel_idle_close()
    if IDLE_CLOSE_SECONDS <= 0:
        return

    async def _close_when_idle():
        global _idle_session, _idle_close_task
        try:
            await asyncio.sleep(IDLE_CLOSE_SECONDS)
            if _session_lock.locked():
                return
            async with _session_lock:
                pair = _idle_session
                _idle_session = None
                await _close_pair(pair)
        except asyncio.CancelledError:
            return
        finally:
            if _idle_close_task is asyncio.current_task():
                _idle_close_task = None

    _idle_close_task = asyncio.create_task(_close_when_idle())


@asynccontextmanager
async def _browser_session():
    global _pending_session, _idle_session
    _cancel_idle_close()
    async with _session_lock:
        resuming = False
        reused = False
        engine = context = None
        if _pending_session:
            engine, context = _pending_session
            _pending_session = None
            resuming = bool(context.pages) and await _context_alive(context)
            if not resuming:
                await _close_pair((engine, context))
                engine = context = None
        if context is None and _idle_session:
            engine, context = _idle_session
            _idle_session = None
            if await _context_alive(context):
                reused = True
            else:
                await _close_pair((engine, context))
                engine = context = None
        if context is None:
            engine = await async_playwright().start()
            try:
                context = await engine.chromium.launch_persistent_context(
                    str(PROFILE), channel=BROWSER_CHANNEL, headless=False, chromium_sandbox=True,
                    locale="en-US", accept_downloads=True, args=background_args())
                if context.pages:
                    await minimize_window(context.pages[0])
            except BaseException as exc:
                await _close_pair((engine, context))
                if _is_profile_lock_error(exc):
                    raise ProfileInUseError(
                        "WoS 浏览器配置目录正被另一进程占用，请等待约 20 秒其空闲释放或关闭对应 Edge 窗口后重试。"
                    ) from exc
                raise
        state = {"keep_open": False, "resuming": resuming, "reused": reused}
        had_error = False
        try:
            yield context, state
        except BaseException:
            had_error = True
            raise
        finally:
            if state["keep_open"]:
                _pending_session = (engine, context)
            elif not had_error and IDLE_CLOSE_SECONDS > 0 and await _context_alive(context):
                _idle_session = (engine, context)
                _schedule_idle_close()
            else:
                await _close_pair((engine, context))


class SearchRow(BaseModel):
    field: Literal["TS", "TI", "AB", "AK", "DO", "AU", "SO", "UT"]
    query: str
    operator: Literal["AND", "OR", "NOT"] = "AND"


def response_failure(response):
    if response and response.status == 429:
        return {"status": "rate_limited", "retry_after": response.headers.get("retry-after")}
    if response and response.status == 403:
        return {"status": "access_denied"}
    return None


SORT_OPTIONS = {
    "relevance": ("relevance", "Relevance"),
    "time": ("date-descending", "Date: newest first"),
    "citations": ("times-cited-descending", "Citations: highest first"),
}
SORT_LABELS = {name: meta[1] for name, meta in SORT_OPTIONS.items()}


def parse_wos_authors(raw: str | None) -> list[str]:
    """Parse WoS author strings like 'Forrer, F (Forrer, Felicitas) [1] ; Rubo, M' into clean names."""
    if not raw:
        return []
    cleaned = re.sub(r"^\s*By\s+(?:Are you this author\?\s+)?", "", raw.replace("\xa0", " ")).strip()
    parts = [part.strip() for part in re.split(r"\s*;\s*", cleaned) if part.strip()]
    authors: list[str] = []
    for part in parts:
        match = re.search(r"\(([^()]+)\)", part)
        name = match.group(1).strip() if match else re.sub(r"(?:,\s*)?\[[^\]]*\]", "", part).strip()
        name = re.sub(r"\s+", " ", name).strip(" ,;")
        if name and name not in authors:
            authors.append(name)
    return authors


def _extract_index_codes(labels: list[str]) -> list[str]:
    codes: list[str] = []
    for raw in labels:
        text = " ".join((raw or "").split())
        if not text:
            continue
        paren = re.search(r"\(([^()]+)\)", text)
        if paren:
            code = paren.group(1).strip()
        elif ed := re.search(r"\bin\s+([A-Z0-9&-]+)\s+edition\b", text, re.I):
            code = ed.group(1).upper()
        else:
            code = text
        if code and code not in codes:
            codes.append(code)
    return codes


def _clean_wos_abstract(dom_abstract: str | None, body: str) -> str | None:
    """Return clean abstract text, rejecting heading-only DOM captures like 'Abstract'."""
    if dom_abstract:
        cleaned = re.sub(r"^\s*abstract\s*:?\s*", "", dom_abstract, flags=re.I).strip()
        if cleaned:
            return cleaned
    abstract_match = re.search(
        r"(?ms)^Abstract\s*\n(.+?)(?=\n(?:Keywords|Author Information|Categories(?:\s*/\s*Classification)?|Funding|Citation Network|Document Information|Journal information|See more data fields)\b|\Z)",
        body or "",
    )
    if abstract_match:
        cleaned = re.sub(r"^\s*abstract\s*:?\s*", "", abstract_match[1], flags=re.I).strip()
        if cleaned:
            return cleaned
    return None


def _parse_inline_biblio(body: str) -> dict[str, str | None]:
    """Fallback extractor for WoS full-record lines where Volume/Issue/Page concatenate without spaces."""
    vol = re.search(
        r"(?m)(?<![A-Za-z])Volume\s*[:\t ]*([A-Za-z0-9\-]+?)(?=\s*(?:Issue|Pages?|Article Number|DOI|Published|Early Access|$))",
        body,
    )
    iss = re.search(
        r"(?m)(?<![A-Za-z])Issue\s*[:\t ]*([A-Za-z0-9\-/]+?)(?=\s*(?:Pages?|Article Number|DOI|Published|Early Access|$))",
        body,
    )
    pages = re.search(
        r"(?m)(?<![A-Za-z])Pages?\s*[:\t ]*([A-Za-z0-9]+(?:\s*[-–—]\s*[A-Za-z0-9]+)?)(?=\s*(?:Article Number|DOI|Published|Early Access|$))",
        body,
    )
    art = re.search(
        r"(?m)(?<![A-Za-z])Article Number\s*[:\t ]*([A-Za-z0-9.\-]+?)(?=\s*(?:DOI|Published|Early Access|$))",
        body,
    )
    return {
        "volume": vol.group(1).strip() if vol else None,
        "issue": iss.group(1).strip() if iss else None,
        "pages": re.sub(r"\s+", "", pages.group(1)) if pages else None,
        "article_number": art.group(1).strip() if art else None,
    }


async def _dismiss_overlays(page) -> None:
    """Close any open Angular Material CDK overlay so pagination and clicks are never blocked."""
    try:
        backdrop = page.locator(".cdk-overlay-backdrop-showing")
        menu_items = page.locator('.cdk-overlay-pane [role="menuitem"]')
        if await backdrop.count() or await menu_items.count():
            await page.keyboard.press("Escape")
            try:
                await backdrop.first.wait_for(state="hidden", timeout=1500)
            except (BrowserTimeout, BrowserError):
                pass
    except Exception:
        pass


async def _apply_sort(page, name):
    data_ta, label = SORT_OPTIONS[name]
    button = page.locator("#selectSortOption")
    try:
        if (await button.inner_text(timeout=5000)).strip() != label:
            links = page.locator('h3 a[href*="/full-record/"]')
            before_first = None
            try:
                if await links.count():
                    before_first = await links.first.get_attribute("href")
            except Exception:
                pass
            await button.click(timeout=5000)
            item = page.locator(f'[role="menuitem"][data-ta="{data_ta}"]').first
            if not await item.count():
                item = page.get_by_role("menuitem", name=re.compile(r"^" + re.escape(label) + r"$", re.I)).first
            await item.wait_for(state="visible", timeout=5000)
            try:
                await item.evaluate("el => el.click()")
            except Exception:
                await item.click(timeout=5000)
            await expect(button).to_have_text(label, timeout=10000)
            await _dismiss_overlays(page)
            if before_first:
                try:
                    await page.wait_for_function(
                        """old => {
                            const first = document.querySelector('h3 a[href*="/full-record/"]');
                            return Boolean(first && first.getAttribute('href') !== old);
                        }""",
                        arg=before_first, timeout=3500,
                    )
                except BrowserTimeout:
                    pass
        return "site"
    except (BrowserTimeout, BrowserError, AssertionError):
        await _dismiss_overlays(page)
        return "unconfirmed"


async def _extract_full_record_data(page, record):
    section = page.get_by_role("region", name="Full record section list top")
    await section.wait_for(timeout=20000)
    await page.get_by_text("Citation Network", exact=True).first.wait_for(timeout=15000)

    # 全文链接区是异步渲染的；先等它就位，否则开放获取徽章会被漏读，
    # 导致 open_access 与列表页结果不一致。
    try:
        await page.locator("app-full-record-links").first.wait_for(timeout=6000)
        await asyncio.sleep(0.6)
    except BrowserError:
        pass

    # Expand hidden fields only when Web of Science Index is not already visible in DOM.
    try:
        has_edition = await page.locator('[data-ta^="FullRRPTa-editionWOS."]').count()
        if not has_edition:
            show_more = page.locator('#HiddenSecTa-showMoreDataButton, [data-ta="HiddenSecTa-showMoreDataButton"]').first
            if await show_more.count() and await show_more.is_visible():
                await show_more.click(timeout=3000)
                await asyncio.sleep(0.5)
    except Exception:
        pass

    dom = await page.evaluate("""() => {
        const readOne = sel => {
            const el = document.querySelector(sel);
            return el ? (el.innerText || '').replace(/\\s+/g, ' ').trim() || null : null;
        };
        const readAll = sel => [...document.querySelectorAll(sel)]
            .map(el => (el.innerText || '').replace(/\\s+/g, ' ').trim())
            .filter(Boolean);
        const stdAuthors = readAll('[data-ta^="SumAuthTa-FrAuthStandard-author-"]')
            .map(s => s.replace(/^\\(|\\)$/g, '').trim())
            .filter(Boolean);
        const dispAuthors = readAll('[data-ta^="SumAuthTa-DisplayName-author-"]');
        const editions = readAll('[data-ta^="FullRRPTa-editionWOS."]');
        const jcrEditions = readAll('[data-ta^="Sidenav-0-JCR-edition_"]');
        const docTypes = readAll('[data-ta^="FullRTa-doctype-"]');
        const isAbstractHeading = text => /^abstract\\s*:?$/i.test(text);
        const readAbstract = () => {
            const basic = readAll('[data-ta="FullRTa-abstract-basic"]')
                .filter(t => !isAbstractHeading(t));
            if (basic.length) return basic.join('\\n');
            const candidates = [...document.querySelectorAll('[data-ta="FullRTa-abstract-view"], [data-ta^="FullRTa-abstract"]')]
                .filter(el => {
                    const ta = (el.getAttribute('data-ta') || '').toLowerCase();
                    if (ta.includes('title') || ta.includes('label') || ta.includes('heading') || ta.includes('header')) {
                        return false;
                    }
                    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                    return Boolean(txt) && !isAbstractHeading(txt);
                });
            const top = candidates.filter(el => !candidates.some(other => other !== el && other.contains(el)));
            const texts = top
                .map(el => (el.innerText || '').replace(/\\s+/g, ' ').trim().replace(/^abstract\\s*:?\\s*/i, '').trim())
                .filter(Boolean);
            return texts.length ? [...new Set(texts)].join('\\n') : null;
        };
        const readFirst = selectors => {
            for (const selector of selectors) {
                const value = readOne(selector);
                if (value) return value;
            }
            return null;
        };
        const metaTitle = (() => {
            const meta = document.querySelector('meta[name="citation_title" i]');
            return meta ? (meta.getAttribute('content') || '').trim() || null : null;
        })();
        const oaPattern = /open access|free (?:published|accepted|submitted) article|free full text|free to read/i;
        const oaLinks = [...document.querySelectorAll('app-full-record-links a, app-full-record-links button')]
            .map(el => (el.innerText || '').replace(/\\s+/g, ' ').trim())
            .filter(t => oaPattern.test(t));
        const oaBadges = readAll('[data-ta*="openAccess" i], [data-ta*="openaccess" i], .open-access-label, .openAccess');
        // OUP 等 Gold OA 出版商的徽章不一定落在 app-full-record-links 内，
        // 可能出现在标题下方或右侧栏；按整段文本兜底识别。
        const oaRegions = ['app-full-record-links', 'app-record-header', '.record-header',
                           'app-jcr-sidenav', '.stacked-menu']
            .map(sel => document.querySelector(sel))
            .filter(Boolean)
            .map(el => (el.innerText || '').replace(/\\s+/g, ' ').trim())
            .filter(Boolean);
        const oaRegionLabels = oaRegions
            .flatMap(text => text.match(/(?:Open Access|Free Published Article[^.;]{0,40}|Free Accepted Article[^.;]{0,40}|Free Full Text|Free to Read)/gi) || [])
            .map(t => t.replace(/\\s+/g, ' ').trim());
        const oaMeta = (() => {
            const values = [];
            for (const selector of ['meta[name="citation_oa" i]', 'meta[name="dc.rights" i]',
                                    'meta[name="citation_rights" i]']) {
                const meta = document.querySelector(selector);
                const content = meta ? (meta.getAttribute('content') || '').trim() : '';
                if (content && /open access|creativecommons|cc[- ]by|gold/i.test(content)) {
                    values.push(content.slice(0, 80));
                }
            }
            return values;
        })();
        return {
            title: readFirst(['[data-ta="FullRTa-fullRecordtitle-0"]', 'h1.title', '.title.text--large']),
            title_meta: metaTitle,
            title_document: (document.title || '').replace(/\\s*[|\\-–]\\s*Web of Science.*$/i, '').trim() || null,
            authors_standard: stdAuthors,
            authors_display: dispAuthors,
            journal: readOne('[data-ta="jcrSidenav-0-main-header"], [data-ta="FullRTa-sourceTitle"]'),
            volume: readOne('[data-ta="FullRTa-volume"]'),
            issue: readOne('[data-ta="FullRTa-issue"]'),
            pages: readOne('[data-ta="FullRTa-pageNo"], [data-ta="FullRTa-pages"]'),
            article_number: readOne('[data-ta="FullRTa-articleNumberValue"], [data-ta="FullRTa-articleNumber"]'),
            pubdate: readOne('[data-ta="FullRTa-pubdate"]'),
            doi: (() => {
                const raw = readFirst(['[data-ta="FullRTa-DOI"]', '[data-ta="FullRTa-doi"]', '[data-ta*="DOI" i]']);
                if (raw) return raw;
                const link = document.querySelector('a[href*="doi.org/10."]');
                if (link) return link.getAttribute('href') || link.innerText || null;
                const meta = document.querySelector('meta[name="citation_doi" i], meta[name="dc.identifier" i]');
                return meta ? (meta.getAttribute('content') || '').trim() || null : null;
            })(),
            document_types: docTypes,
            abstract: readAbstract(),
            editions: editions,
            jcr_editions: jcrEditions,
            oa_labels: [...new Set([...oaLinks, ...oaBadges, ...oaRegionLabels, ...oaMeta])],
        };
    }""")

    body = (await page.locator("body").inner_text()).replace("\r", "")

    def field(label):
        match = re.search(r"(?m)^" + label + r"(?:[ \t:]+|\n)([^\n]+)", body)
        return match[1].strip() if match else None

    inline = _parse_inline_biblio(body)
    date = dom.get("pubdate") or field("Published")
    citations = re.search(r"(?m)^In Web of Science Core Collection\s+([\d,]+)\s*Citations?\b", body)
    authors_match = re.search(
        r"(?ms)^By\s+(?:Are you this author\?\s+)?(.+?)\n(?:Edited by|Book Group Author|View Web of Science|Source)\b",
        body,
    )
    raw_authors = authors_match[1].strip().split("\n")[0] if authors_match else None
    authors_list = dom.get("authors_standard") or parse_wos_authors(raw_authors) or dom.get("authors_display") or []
    def _extract_doi(text: str | None) -> str | None:
        if not text:
            return None
        match = re.search(r"(10\.\d{4,9}/[^\s\"'<>]+)", text)
        if not match:
            return None
        return match.group(1).rstrip(".,;:)]>")

    doi_dom = _extract_doi(dom.get("doi"))
    doi_match = re.search(
        r"(?mi)^DOI\s*:?\s*(?:\n\s*)?(?:https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/[^\s,;]+)",
        body,
    )
    doi_val = doi_dom or (_extract_doi(doi_match[1]) if doi_match else None)
    year = re.search(r"\b(?:19|20)\d{2}\b", date or "")
    raw_editions = dom.get("editions") or ([field("Web of Science Index")] if field("Web of Science Index") else [])
    index_codes = _extract_index_codes(raw_editions) or _extract_index_codes(dom.get("jcr_editions") or [])
    doc_type = "; ".join(dict.fromkeys(dom.get("document_types") or [])) or field("Document Type")
    oa_labels = list(dict.fromkeys((record.get("open_access_labels") or []) + (dom.get("oa_labels") or [])))
    # 详情页没有渲染开放获取徽章时，用 DOI 回查 OpenAlex，避免与列表页结论冲突。
    oa_fallback: dict = {}
    if not oa_labels and doi_val:
        oa_fallback = await _open_access_from_openalex(doi_val)
        if oa_fallback.get("is_oa"):
            oa_labels = [f"OpenAlex: {oa_fallback.get('oa_status') or 'open'}"]

    resolved_title = (usable_title(record.get("title"))
                      or usable_title(dom.get("title"))
                      or usable_title(dom.get("title_meta"))
                      or usable_title(dom.get("title_document")))
    record.update({
        "title": resolved_title,
        "authors": "; ".join(authors_list) if authors_list else raw_authors,
        "authors_list": authors_list,
        "publication_date": date or record.get("publication_date"),
        "year": int(year[0]) if year else record.get("year"),
        "year_evidence": "record_published" if year else "result_card",
        "journal": dom.get("journal") or field("Source"),
        "document_type": doc_type,
        "source_index": "; ".join(index_codes) if index_codes else None,
        "source_indexes": index_codes,
        "volume": dom.get("volume") or inline["volume"] or record.get("volume"),
        "issue": dom.get("issue") or inline["issue"] or record.get("issue"),
        "pages": dom.get("pages") or inline["pages"] or record.get("pages"),
        "article_number": dom.get("article_number") or inline["article_number"],
        "doi": doi_val,
        "citations": int(citations[1].replace(",", "")) if citations else record.get("citations"),
        "citation_scope": "WOSCC",
        "abstract": _clean_wos_abstract(dom.get("abstract"), body),
        "open_access": bool(oa_labels) or bool(record.get("open_access")),
        "open_access_labels": oa_labels,
        "oa_status": oa_fallback.get("oa_status") or record.get("oa_status"),
    })


async def _record_metadata(page, record):
    await page.goto(record["url"], wait_until="domcontentloaded", timeout=35000)
    await _extract_full_record_data(page, record)


async def _title_from_openalex(doi: str | None) -> str | None:
    """按 DOI 从 OpenAlex 取题名，作为详情页解析失败时的兜底。"""
    if not doi:
        return None
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=True) as client:
            response = await client.get(
                "https://api.openalex.org/works/https://doi.org/" + quote(doi, safe="/"))
            response.raise_for_status()
            return usable_title((response.json() or {}).get("title"))
    except (httpx.HTTPError, ValueError):
        return None


_OA_STATUS_CACHE: dict[str, dict] = {}


async def _open_access_from_openalex(doi: str | None) -> dict:
    """按 DOI 读取 OpenAlex 的开放获取状态，作为详情页徽章缺失时的兜底证据。

    实测 OUP 的 Gold OA 条目在 WoS 单 UT 详情页不渲染开放获取徽章
    （`app-full-record-links` 为空），但 OpenAlex 明确给出 `oa_status: gold`，
    这里用它补齐 `open_access`，避免同一篇在列表页与详情页给出相反结论。
    """
    if not doi:
        return {}
    key = doi.casefold()
    if key in _OA_STATUS_CACHE:
        return _OA_STATUS_CACHE[key]
    result: dict = {}
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=True) as client:
            response = await client.get(
                "https://api.openalex.org/works/https://doi.org/" + quote(doi, safe="/"))
            response.raise_for_status()
            info = (response.json() or {}).get("open_access") or {}
        if info.get("is_oa"):
            result = {"is_oa": True, "oa_status": info.get("oa_status") or "open",
                      "oa_url": info.get("oa_url")}
    except (httpx.HTTPError, ValueError):
        result = {}
    _OA_STATUS_CACHE[key] = result
    return result


async def wait_for_search_form(page, session, login_wait):
    """Wait for the form or follow a delayed institution redirect on the same tab."""
    loop = asyncio.get_running_loop()
    ready_until = loop.time() + 30
    login_until = None
    routed = False
    requested_form = False
    foreground = False
    primary_form = page.locator("#search-option-0")
    alt_form = page.locator(
        "input[data-ta='search-criteria-input'], app-smart-search, "
        "button[data-ta='search-button'], app-header, header a[href*='/wos/']"
    ).first

    async def _form_visible() -> bool:
        if await primary_form.is_visible():
            return True
        try:
            return bool(await alt_form.is_visible())
        except (BrowserError, TypeError, AttributeError):
            return False

    while True:
        location = urlsplit(page.url)
        if location.hostname != WOS_HOST:
            if location.hostname == CLARIVATE_LOGIN_HOST and LOGIN_URL and not routed:
                routed = True
                response = await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=90000)
                if failure := response_failure(response):
                    return failure
                continue
            if login_until is None:
                if not is_interactive_desktop():
                    desktop = current_desktop_name() or "hidden"
                    return {
                        "status": "institutional_login_pending",
                        "host": location.hostname,
                        "waited_seconds": 0,
                        "interactive_desktop": False,
                        "desktop_name": desktop,
                        "window_foreground_confirmed": False,
                        "message": (
                            f"当前进程运行在非交互隐藏桌面（{desktop}），无法弹出 WoS 机构登录窗口。"
                            "请改用宿主直接注册的 wos-local MCP 工具完成登录。"
                        ),
                    }
                login_until = loop.time() + login_wait
                foreground = await bring_to_front(page)
                print(f"Waiting up to {login_wait}s for WoS sign-in", file=sys.stderr, flush=True)
            if loop.time() >= login_until:
                session["keep_open"] = True
                return {"status": "institutional_login_pending", "host": location.hostname,
                        "waited_seconds": login_wait, "window_foreground_confirmed": foreground}
            ready_until = loop.time() + 30
        elif await _form_visible():
            if login_until is not None or session.get("resuming"):
                await minimize_window(page)
            return None
        elif location.path != "/wos/woscc/basic-search" and not requested_form:
            requested_form = True
            ready_until = loop.time() + 30
            response = await page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=90000)
            if failure := response_failure(response):
                return failure
            continue
        elif loop.time() >= ready_until:
            return {"status": "search_form_unavailable", "host": location.hostname}
        await asyncio.sleep(0.25)


def _index_facet_pattern(source_index: str) -> re.Pattern:
    code = source_index.strip()
    if code.upper() in {"AHCI", "A&HCI"}:
        return re.compile(r"\((?:A&HCI|AHCI)\)", re.I)
    return re.compile(r"\(" + re.escape(code) + r"\)", re.I)


async def wos_search(query: str = "", field: Literal["TS", "TI", "DO", "AU", "SO", "UT"] = "TS",
                     year_start: int | None = None, year_end: int | None = None,
                     max_results: int = 10, login_wait: int = 30,
                     source_index: str | None = None, output_dir: str | None = None,
                     full_text: bool = False, collection_name: str | None = None,
                     rows: list[SearchRow] | None = None,
                     sort_by: Literal["relevance", "time", "citations"] = "relevance",
                     include_details: bool = False,
                     document_types: list[Literal["Article", "Review", "Proceedings Paper"]] | None = None) -> dict:
    """Search WoS Core Collection using one field or an advanced multi-field plan; optionally return full records."""
    if (not query.strip() and not rows) or not 1 <= max_results <= 250 or not 0 <= login_wait <= 600:
        raise ValueError("Supply a query, 1–250 results and 0–600 seconds of login wait")
    if year_start and year_end and year_start > year_end:
        raise ValueError("year_start must precede year_end")
    if (full_text or collection_name) and not output_dir:
        raise ValueError("Choose an output_dir for RIS and PDF files")
    if output_dir and not Path(output_dir).is_absolute():
        raise ValueError("output_dir must be absolute")
    if rows and any(not row.query.strip() for row in rows):
        raise ValueError("Search rows must have a nonempty query")
    single_ut = (
        field == "UT"
        and not rows
        and bool(re.fullmatch(r"WOS:[A-Za-z0-9]+", query.strip(), re.I))
        and not source_index
        and not document_types
        and not year_start
        and not year_end
        and max_results == 1
        and bool(output_dir)
    )
    rows = ([{"rowBoolean": row.operator if i else None, "rowField": row.field,
              "rowText": row.query.strip()} for i, row in enumerate(rows)] if rows else
            [{"rowBoolean": None, "rowField": field, "rowText": query.strip()}])
    if year_start or year_end:
        from datetime import date
        first, last = year_start or 1900, year_end or date.today().year
        rows.append({"rowBoolean": "AND", "rowField": "PY", "rowText": f"{first}-{last}"})
    try:
        async with _browser_session() as (context, session):
            page = context.pages[0] if context.pages else await context.new_page()
            if page not in _handled_pages:
                banner_close = page.locator("#onetrust-banner-sdk .onetrust-close-btn-handler")
                await page.add_locator_handler(banner_close, lambda: banner_close.click())
                _handled_pages.add(page)
            warm_wos = session.get("reused") and urlsplit(page.url).hostname == WOS_HOST
            if not session["resuming"] and not warm_wos:
                response = await page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=90000)
                if failure := response_failure(response):
                    return failure
            if not warm_wos:
                if failure := await wait_for_search_form(page, session, login_wait):
                    return failure

            # Fast path for single-UT delivery: jump straight to the full record URL without summary search round-trip.
            if single_ut:
                accession = query.strip().upper()
                record_url = HOME + "/full-record/" + accession
                response = await page.goto(record_url, wait_until="domcontentloaded", timeout=45000)
                if failure := response_failure(response):
                    return failure
                if urlsplit(page.url).hostname != WOS_HOST:
                    if failure := await wait_for_search_form(page, session, login_wait):
                        return failure
                    response = await page.goto(record_url, wait_until="domcontentloaded", timeout=45000)
                    if failure := response_failure(response):
                        return failure
                try:
                    record = {"title": "", "accession": accession, "url": record_url, "citation_scope": "WOSCC"}
                    await _extract_full_record_data(page, record)
                    if not record.get("title"):
                        # 详情页 DOM 异常时用 DOI 回查开放题名，避免把壳层标题写进文件名。
                        record["title"] = await _title_from_openalex(record.get("doi"))
                    if record.get("title"):
                        try:
                            await deliver(page, record, Path(output_dir), full_text or bool(collection_name), collection_name)
                        except (BrowserTimeout, ValueError, OSError) as error:
                            record["delivery_error"] = type(error).__name__
                        complete = bool(record.get("ris_path"))
                        if full_text or collection_name:
                            complete &= record.get("full_text_status") == "verified"
                        if collection_name:
                            complete &= bool(record.get("archive", {}).get("success"))
                        return {
                            "status": "ok" if complete else "partial",
                            "source_index": None, "database": "WOSCC", "query": rows,
                            "total": 1, "site_total": 1, "site_total_before_index": 1,
                            "candidates_read": 1, "eligible_count": 1, "rejected": [],
                            "sort_requested": sort_by, "sort_applied": "site", "pages_read": 1,
                            "sort_control_confirmed": True,
                            "sort_observed": observed_order([record], sort_by),
                            "papers": [record],
                        }
                except (BrowserTimeout, BrowserError):
                    pass

            params = urlencode({"queryJson": json.dumps(rows), "eventMode": "oneClickSearch"})
            response = await page.goto(HOME + "/general-summary?" + params, wait_until="domcontentloaded")
            if failure := response_failure(response):
                return failure
            if warm_wos and urlsplit(page.url).hostname != WOS_HOST:
                if failure := await wait_for_search_form(page, session, login_wait):
                    return failure
                response = await page.goto(HOME + "/general-summary?" + params, wait_until="domcontentloaded")
                if failure := response_failure(response):
                    return failure
            results = page.get_by_role("heading", name=re.compile(r"[\d,]+ results? from Web of Science Core Collection", re.I))
            empty = page.get_by_text(re.compile(r"^No (?:results|records)(?: found| were found)", re.I))
            try:
                await results.or_(empty).first.wait_for(timeout=60000)
            except BrowserTimeout:
                host = urlsplit(page.url).hostname
                if host != WOS_HOST:
                    session["keep_open"] = True
                    foreground = await bring_to_front(page)
                    return {"status": "institutional_login_pending", "host": host,
                            "window_foreground_confirmed": foreground}
                return {"status": "results_unavailable", "host": host}
            if not await results.count():
                return {"status": "ok", "query": rows, "total": 0, "site_total": 0, "candidates_read": 0,
                        "eligible_count": 0, "pages_read": 1, "papers": []}
            total = int(re.search(r"[\d,]+", await results.first.inner_text())[0].replace(",", ""))
            reject = page.locator("#onetrust-reject-all-handler")
            if await reject.is_visible():
                await reject.click()
            site_total_before_index = total
            if source_index:
                group = page.get_by_role("group", name="Web of Science Index", exact=True)
                option = group.get_by_role("checkbox", name=_index_facet_pattern(source_index))
                if not await option.count():
                    toggle = page.get_by_role("button", name="Web of Science Index", exact=True)
                    if await toggle.count() and await toggle.get_attribute("aria-expanded") != "true":
                        await toggle.click()
                    try:
                        await group.get_by_role("checkbox").first.wait_for(timeout=5000)
                    except BrowserTimeout:
                        pass
                if not await option.count():
                    visible_options = await group.get_by_role("checkbox").evaluate_all("""boxes => boxes.map(box => {
                        const label = box.getAttribute('aria-label')
                            || box.closest('label, mat-checkbox, .refine-item')?.innerText
                            || box.parentElement?.innerText
                            || box.textContent
                            || '';
                        return label.replace(/\\s+/g, ' ').trim();
                    }).filter(Boolean)""")
                    return {"status": "index_unavailable", "requested_index": source_index,
                            "site_total_before_index": total, "query": rows,
                            "visible_index_options": visible_options, "papers": []}
                facet = await option.aria_snapshot()
                expected = re.search(r",\s*([\d,]+)\s*\"", facet)
                old_url = page.url
                await option.click()
                await group.get_by_role("button", name="Refine", exact=True).click()
                await page.wait_for_url(lambda url: url != old_url)
                await results.first.wait_for()
                if expected:
                    await results.filter(has_text=re.compile(r"^" + re.escape(expected[1]) + r" results? ")).wait_for()
                total = int(re.search(r"[\d,]+", await results.first.inner_text())[0].replace(",", ""))
            sort_applied = await _apply_sort(page, sort_by)
            papers = {}
            pages_read = 1
            links = page.locator('h3 a[href*="/full-record/"]')
            while len(papers) < min(max_results, total):
                await links.first.wait_for(timeout=15000)
                before = len(papers)
                for _ in range(60):
                    batch = await links.evaluate_all("""links => links.map(a => {
                        const card = a.closest('app-record');
                        const read = tag => card?.querySelector('[data-ta="' + tag + '"]')?.innerText?.trim() || null;
                        const oa = card ? [...card.querySelectorAll('a, button, span')]
                            .filter(el => el.children.length === 0)
                            .map(el => (el.innerText || '').replace(/\\s+/g, ' ').trim())
                            .filter(t => /open access|free full text|free published|free accepted|free submitted/i.test(t))
                            : [];
                        return [
                            a.innerText, a.href, read('summary-record-pubdate'), card?.innerText || '',
                            read('Summary-vol'), read('Summary-issue'), read('Summary-page-no'),
                            [...new Set(oa)],
                        ];
                    })""")
                    for title, url, date, preview, vol, issue, page_no, oa_labels in batch:
                        accession = urlsplit(url).path.rsplit("/", 1)[-1]
                        year = re.search(r"\b(?:19|20)\d{2}\b", date or "")
                        cites = re.search(r"(?m)^([\d,]+)\s+Citations?\s*$", preview)
                        clean_issue = issue.strip("() ") if issue else None
                        clean_pages = re.sub(r"^[,\s]*pp?\.?\s*", "", page_no).strip() if page_no else None
                        papers.setdefault(accession, {
                            "title": title.strip(), "accession": accession,
                            "url": HOME + "/full-record/" + accession,
                            "publication_date": date,
                            "year": int(year[0]) if year else None,
                            "citations": int(cites[1].replace(",", "")) if cites else None,
                            "citation_scope": "WOSCC",
                            "volume": vol or None,
                            "issue": clean_issue or None,
                            "pages": clean_pages or None,
                            "open_access": bool(oa_labels),
                            "open_access_labels": oa_labels or [],
                        })
                        if len(papers) >= min(max_results, total):
                            break
                    if not batch or len(papers) >= min(max_results, total):
                        break
                    old_last = batch[-1][1]
                    old_count = len(batch)
                    # WoS lazily hydrates <app-record> cards as they enter the viewport.
                    # Scroll the next unhydrated card (or advance window scroll) so minimized windows hydrate reliably.
                    await page.evaluate("""loaded => {
                        const cards = [...document.querySelectorAll('app-record')];
                        const nextCard = cards.find(c => !c.querySelector('h3 a[href*="/full-record/"]'))
                            || cards[Math.min(loaded, cards.length - 1)];
                        if (nextCard) {
                            nextCard.scrollIntoView({block: 'center'});
                        }
                        window.scrollBy(0, Math.max(window.innerHeight || 0, 900));
                    }""", old_count)
                    await page.mouse.wheel(0, 900)
                    try:
                        await page.wait_for_function(
                            """([oldHref, prevCount]) => {
                                const cur = [...document.querySelectorAll('h3 a[href*="/full-record/"]')];
                                return cur.length > prevCount || (cur.length > 0 && cur.at(-1)?.href !== oldHref);
                            }""",
                            arg=[old_last, old_count], timeout=3000)
                    except BrowserTimeout:
                        break
                if len(papers) >= min(max_results, total) or len(papers) == before:
                    break
                await _dismiss_overlays(page)
                next_page = page.get_by_role("button", name=re.compile(r"^Next Page$|^Top Next Page$", re.I)).first
                if not await next_page.count() or not await next_page.is_enabled():
                    break
                old_url = page.url
                await next_page.click()
                await page.wait_for_url(lambda url: url != old_url, timeout=15000)
                pages_read += 1
            complete = len(papers) == min(max_results, total)
            if include_details or document_types:
                for record in papers.values():
                    try:
                        await _record_metadata(page, record)
                    except BrowserTimeout:
                        record["detail_status"] = "unavailable"
                        complete = False
            candidates = list(papers.values())
            observed = observed_order(candidates, sort_by)
            allowed = {name.casefold() for name in document_types or []}
            rejected = []
            eligible = []
            for record in candidates:
                year = record.get("year")
                kind = record.get("document_type") or ""
                labels = {item.strip().casefold() for item in re.split(r"[;,]", kind)}
                reason = None
                if (year_start or year_end) and year is None:
                    reason = "year_unverified"
                elif year is not None and ((year_start and year < year_start) or (year_end and year > year_end)):
                    reason = "year_out_of_range"
                elif allowed and not labels.intersection(allowed):
                    reason = "document_type_mismatch" if kind else "document_type_unverified"
                if reason:
                    rejected.append({"accession": record["accession"], "title": record["title"], "year": year,
                                     "document_type": kind or None, "reason": reason})
                else:
                    eligible.append(record)
            sort_control_confirmed = sort_applied == "site"
            if sort_by != "relevance" and (not sort_control_confirmed or observed["status"] == "contradicted"):
                sort_applied = "captured_candidates_only"
                metric = "citations" if sort_by == "citations" else "year"
                eligible.sort(key=lambda record: record.get(metric) or 0, reverse=True)
            if output_dir:
                for record in eligible:
                    try:
                        await deliver(page, record, Path(output_dir), full_text or bool(collection_name), collection_name)
                    except (BrowserTimeout, ValueError, OSError) as error:
                        record["delivery_error"] = type(error).__name__
                    complete &= bool(record.get("ris_path"))
                    if full_text or collection_name:
                        complete &= record.get("full_text_status") == "verified"
                    if collection_name:
                        complete &= bool(record.get("archive", {}).get("success"))
            return {"status": "ok" if complete else "partial", "source_index": source_index,
                    "database": "WOSCC", "query": rows, "total": total, "site_total": total,
                    "site_total_before_index": site_total_before_index, "candidates_read": len(candidates),
                    "eligible_count": len(eligible), "rejected": rejected,
                    "sort_requested": sort_by, "sort_applied": sort_applied, "pages_read": pages_read,
                    "sort_control_confirmed": sort_control_confirmed, "sort_observed": observed,
                    "papers": eligible}
    except ProfileInUseError as error:
        return {"status": "profile_in_use", "message": str(error), "papers": []}
