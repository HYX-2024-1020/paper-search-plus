"""Export live WoS records and resolve authorized PDF sources."""
import hashlib
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urljoin, urlsplit

import httpx
import pymupdf
from playwright.async_api import Error as BrowserError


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
    return f"{identifier} {safe_title}" if safe_title else identifier


def pdf_destination(title: str, doi: str | None, output_path: str | None,
                    output_dir: str | None) -> Path:
    if (output_path is None) == (output_dir is None):
        raise ValueError("Provide exactly one of output_dir and output_path")
    if output_dir is not None:
        directory = Path(output_dir)
        if not directory.is_absolute():
            raise ValueError("An absolute output directory is required")
        return directory / (delivery_stem(title, doi) + ".pdf")
    destination = Path(output_path)
    if not destination.is_absolute() or destination.suffix.lower() != ".pdf":
        raise ValueError("An absolute PDF path is required")
    return destination


def pdf_matches(data, title, doi=None):
    if not data.startswith(b"%PDF-"):
        return False
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        front = doc[0].get_text()
    def normalize(value):
        return re.sub(r"\W+", "", value.casefold())
    normalized_title = normalize(title)
    return ((bool(normalized_title) and normalized_title in normalize(front))
            or bool(doi and re.search(re.escape(doi) + r"(?=\s|$|[.,;:)\]>，。；）](?:\s|$))",
                                     front, re.IGNORECASE)))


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
        async def attempt(url):
            if not url or url in attempted or urlsplit(url).scheme != "https":
                return None
            attempted.add(url)
            try:
                async with client.stream("GET", url) as response:
                    if response.status_code in {401, 403, 429}:
                        errors.add(response.status_code)
                        return None
                    response.raise_for_status()
                    data = bytearray()
                    async for block in response.aiter_bytes():
                        data.extend(block)
                        if (len(data) >= 5 and not data.startswith(b"%PDF-")) or len(data) > 100 * 1024 * 1024:
                            break
                if len(data) <= 100 * 1024 * 1024 and save_verified_pdf(bytes(data), title, doi, destination):
                    return {"full_text_status": "verified", "pdf_path": str(destination),
                            "full_text_url": str(response.url), "verification_basis": "first_page_title_or_doi"}
            except (httpx.HTTPError, pymupdf.FileDataError, RuntimeError, IndexError):
                return None

        result = await attempt(publisher_url)
        if result:
            return result
        if doi:
            try:
                response = await client.get("https://api.openalex.org/works/https://doi.org/" + doi)
                response.raise_for_status()
                locations = response.json()["locations"]
            except (httpx.HTTPError, KeyError, ValueError):
                locations = []
            for location in locations:
                if location.get("is_oa"):
                    result = await attempt(location.get("pdf_url"))
                    if result:
                        return result
    return {"full_text_status": "authorized_pdf_unavailable", "http_statuses": sorted(errors)}


async def save_pdf(ris, record, destination, publisher_url, request):
    doi_match = re.search(r"^DO  - (.+)$", ris, re.M)
    doi = doi_match[1].strip() if doi_match else ""
    if publisher_url and urlsplit(publisher_url).scheme == "https" and not destination.exists():
        try:
            # This context shares the institution/publisher session of the user's WoS browser.
            response = await request.get(publisher_url, timeout=12000)
            try:
                size = response.headers.get("content-length", "")
                if (response.ok and "application/pdf" in response.headers.get("content-type", "").lower()
                        and size.isdigit() and int(size) <= 100 * 1024 * 1024):
                    data = await response.body()
                    if len(data) <= 100 * 1024 * 1024 and save_verified_pdf(data, record["title"], doi, destination):
                        return {"full_text_status": "verified", "pdf_path": str(destination),
                                "full_text_url": response.url}
            finally:
                await response.dispose()
        except (BrowserError, pymupdf.FileDataError, RuntimeError, IndexError):
            pass
    return await resolve_full_text(record["title"], str(destination), doi or None, publisher_url)


async def deliver(page, record, directory, full_text, collection):
    await page.goto(record["url"], wait_until="domcontentloaded")
    region = page.get_by_role("region", name="Full record section list top")
    await region.get_by_role("button", name="Export", exact=True).click()
    await page.get_by_role("menuitem", name=re.compile("^RIS")).click()
    async with page.expect_download(timeout=45000) as pending:
        await page.get_by_role("dialog").get_by_role("button", name="Export", exact=True).click()
    download = await pending.value
    stem = delivery_stem(record["title"], accession=record["accession"])
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as staging:
        temporary = Path(staging) / "record.ris"
        await download.save_as(temporary)
        ris = temporary.read_text(encoding="utf-8-sig")
        if not re.search(r"^AN  - " + re.escape(record["accession"]) + r"\s*$", ris, re.M):
            raise ValueError("Exported RIS accession differs from the selected record")
        path = directory / (stem + ".ris")
        os.replace(temporary, path)
    record["ris_path"] = str(path)
    if full_text:
        pdf_link = page.get_by_role("link", name=re.compile(r"^(?:Download|View) PDF", re.I)).first
        url = await pdf_link.get_attribute("href") if await pdf_link.count() else None
        record.update(await save_pdf(ris, record, directory / (stem + ".pdf"),
                                     urljoin(page.url, url) if url else None, page.request))
    if collection and record.get("pdf_path"):
        from wos_archive import wos_archive
        record["archive"] = await wos_archive(str(path), record["pdf_path"], record["full_text_url"], collection)
