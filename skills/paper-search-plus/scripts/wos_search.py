"""Search WoS Core Collection using a dedicated Playwright browser profile."""
from wos_delivery import deliver
from cnki.foreground import background_args, bring_to_front, minimize_window
from cnki.quality import observed_order
import asyncio
from contextlib import asynccontextmanager
import json
import os
import re
import sys
from pathlib import Path
from typing import Literal
from pydantic import BaseModel
from playwright.async_api import expect
from urllib.parse import urlencode, urlsplit

from playwright.async_api import async_playwright, TimeoutError as BrowserTimeout

HOME = "https://www.webofscience.com/wos/woscc"
SEARCH_URL = HOME + "/basic-search"
WOS_HOST = urlsplit(HOME).hostname
CLARIVATE_LOGIN_HOST = "access.clarivate.com"
LOGIN_URL = os.environ.get("WOS_LOGIN_URL")
STATE_ROOT = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME")
                  or Path.home() / ".local" / "state")
PROFILE = Path(os.environ.get("WOS_PROFILE_DIR") or STATE_ROOT / "paper-search-plus" / "wos-profile").expanduser()
BROWSER_CHANNEL = os.environ.get("WOS_BROWSER_CHANNEL") or None


_session_lock = asyncio.Lock()
_pending_session = None


@asynccontextmanager
async def _browser_session():
    global _pending_session
    async with _session_lock:
        resuming = False
        if _pending_session:
            engine, context = _pending_session
            _pending_session = None
            resuming = bool(context.pages)
            if not resuming:
                await context.close()
                await engine.stop()
                engine = context = None
        else:
            engine = context = None
        if context is None:
            engine = await async_playwright().start()
            try:
                context = await engine.chromium.launch_persistent_context(
                    str(PROFILE), channel=BROWSER_CHANNEL, headless=False, chromium_sandbox=True,
                    locale="en-US", accept_downloads=True, args=background_args())
                if context.pages:
                    await minimize_window(context.pages[0])
            except BaseException:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
                await engine.stop()
                raise
        state = {"keep_open": False, "resuming": resuming}
        try:
            yield context, state
        finally:
            if state["keep_open"]:
                _pending_session = (engine, context)
            else:
                try:
                    await context.close()
                finally:
                    await engine.stop()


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


SORT_LABELS = {
    "relevance": "Relevance",
    "time": "Date: newest first",
    "citations": "Citations: highest first",
}


async def _apply_sort(page, name):
    label = SORT_LABELS[name]
    button = page.locator("#selectSortOption")
    try:
        if (await button.inner_text(timeout=5000)).strip() != label:
            await button.click(timeout=5000)
            await page.get_by_role("menuitem", name=label, exact=True).click(timeout=5000)
            await expect(button).to_have_text(label, timeout=10000)
        return "site"
    except (BrowserTimeout, AssertionError):
        return "unconfirmed"


async def _record_metadata(page, record):
    await page.goto(record["url"], wait_until="domcontentloaded", timeout=35000)
    section = page.get_by_role("region", name="Full record section list top")
    await section.wait_for(timeout=20000)
    await page.get_by_text("Citation Network", exact=True).first.wait_for(timeout=15000)
    body = (await page.locator("body").inner_text()).replace("\r", "")
    def field(label):
        match = re.search(r"(?m)^" + label + r"(?:[ \t:]+|\n)([^\n]+)", body)
        return match[1].strip() if match else None

    date = field("Published")
    citations = re.search(r"(?m)^In Web of Science Core Collection\s+([\d,]+)\s*Citations?\b", body)
    authors = re.search(r"(?ms)^By\s+(?:Are you this author\?\s+)?(.+?)\n(?:Edited by|Book Group Author|View Web of Science|Source)\b", body)
    doi = re.search(r"(?m)^DOI\s*(10\.\d+/\S+)", body)
    abstract = re.search(r"(?ms)^Abstract\s*\n(.+?)(?=\n(?:Keywords|Author Information|Categories|Funding|Citation Network|Document Information)\b|\Z)", body)
    year = re.search(r"\b(?:19|20)\d{2}\b", date or "")
    record.update({
        "authors": authors[1].strip().split("\n")[0] if authors else None,
        "publication_date": date or record.get("publication_date"),
        "year": int(year[0]) if year else record.get("year"),
        "year_evidence": "record_published" if year else "result_card",
        "journal": field("Source"),
        "document_type": field("Document Type"),
        "source_index": field("Web of Science Index"),
        "volume": field("Volume"),
        "issue": field("Issue"),
        "pages": field("Pages"),
        "article_number": field("Article Number"),
        "doi": doi[1] if doi else None,
        "citations": int(citations[1].replace(",", "")) if citations else record.get("citations"),
        "citation_scope": "WOSCC",
        "abstract": abstract[1].strip() if abstract else None,
    })


