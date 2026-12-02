"""Export live WoS records and resolve authorized PDF sources."""
import asyncio
import hashlib
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import tempfile
import unicodedata
from urllib.parse import quote, urljoin, urlsplit

import httpx
import pymupdf
from cnki.foreground import background_page
from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout

MAX_PDF_BYTES = 100 * 1024 * 1024
_HTTP_HEADERS = {
    "Accept": "application/pdf, text/html;q=0.9, application/xhtml+xml;q=0.8, */*;q=0.5",
    "User-Agent": "paper-search-plus/1.1 (academic literature retrieval; +https://github.com/HYX-2024-1020/paper-search-plus)",
}
_CHALLENGE_MARKERS = (
    "verify you are human",
    "just a moment...",
    "cf-turnstile",
    "challenges.cloudflare.com",
    "attention required! | cloudflare",
    "checking your browser before accessing",
    "are you a robot",
    "human verification",
)


def _looks_like_challenge_html(text: str) -> bool:
    sample = (text or "")[:12000].casefold()
    return any(marker in sample for marker in _CHALLENGE_MARKERS)


def _parse_meta_refresh_url(content: str | None) -> str | None:
    if not content:
        return None
    match = re.search(r"url\s*=\s*['\"]?([^'\"\s;]+)['\"]?", content, re.I)
    return match.group(1).strip() if match else None


def delivery_stem(title: str, doi: str | None = None, accession: str | None = None) -> str:
    """Keep the title readable and distinguish records whose filenames would collide."""
    if not title.strip():
        raise ValueError("An article title is required")
    safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', ' ', title)
    safe_title = ' '.join(safe_title.split())
    safe_title = safe_title.encode('utf-8')[:150].decode('utf-8', errors='ignore').strip(' .')
    if accession:
        identifier = re.sub(r'[^A-Za-z0-9-]', '-', accession)
    else:
        identity = doi.strip().casefold() if doi else title.strip()
        identifier = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:12]
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\.", safe_title, re.I):
        safe_title = "_" + safe_title
    return f"{safe_title} [{identifier}]" if safe_title else identifier


class ArticlePDFLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[str] = []
        self.redirects: list[str] = []
        self.body_links: list[str] = []

    def handle_starttag(self, tag, attrs):
        fields = {k.lower(): v for k, v in attrs if k}
        if tag == "meta":
            name = (fields.get("name") or "").lower()
            http_equiv = (fields.get("http-equiv") or "").lower()
            if name == "citation_pdf_url" and fields.get("content"):
                self.links.append(fields["content"].strip())
            elif http_equiv == "refresh":
                if target := _parse_meta_refresh_url(fields.get("content")):
                    self.redirects.append(target)
        elif tag == "link" and (fields.get("type") or "").lower() == "application/pdf":
            if fields.get("href"):
                self.links.append(fields["href"].strip())
        elif tag == "a":
            href = (fields.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                return
            lowered = href.lower()
            if (lowered.endswith(".pdf")
                    or re.search(r"(?:/pdf|/pdfft|blobtype=pdf|pdf=render)(?:[/?#]|$)", lowered)):
                self.body_links.append(href)


def pdf_destination(title: str, doi: str | None, output_path: str | None,
                    output_dir: str | None) -> Path:
    if (output_path is None) == (output_dir is None):
        raise ValueError("Provide exactly one of output_dir and output_path")
    if output_dir is not None:
        directory = Path(output_dir)
        if not directory.is_absolute():
            raise ValueError("An absolute output directory is required")
        stem = delivery_stem(title, doi)
        target = directory / (stem + ".pdf")
        if not target.exists() and stem.endswith("]"):
            label, identifier = stem[:-1].rsplit(" [", 1)
            old = directory / (identifier + " " + label + ".pdf")
            if old.is_file():
                return old
        return target
    destination = Path(output_path)
    if not destination.is_absolute() or destination.suffix.lower() != ".pdf":
        raise ValueError("An absolute PDF path is required")
    return destination


def _clean_doi(value: str | None) -> str | None:
    cleaned = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip(), flags=re.I)
    return cleaned or None


