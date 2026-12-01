"""Open one CNKI publication record and return the available evidence."""
from urllib.parse import urlsplit
from playwright.async_api import TimeoutError as BrowserTimeout

from .browser import get_context
from .verification import DEFAULT_WAIT, active, guard_operation, wait_until_clear

_pending = {}


@guard_operation
async def details(detail_url: str, captcha_wait: int = DEFAULT_WAIT):
    target = urlsplit(detail_url)
    if target.scheme != "https" or not (target.hostname and target.hostname.endswith(".cnki.net")):
        raise ValueError("Expected an HTTPS CNKI detail URL")
    context = await get_context()
    page = _pending.pop(detail_url, None)
    if page is not None and (page.is_closed() or page.context is not context):
        page = None
    response = None
    if page is None:
        page = await context.new_page()
    try:
        if page.url == "about:blank":
            response = await page.goto(detail_url, wait_until="domcontentloaded", timeout=25000)
        if response and response.status == 429:
            return {"status": "rate_limited", "retry_after": response.headers.get("retry-after")}
        if response and response.status == 401:
            return {"status": "login_required"}
        if await active(page) and not await wait_until_clear(page, captcha_wait):
            _pending[detail_url] = page
            return {"status": "verification_required", "verification_required": True}
        if (response and response.status == 403) or urlsplit(page.url).path.rstrip("/").endswith("/403"):
            return {"status": "access_denied"}
        try:
            await page.wait_for_function("""() => [...document.querySelectorAll(
                '#ChDivSummary, .abstract-text, #abstract_text'
            )].some(el => el.textContent.trim().length > 0)""", timeout=5500)
        except BrowserTimeout:
            pass
        if await active(page) and not await wait_until_clear(page, captcha_wait):
            _pending[detail_url] = page
            return {"status": "verification_required", "verification_required": True}
        result = await page.evaluate(r"""() => {
            const meta = name => document.querySelector('meta[name="' + name + '" i]')?.content?.trim() || null;
            const text = selectors => document.querySelector(selectors)?.textContent?.trim() || null;
            const citation = text('.doc-top .top-tip') || '';
            const journalLine = citation.match(/^(.+?)\s*\.\s*((?:19|20)\d{2})\s*,\s*\d+\s*\(/s);
            const authorLinks = [...document.querySelectorAll('#authorpart a')]
                .map(a => a.innerText.trim()).filter(Boolean);
            const authorMeta = [...document.querySelectorAll('meta[name="citation_author" i]')]
                .map(a => a.content.trim()).filter(Boolean);
            const doi = document.body.innerText.match(/(?:^|\n)\s*DOI\s*[:：]\s*(10\.\d+\/[^\s，]+)/i);
            return {
                title: meta('citation_title') || document.querySelector('.wx-tit h1, .brief h1')
                    ?.innerText?.replace(/\s+附视频\s*$/, '').trim() || null,
                doi: meta('citation_doi') || doi?.[1] || null,
                date: meta('citation_publication_date') || meta('citation_date') || journalLine?.[2] || null,
                journal: meta('citation_journal_title') || journalLine?.[1].trim() || null,
                conference: meta('citation_conference_title'),
                institution: meta('citation_dissertation_institution'),
                abstract: text('#ChDivSummary') || text('.abstract-text') || text('#abstract_text'),
                authors: authorMeta.length ? authorMeta : authorLinks
            };
        }""")
        if not result["title"]:
            return {"status": "details_unavailable", "url": detail_url}
        if result["journal"]:
            result["document_type"] = "journalArticle"
        elif result["conference"]:
            result["document_type"] = "conferencePaper"
        elif result["institution"]:
            result["document_type"] = "thesis"
        return {"status": "ok", "url": detail_url, **result}
    finally:
        if _pending.get(detail_url) is not page and not page.is_closed():
            await page.close()
