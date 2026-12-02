"""Export live WoS records and resolve authorized PDF sources."""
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
from playwright.async_api import Error as BrowserError

MAX_PDF_BYTES = 100 * 1024 * 1024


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
        self.links = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "meta" and (fields.get("name") or "").lower() == "citation_pdf_url":
            self.links.append(fields.get("content"))
        elif tag == "link" and fields.get("type") == "application/pdf":
            self.links.append(fields.get("href"))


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
    errors = set()
    attempted = set()
    async with httpx.AsyncClient(follow_redirects=True, timeout=20) as client:
        async def attempt(url, *, landing=False):
            if not url or url in attempted or urlsplit(url).scheme != "https":
                return None
            attempted.add(url)
            try:
                async with client.stream("GET", url) as response:
                    if response.is_error:
                        errors.add(response.status_code)
                        return None
                    attempted.add(str(response.url))
                    data = bytearray()
                    html_page = landing and "html" in response.headers.get("content-type", "").lower()
                    async for block in response.aiter_bytes():
                        data.extend(block)
                        if html_page:
                            if len(data) >= 512_000 or b"</head>" in block.lower():
                                break
                        elif (len(data) >= 5 and not data.startswith(b"%PDF-")) or len(data) > MAX_PDF_BYTES:
                            break
                if html_page:
                    parser = ArticlePDFLinks()
                    parser.feed(data.decode(response.encoding or "utf-8", errors="replace"))
                    for link in parser.links:
                        if link and (found := await attempt(urljoin(str(response.url), link))):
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
                locations = response.json()["locations"]
                oa_lookup = "completed"
            except httpx.HTTPStatusError as error:
                oa_lookup = f"http_{error.response.status_code}"
                locations = []
            except (httpx.HTTPError, KeyError, ValueError):
                oa_lookup = "lookup_failed"
                locations = []
            for location in locations:
                if location.get("is_oa"):
                    result = await attempt(location.get("pdf_url"))
                    if result:
                        return result
            for location in locations:
                if location.get("is_oa"):
                    result = await attempt(location.get("landing_page_url"), landing=True)
                    if result:
                        return result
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
                        if link.get("rel") == "fulltext" and (result := await attempt(link.get("href"))):
                            return result
            except (httpx.HTTPError, ValueError):
                pass
        else:
            oa_lookup = "doi_missing"
    return {"full_text_status": "authorized_pdf_unavailable", "http_statuses": sorted(errors),
            "open_access_lookup": oa_lookup, "attempted_urls": sorted(attempted)}


async def article_links(page, publisher=False):
    if publisher:
        scope = page
        metadata = await page.locator(
            'meta[name="citation_pdf_url" i], link[type="application/pdf"], a[href$=".pdf" i]'
        ).evaluate_all(
            "tags => tags.map(tag => tag.getAttribute('content') || tag.getAttribute('href'))"
        )
        pattern = r"\b(?:PDF|Download article)\b|下载全文|PDF下载"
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


async def save_pdf(page, record, destination, doi):
    if destination.is_file():
        return await resolve_full_text(record["title"], str(destination), doi)
    attempts = []
    tried = set()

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
        tab = await background_page(page.context)
        try:
            await tab.goto(article_url, referer=page.url, wait_until="domcontentloaded", timeout=12000)
            for pdf_url in (await article_links(tab, publisher=True))[:3]:
                result, _ = await fetch(pdf_url, tab.url)
                if result:
                    return result
        except BrowserError:
            attempts.append({"host": urlsplit(url).hostname, "result": "navigation_failed"})
        finally:
            if not tab.is_closed():
                try:
                    await tab.close()
                except Exception:
                    pass
    result = await resolve_full_text(record["title"], str(destination), doi)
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