def pdf_matches(data, title, doi=None):
    if not data.startswith(b"%PDF-"):
        return False
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if doc.page_count == 0:
            return False
        front = doc[0].get_text()
    def normalize(value):
        return re.sub(r"\W+", "", unicodedata.normalize("NFKC", value).casefold())
    normalized_title = normalize(title)
    clean_doi = _clean_doi(doi)
    return ((bool(normalized_title) and normalized_title in normalize(front))
            or bool(clean_doi and re.search(re.escape(clean_doi) + r"(?=\s|$|[.,;:)\]>，。；）](?:\s|$))",
                                            unicodedata.normalize("NFKC", front), re.IGNORECASE)))


def save_verified_pdf(data, title, doi, destination):
    if not pdf_matches(data, title, doi):
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as out:
        tmp = Path(out.name)
        out.write(data)
    try:
        os.replace(tmp, destination)
    finally:
        tmp.unlink(missing_ok=True)
    return True


async def resolve_full_text(title: str, output_path: str | None = None, doi: str | None = None,
                            publisher_url: str | None = None, output_dir: str | None = None) -> dict:
    """Fetch and verify an authorized PDF. Use output_dir for a title-based filename."""
    doi = _clean_doi(doi)
    if doi and not re.fullmatch(r"10\.\d+/\S+", doi):
        return {"full_text_status": "invalid_doi"}
    if not title.strip():
        raise ValueError("An article title is required")
    destination = pdf_destination(title, doi, output_path, output_dir)
    if destination.is_file():
        try:
            if pdf_matches(destination.read_bytes(), title, doi):
                return {"full_text_status": "verified", "pdf_path": str(destination), "reused": True}
        except (pymupdf.FileDataError, RuntimeError, IndexError):
            pass
        return {"full_text_status": "existing_file_mismatch"}
    errors: set[int] = set()
    attempted: set[str] = set()
    challenge_seen = False
    oa_status = "unknown"
    is_oa = False
    pmcid = None
    oa_candidate_urls: list[str] = []

    def _record_oa_candidate(url: str | None) -> None:
        if url and urlsplit(url).scheme == "https" and url not in oa_candidate_urls:
            oa_candidate_urls.append(url)

    async with httpx.AsyncClient(follow_redirects=True, timeout=20, headers=_HTTP_HEADERS) as client:
        async def attempt(url, *, landing=False, depth=0):
            nonlocal challenge_seen
            if not url or url in attempted or urlsplit(url).scheme != "https" or depth > 2:
                return None
            attempted.add(url)
            try:
                async with client.stream("GET", url) as response:
                    if response.is_error:
                        errors.add(response.status_code)
                        return None
                    attempted.add(str(response.url))
                    data = bytearray()
                    content_type = response.headers.get("content-type", "").lower()
                    html_page = landing and "html" in content_type
                    async for block in response.aiter_bytes():
                        data.extend(block)
                        if html_page:
                            if len(data) >= 512_000:
                                break
                        elif (len(data) >= 5 and not data.startswith(b"%PDF-")) or len(data) > MAX_PDF_BYTES:
                            break
                if html_page:
                    html_text = data.decode(response.encoding or "utf-8", errors="replace")
                    if _looks_like_challenge_html(html_text):
                        challenge_seen = True
                        return None
                    parser = ArticlePDFLinks()
                    parser.feed(html_text)
                    for redirect_target in parser.redirects[:2]:
                        resolved = urljoin(str(response.url), redirect_target)
                        if found := await attempt(resolved, landing=True, depth=depth + 1):
                            return found
                    for link in dict.fromkeys(parser.links + parser.body_links[:4]):
                        if link and (found := await attempt(urljoin(str(response.url), link), depth=depth + 1)):
                            return found
                    return None
                if len(data) <= MAX_PDF_BYTES and save_verified_pdf(bytes(data), title, doi, destination):
                    return {"full_text_status": "verified", "pdf_path": str(destination),
                            "full_text_url": str(response.url), "verification_basis": "first_page_title_or_doi"}
            except (httpx.HTTPError, pymupdf.FileDataError, RuntimeError, IndexError):
                return None

        result = await attempt(publisher_url, landing=True)
        if result:
            return result
        if doi:
            try:
                response = await client.get("https://api.openalex.org/works/https://doi.org/" + quote(doi, safe="/"))
                response.raise_for_status()
                work = response.json()
                locations = work.get("locations") or []
                oa_info = work.get("open_access") or {}
                is_oa = bool(oa_info.get("is_oa"))
                oa_status = oa_info.get("oa_status") or ("oa" if is_oa else "closed")
                raw_pmcid = (work.get("ids") or {}).get("pmcid") or ""
                if match := re.search(r"(PMC\d+)", str(raw_pmcid), re.I):
                    pmcid = match.group(1).upper()
                oa_lookup = "completed"
            except httpx.HTTPStatusError as error:
                oa_lookup = f"http_{error.response.status_code}"
                locations = []
            except (httpx.HTTPError, KeyError, ValueError):
                oa_lookup = "lookup_failed"
                locations = []
            for location in locations:
                if location.get("is_oa"):
                    is_oa = True
                    pdf_u = location.get("pdf_url")
                    _record_oa_candidate(pdf_u)
                    result = await attempt(pdf_u)
                    if result:
                        return result
            for location in locations:
                if location.get("is_oa"):
                    land_u = location.get("landing_page_url")
                    if not pmcid and land_u and (match := re.search(r"\b(PMC\d+)\b", land_u, re.I)):
                        pmcid = match.group(1).upper()
                    _record_oa_candidate(land_u)
                    result = await attempt(land_u, landing=True)
                    if result:
                        return result

            # Official Europe PMC REST API: discovers OA PMCID & repository PDF/HTML links by exact DOI.
            try:
                epmc = await client.get(
                    "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                    params={"query": f'DOI:"{doi}"', "format": "json", "resultType": "core"},
                    timeout=12,
                )
                epmc.raise_for_status()
                for item in (epmc.json().get("resultList") or {}).get("result") or []:
                    if not isinstance(item, dict) or (_clean_doi(item.get("doi")) or "").casefold() != doi.casefold():
                        continue
                    if item.get("pmcid"):
                        pmcid = item["pmcid"]
                    if item.get("isOpenAccess") == "Y":
                        is_oa = True
                        if oa_status in {"unknown", "closed"}:
                            oa_status = "green"
                    ft_urls = (item.get("fullTextUrlList") or {}).get("fullTextUrl") or []
                    oa_pdf_urls = [
                        u.get("url") for u in ft_urls
                        if u.get("availabilityCode") == "OA" and u.get("documentStyle") == "pdf" and u.get("url")
                    ]
                    oa_html_urls = [
                        u.get("url") for u in ft_urls
                        if u.get("availabilityCode") == "OA" and u.get("documentStyle") == "html" and u.get("url")
                    ]
                    if pmcid and item.get("inPMC") == "Y":
                        oa_html_urls.append(f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/")
                    for u in dict.fromkeys(oa_pdf_urls):
                        _record_oa_candidate(u)
                        if result := await attempt(u):
                            return result
                    for u in dict.fromkeys(oa_html_urls):
                        _record_oa_candidate(u)
                        if result := await attempt(u, landing=True):
                            return result
                    break
            except (httpx.HTTPError, ValueError):
                pass

            # OSTI exposes accepted manuscripts and publisher copies by exact DOI.
            try:
                response = await client.get("https://www.osti.gov/api/v1/records",
                                            params={"doi": doi}, timeout=5)
                response.raise_for_status()
                rows = response.json()
                for row in rows if isinstance(rows, list) else []:
                    if not isinstance(row, dict) or str(row.get("doi")).casefold() != doi.casefold():
                        continue
                    for link in row.get("links", []):
                        if link.get("rel") == "fulltext":
                            _record_oa_candidate(link.get("href"))
                            if result := await attempt(link.get("href")):
                                return result
            except (httpx.HTTPError, ValueError):
                pass
        else:
            oa_lookup = "doi_missing"
    classification = (
        "bot_challenge_blocked" if challenge_seen
        else "oa_unresolved" if (is_oa or oa_candidate_urls)
        else "paywall_or_no_access"
    )
    return {
        "full_text_status": "authorized_pdf_unavailable",
        "access_classification": classification,
        "oa_status": oa_status,
        "pmcid": pmcid,
        "oa_candidate_urls": oa_candidate_urls[:6],
        "http_statuses": sorted(errors),
        "open_access_lookup": oa_lookup,
        "attempted_urls": sorted(attempted),
    }


async def article_links(page, publisher=False):
    if publisher:
        scope = page
        metadata = await page.locator(
            'meta[name="citation_pdf_url" i], link[type="application/pdf"], '
            'a[href$=".pdf" i], a[href*="/pdfft" i], a[href*="/pdf?" i], a[href$="/pdf" i]'
        ).evaluate_all(
            "tags => tags.map(tag => tag.getAttribute('content') || tag.getAttribute('href'))"
        )
        pattern = r"\b(?:PDF|Download article|View PDF|Download PDF)\b|下载全文|PDF下载"
    else:
        # Linked papers elsewhere on the page have their own full-text links.
        scope = page.locator("app-full-record-links")
        metadata = []
        pattern = (r"^Full Text$|Full Text (?:at|from) Publisher|View at Publisher|Publisher Full Text|"
                   r"Full Text Options|Find It|View PDF|Download PDF|Free Full Text")
    urls = await scope.get_by_role("link", name=re.compile(pattern, re.I)).evaluate_all(
        "links => links.map(link => link.getAttribute('href'))"
    )
    targets = [urljoin(page.url, link) for link in metadata + urls if link and not link.startswith("#")]
    return list(dict.fromkeys(url for url in targets if urlsplit(url).scheme == "https"))


async def _is_challenge_page(tab) -> bool:
    try:
        info = await tab.evaluate("""() => ({
            title: document.title || '',
            text: (document.body?.innerText || '').slice(0, 4000),
            hasTurnstile: Boolean(document.querySelector('iframe[src*="challenges.cloudflare.com"], .cf-turnstile, #challenge-running'))
        })""")
        if info.get("hasTurnstile"):
            return True
        return _looks_like_challenge_html(f"{info.get('title', '')}\n{info.get('text', '')}")
    except Exception:
        return False


async def _wait_if_redirector(tab) -> None:
    """Follow HTML meta-refresh / JS redirector pages (e.g., linkinghub.elsevier.com) before scraping PDF links."""
    try:
        start_url = tab.url
        host = (urlsplit(start_url).hostname or "").lower()
        meta_refresh = await tab.evaluate("""() => {
            const m = document.querySelector('meta[http-equiv="refresh" i]');
            return {
                title: (document.title || '').trim(),
                refresh: m ? m.getAttribute('content') : null
            };
        }""")
        is_redirector = (
            host == "linkinghub.elsevier.com"
            or bool(meta_refresh.get("refresh"))
            or meta_refresh.get("title", "").lower() == "redirecting"
        )
        if not is_redirector:
            return
        try:
            await tab.wait_for_url(lambda u: u != start_url and urlsplit(u).hostname != "linkinghub.elsevier.com", timeout=5000)
            try:
                await tab.wait_for_load_state("domcontentloaded", timeout=5000)
            except BrowserTimeout:
                pass
            return
        except BrowserTimeout:
            pass
        if target := _parse_meta_refresh_url(meta_refresh.get("refresh")):
            resolved = urljoin(start_url, target)
            if urlsplit(resolved).scheme == "https" and resolved != start_url:
                await tab.goto(resolved, referer=start_url, wait_until="domcontentloaded", timeout=12000)
    except Exception:
        pass


async def save_pdf(page, record, destination, doi):
    if destination.is_file():
        return await resolve_full_text(record["title"], str(destination), doi)
    attempts = []
    tried = set()
    challenge_blocked = False

    async def fetch(url, referer):
        if url in tried:
            return None, None
        tried.add(url)
        attempt = {"host": urlsplit(url).hostname}
        attempts.append(attempt)
        try:
            response = await page.request.get(url, headers={"Referer": referer}, timeout=12000)
            try:
                tried.add(response.url)
                attempt.update(http_status=response.status, host=urlsplit(response.url).hostname)
                if not response.ok:
                    attempt["result"] = "http_error"
                    return None, None
                media = response.headers.get("content-type", "").lower()
                disposition = response.headers.get("content-disposition", "").lower()
                size = response.headers.get("content-length", "")
                if ("pdf" in media or "octet-stream" in media or ".pdf" in disposition):
                    if size.isdigit() and int(size) > MAX_PDF_BYTES:
                        attempt["result"] = "file_too_large"
                        return None, None
                    data = await response.body()
                    if len(data) <= MAX_PDF_BYTES and save_verified_pdf(data, record["title"], doi, destination):
                        attempt["result"] = "verified"
                        return {"full_text_status": "verified", "pdf_path": str(destination),
                                "full_text_url": response.url, "publisher_attempts": attempts}, None
                    attempt["result"] = "pdf_identity_unverified"
                    return None, None
                attempt["result"] = "article_page_without_pdf"
                return None, response.url if "html" in media else None
            finally:
                await response.dispose()
        except (BrowserError, pymupdf.FileDataError, RuntimeError, IndexError):
            attempt["result"] = "request_failed"
            return None, None

    async def inspect_in_tab(article_url, referer):
        nonlocal challenge_blocked
        tab = await background_page(page.context)
        try:
            await tab.goto(article_url, referer=referer, wait_until="domcontentloaded", timeout=15000)
            await _wait_if_redirector(tab)
            if await _is_challenge_page(tab):
                challenge_blocked = True
                attempts.append({"host": urlsplit(tab.url).hostname, "result": "bot_challenge_blocked"})
                return None
            for pdf_url in (await article_links(tab, publisher=True))[:4]:
                result, _ = await fetch(pdf_url, tab.url)
                if result:
                    return result
        except BrowserError:
            attempts.append({"host": urlsplit(article_url).hostname, "result": "navigation_failed"})
        finally:
            if not tab.is_closed():
                try:
                    await tab.close()
                except Exception:
                    pass
        return None

    urls = (await article_links(page))[:3]
    if not urls:
        menu = page.locator("app-full-record-links").get_by_role(
            "button", name=re.compile(r"^(?:Full Text|Full Text Options)$", re.I)
        ).first
        if await menu.count():
            try:
                await menu.click(timeout=4000)
                urls = (await article_links(page))[:3]
            except BrowserError:
                pass
    if doi:
        urls.append("https://doi.org/" + quote(doi, safe="/"))
    for url in dict.fromkeys(urls):
        result, article_url = await fetch(url, page.url)
        if result:
            return result
        if not article_url or urlsplit(article_url).scheme != "https":
            continue
        if found := await inspect_in_tab(article_url, page.url):
            return found

    result = await resolve_full_text(record["title"], str(destination), doi)
    if result.get("full_text_status") != "verified":
        # Try up to 2 untried OA repository/publisher URLs in the authenticated browser context (aborting on challenges).
        browser_oa_tried = 0
        for candidate in result.get("oa_candidate_urls") or []:
            if candidate in tried or urlsplit(candidate).scheme != "https":
                continue
            if browser_oa_tried >= 2:
                break
            browser_oa_tried += 1
            found, landing_url = await fetch(candidate, page.url)
            if found:
                return found
            if landing_url and urlsplit(landing_url).scheme == "https":
                if found := await inspect_in_tab(landing_url, page.url):
                    return found
        if challenge_blocked and result.get("access_classification") != "bot_challenge_blocked":
            result["access_classification"] = "bot_challenge_blocked"
    result["publisher_attempts"] = attempts
    return result


async def export_ris(page, record, path):
    region = page.get_by_role("region", name="Full record section list top")
    await region.get_by_role("button", name="Export", exact=True).click()
    await page.get_by_role("menuitem", name=re.compile("^RIS")).click()
    async with page.expect_download(timeout=45000) as pending:
        await page.get_by_role("dialog").get_by_role("button", name="Export", exact=True).click()
    download = await pending.value
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / "record.ris"
        await download.save_as(temporary)
        ris = temporary.read_text(encoding="utf-8-sig")
        if not re.search(r"^AN  - " + re.escape(record["accession"]) + r"\s*$", ris, re.M):
            raise ValueError("Exported RIS accession differs from the selected record")
        os.replace(temporary, path)
    return ris


async def deliver(page, record, directory, full_text, collection):
    if page.url != record["url"]:
        await page.goto(record["url"], wait_until="domcontentloaded", timeout=35000)
    stem = delivery_stem(record["title"], accession=record["accession"])
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (stem + ".ris")
    ris = ""
    try:
        ris = await export_ris(page, record, path)
        record["ris_path"] = str(path)
    except (BrowserError, OSError, ValueError) as error:
        record["delivery_error"] = type(error).__name__
    if full_text:
        match = re.search(r"^DO  - (.+)$", ris, re.M)
        doi = match[1].strip() if match else record.get("doi")
        if not doi:
            metadata = page.locator('meta[name="citation_doi" i], meta[name="dc.identifier" i]').first
            if await metadata.count():
                value = await metadata.get_attribute("content")
                if value and re.fullmatch(r"10\.\d+/\S+", value.strip()):
                    doi = value.strip()
        record.update(await save_pdf(page, record, directory / (stem + ".pdf"), doi))
    if collection and record.get("pdf_path") and record.get("ris_path"):
        from wos_archive import wos_archive
        source_url = record.get("full_text_url") or record["url"]
        record["archive"] = await wos_archive(str(path), record["pdf_path"], source_url, collection)