async def wait_for_search_form(page, session, login_wait):
    """Wait for the form or follow a delayed institution redirect on the same tab."""
    loop = asyncio.get_running_loop()
    ready_until = loop.time() + 30
    login_until = None
    routed = False
    requested_form = False
    foreground = False
    form = page.locator("#search-option-0")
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
                login_until = loop.time() + login_wait
                foreground = await bring_to_front(page)
                print(f"Waiting up to {login_wait}s for WoS sign-in", file=sys.stderr, flush=True)
            if loop.time() >= login_until:
                session["keep_open"] = True
                return {"status": "institutional_login_pending", "host": location.hostname,
                        "waited_seconds": login_wait, "window_foreground_confirmed": foreground}
            ready_until = loop.time() + 30
        elif await form.is_visible():
            if login_until is not None or session.get("resuming"):
                await minimize_window(page)
            return None
        elif location.path != "/wos/woscc/basic-search" and not requested_form:
            requested_form = True
            response = await page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=90000)
            if failure := response_failure(response):
                return failure
            continue
        elif loop.time() >= ready_until:
            return {"status": "search_form_unavailable", "host": location.hostname}
        await asyncio.sleep(0.25)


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
    rows = ([{"rowBoolean": row.operator if i else None, "rowField": row.field,
              "rowText": row.query.strip()} for i, row in enumerate(rows)] if rows else
            [{"rowBoolean": None, "rowField": field, "rowText": query.strip()}])
    if year_start or year_end:
        from datetime import date
        first, last = year_start or 1900, year_end or date.today().year
        rows.append({"rowBoolean": "AND", "rowField": "PY", "rowText": f"{first}-{last}"})
    async with _browser_session() as (context, session):
        page = context.pages[0] if context.pages else await context.new_page()
        if not session["resuming"]:
            banner_close = page.locator("#onetrust-banner-sdk .onetrust-close-btn-handler")
            await page.add_locator_handler(banner_close, lambda: banner_close.click())
            response = await page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=90000)
            if failure := response_failure(response):
                return failure
        if failure := await wait_for_search_form(page, session, login_wait):
            return failure
        params = urlencode({"queryJson": json.dumps(rows), "eventMode": "oneClickSearch"})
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
            option = group.get_by_role("checkbox", name=re.compile(
                r"\(" + re.escape(source_index.strip()) + r"\)", re.I))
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
                    return [a.innerText, a.href, read('summary-record-pubdate'), card?.innerText || ''];
                })""")
                for title, url, date, preview in batch:
                    accession = urlsplit(url).path.rsplit("/", 1)[-1]
                    year = re.search(r"\b(?:19|20)\d{2}\b", date or "")
                    cites = re.search(r"(?m)^([\d,]+)\s+Citations?\s*$", preview)
                    papers.setdefault(accession, {"title": title.strip(), "accession": accession,
                                                  "url": HOME + "/full-record/" + accession,
                                                  "publication_date": date,
                                                  "year": int(year[0]) if year else None,
                                                  "citations": int(cites[1].replace(",", "")) if cites else None,
                                                  "citation_scope": "WOSCC"})
                    if len(papers) >= min(max_results, total):
                        break
                if not batch or len(papers) >= min(max_results, total):
                    break
                await links.last.scroll_into_view_if_needed()
                await page.mouse.wheel(0, 650)
                old_last = batch[-1][1]
                try:
                    await page.wait_for_function(
                        """old => [...document.querySelectorAll('h3 a[href*="/full-record/"]')].at(-1)?.href !== old""",
                        arg=old_last, timeout=1500)
                except BrowserTimeout:
                    break
            if len(papers) >= min(max_results, total) or len(papers) == before:
                break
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
