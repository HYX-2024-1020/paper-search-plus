"""Export live WoS records and resolve authorized PDF sources."""
import asyncio
import hashlib
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import tempfile
import time
import unicodedata
from urllib.parse import quote, urljoin, urlsplit

import httpx
import pymupdf
from cnki.foreground import background_page
from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout

MAX_PDF_BYTES = 100 * 1024 * 1024
# Windows 默认 MAX_PATH 为 260 字符。题名可能长达数百字符，而工作目录本身也常常很深
# （实测 114 字符目录 + 124 字符题名 + "[WOS-...].ris" 直接报 FileNotFoundError）。
# 这里统一按「完整目标路径」倒推文件名预算，既保留可辨认的题名开头，也留出 .part /
# 临时文件后缀的余量。
MAX_PATH_CHARS = int(os.getenv("PSP_MAX_PATH_CHARS", "230"))
TITLE_CHARS = int(os.getenv("PSP_TITLE_CHARS", "90"))
MIN_TITLE_CHARS = 24
_LEGACY_TITLE_BYTES = 150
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


def _clean_title(title: str) -> str:
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', ' ', title)
    return ' '.join(safe.split()).strip(' .')


def _record_identifier(title: str, doi: str | None, accession: str | None) -> str:
    if accession:
        return re.sub(r'[^A-Za-z0-9-]', '-', accession)
    identity = doi.strip().casefold() if doi else title.strip()
    return hashlib.sha256(identity.encode('utf-8')).hexdigest()[:12]


def _fit_title(title: str, limit: int) -> str:
    """按字符截断题名，尽量停在词或标点边界上，避免半截单词。"""
    if limit <= 0:
        return ""
    if len(title) <= limit:
        return title
    cut = title[:limit]
    boundary = max(cut.rfind(" "), cut.rfind("，"), cut.rfind("、"), cut.rfind("-"))
    if boundary >= max(8, limit // 2):
        cut = cut[:boundary]
    return cut.strip(' .,;:-_')


def _dos_reserved(safe_title: str) -> str:
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\.", safe_title, re.I):
        return "_" + safe_title
    return safe_title


def delivery_stem(title: str, doi: str | None = None, accession: str | None = None,
                  *, title_limit: int | None = None) -> str:
    """Keep the title readable and distinguish records whose filenames would collide."""
    if not title.strip():
        raise ValueError("An article title is required")
    safe_title = _fit_title(_clean_title(title),
                            TITLE_CHARS if title_limit is None else title_limit)
    identifier = _record_identifier(title, doi, accession)
    safe_title = _dos_reserved(safe_title)
    return f"{safe_title} [{identifier}]" if safe_title else identifier


def legacy_delivery_stem(title: str, doi: str | None = None, accession: str | None = None) -> str:
    """旧版命名（UTF-8 150 字节）。续办时用来找回已下载的文件。"""
    safe_title = _clean_title(title).encode('utf-8')[:_LEGACY_TITLE_BYTES]
    safe_title = safe_title.decode('utf-8', errors='ignore').strip(' .')
    identifier = _record_identifier(title, doi, accession)
    safe_title = _dos_reserved(safe_title)
    return f"{safe_title} [{identifier}]" if safe_title else identifier


def delivery_path(directory, title: str, suffix: str, doi: str | None = None,
                  accession: str | None = None):
    """按完整目标路径倒推题名长度，保证 Windows 上不会因 MAX_PATH 丢失文件。"""
    directory = Path(directory)
    identifier = _record_identifier(title, doi, accession)
    # 目录 + 分隔符 + " [" + "]" + 后缀之后的余量才是题名可用的字符数
    room = (MAX_PATH_CHARS - len(str(directory)) - 1 - len(suffix)
            - len(identifier) - 3)
    limit = min(TITLE_CHARS, max(MIN_TITLE_CHARS, room))
    while limit >= MIN_TITLE_CHARS:
        candidate = directory / (delivery_stem(title, doi, accession, title_limit=limit) + suffix)
        if len(str(candidate)) <= MAX_PATH_CHARS:
            return candidate
        limit -= 4
    # 目录本身已接近上限：退化成短标识名，也不要让 os.replace 报 FileNotFoundError。
    fallback = directory / (identifier + suffix)
    if len(str(fallback)) <= MAX_PATH_CHARS:
        return fallback
    raise ValueError(f"输出目录过深，无法在 {MAX_PATH_CHARS} 字符内生成文件名：{directory}")


def _existing_target(directory: Path, title: str, suffix: str,
                     doi: str | None, accession: str | None = None) -> Path | None:
    """续办时依次尝试新命名、旧 150 字节命名和更早的反向命名。"""
    target = delivery_path(directory, title, suffix, doi, accession)
    if target.exists():
        return target
    for stem in (legacy_delivery_stem(title, doi, accession),):
        legacy = directory / (stem + suffix)
        if legacy.exists():
            return legacy
    if (stem := delivery_stem(title, doi, accession)).endswith("]"):
        label, identifier = stem[:-1].rsplit(" [", 1)
        old = directory / (identifier + " " + label + suffix)
        if old.exists():
            return old
    return None


class ArticlePDFLinks(HTMLParser):
    def __init__(self, base_url: str = ""):
        super().__init__()
        self.links: list[str] = []
        self.redirects: list[str] = []
        self.body_links: list[str] = []
        # 机构库/出版商页面的正文引文区会混入参考文献里的 PDF（arxiv.org、neurips.cc …），
        # 跨域链接一律不进下载队列，单独留存备查。
        self.external_links: list[str] = []
        self.base_url = base_url or ""
        self.base_host = (urlsplit(base_url).hostname or "").casefold()

    def _same_site(self, href: str) -> bool:
        if not self.base_host:
            return True
        host = (urlsplit(urljoin(self.base_url, href)).hostname or "").casefold()
        if not host:
            return True
        return (host == self.base_host
                or host.removeprefix("www.") == self.base_host.removeprefix("www.")
                or host.endswith("." + self.base_host.removeprefix("www."))
                or self.base_host.endswith("." + host.removeprefix("www.")))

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
                    or re.search(r"(?:/pdf|/pdfft|blobtype=pdf|pdf=render)(?:[/?#]|$)", lowered)
                    # 机构库/数据仓库的常见下载形态：DSpace bitstream（含 /bitstreams/）、
                    # Pure /files/、Worktribe /download、Zenodo ?download=1。
                    or re.search(r"/bitstreams?/", lowered)
                    or re.search(r"/files/[^?#]+\.pdf", lowered)
                    or re.search(r"(?:[?&]download=1|/download(?:[/?#]|$))", lowered)):
                if self._same_site(href):
                    self.body_links.append(href)
                elif resolved := urljoin(self.base_url, href):
                    # 正文引文区的参考文献 PDF（arxiv.org、neurips.cc 等）不属于本文全文。
                    if resolved not in self.external_links:
                        self.external_links.append(resolved)


def pdf_destination(title: str, doi: str | None, output_path: str | None,
                    output_dir: str | None) -> Path:
    if (output_path is None) == (output_dir is None):
        raise ValueError("Provide exactly one of output_dir and output_path")
    if output_dir is not None:
        directory = Path(output_dir)
        if not directory.is_absolute():
            raise ValueError("An absolute output directory is required")
        return _existing_target(directory, title, ".pdf", doi) or delivery_path(
            directory, title, ".pdf", doi)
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
    transport_errors: list[str] = []
    attempted: set[str] = set()
    challenge_seen = False
    oa_status = "unknown"
    is_oa = False
    pmcid = None
    oa_candidate_urls: list[str] = []

    def _record_oa_candidate(url: str | None) -> None:
        if url and urlsplit(url).scheme == "https" and url not in oa_candidate_urls:
            oa_candidate_urls.append(url)

    def _site_download_link(base: str, link: str) -> str:
        """Zenodo 的文件页需要 ?download=1 才会返回文件本体。"""
        resolved = urljoin(base, link)
        if "zenodo.org" in (urlsplit(resolved).hostname or "") and "/files/" in resolved and "download=1" not in resolved:
            return resolved + ("&" if "?" in resolved else "?") + "download=1"
        return resolved

    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(20, connect=15),
                                 headers=_HTTP_HEADERS) as client:
        async def attempt(url, *, landing=False, depth=0):
            nonlocal challenge_seen
            if not url or url in attempted or urlsplit(url).scheme != "https" or depth > 2:
                return None
            attempted.add(url)
            html_page = False
            try:
                async with client.stream("GET", url) as response:
                    if response.is_error:
                        errors.add(response.status_code)
                        return None
                    attempted.add(str(response.url))
                    content_type = response.headers.get("content-type", "").lower()
                    html_page = landing and "html" in content_type
                    if not html_page and "pdf" not in content_type and "octet-stream" not in content_type:
                        # 既不是落地页也不是 PDF，直接放弃，避免对错误内容长时间流式读取。
                        return None
                    # 落地页 75 秒足够；PDF 可能是几十 MB 的慢链路（如 arXiv），给足预算，
                    # 真正的停滞由 httpx 的分块读超时（20 秒）兜住。
                    budget = 90 if html_page else 300
                    data = bytearray()
                    started = time.monotonic()
                    async with asyncio.timeout(budget):
                        async for block in response.aiter_bytes():
                            data.extend(block)
                            if html_page:
                                if len(data) >= 512_000:
                                    break
                            elif (len(data) >= 5 and not data.startswith(b"%PDF-")) or len(data) > MAX_PDF_BYTES:
                                break
                            # 慢链路看门狗：25 秒内不足 128KB（<5KB/s）就放弃，别把整条流水线拖住。
                            if not html_page and len(data) < 128_000 and time.monotonic() - started > 25:
                                transport_errors.append(
                                    f"SlowLink: {(urlsplit(url).hostname or url)} 25 秒内仅收到 {len(data) // 1024}KB")
                                return None
                    if html_page:
                        html_text = data.decode(response.encoding or "utf-8", errors="replace")
                        if _looks_like_challenge_html(html_text):
                            challenge_seen = True
                            return None
                        parser = ArticlePDFLinks(str(response.url))
                        parser.feed(html_text)
                        for redirect_target in parser.redirects[:2]:
                            resolved = urljoin(str(response.url), redirect_target)
                            if found := await attempt(resolved, landing=True, depth=depth + 1):
                                return found
                        # citation_pdf_url / 同域 bitstream 优先；跨域参考文献链接不再尝试。
                        for link in dict.fromkeys(parser.links + parser.body_links[:4]):
                            if link and (found := await attempt(_site_download_link(str(response.url), link), depth=depth + 1)):
                                return found
                        return None
                    if len(data) <= MAX_PDF_BYTES and save_verified_pdf(bytes(data), title, doi, destination):
                        return {"full_text_status": "verified", "pdf_path": str(destination),
                                "full_text_url": str(response.url), "verification_basis": "first_page_title_or_doi"}
            except (httpx.HTTPError, pymupdf.FileDataError, RuntimeError, IndexError) as error:
                transport_errors.append(f"{type(error).__name__}: {str(error)[:100]}")
                return None
            except TimeoutError:
                budget_note = "90" if html_page else "300"
                transport_errors.append(f"Timeout: {(urlsplit(url).hostname or url)} 超过 {budget_note} 秒")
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
    if is_oa or oa_candidate_urls:
        # 有明确开放获取候选但没下到，单独归类，避免被更早的出版社拦截掩盖。
        classification = "oa_download_failed"
    elif challenge_seen:
        classification = "bot_challenge_blocked"
    else:
        classification = "paywall_or_no_access"
    return {
        "full_text_status": "authorized_pdf_unavailable",
        "access_classification": classification,
        "bot_challenge_encountered": challenge_seen,
        "oa_status": oa_status,
        "pmcid": pmcid,
        "oa_candidate_urls": oa_candidate_urls[:6],
        "http_statuses": sorted(errors),
        "transport_errors": transport_errors[:6],
        "open_access_lookup": oa_lookup,
        "attempted_urls": sorted(attempted),
    }


async def article_links(page, publisher=False):
    if publisher:
        scope = page
        metadata = await page.locator(
            'meta[name="citation_pdf_url" i], link[type="application/pdf"], '
            'a[href$=".pdf" i], a[href*="/pdfft" i], a[href*="/pdf?" i], a[href$="/pdf" i], '
            # DSpace 7（/server/api/core/bitstreams/<uuid>/content）、Pure、Worktribe 等
            # 机构库的下载形态：链接不一定以 .pdf 结尾。
            'a[href*="/bitstream" i], a[href*="/download" i], a[href*="download=1" i]'
        ).evaluate_all(
            "tags => tags.map(tag => tag.getAttribute('content') || tag.getAttribute('href'))"
        )
        pattern = r"\b(?:PDF|Download article|View PDF|Download PDF|Download full text)\b|下载全文|PDF下载"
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


def _chain_challenged(host: str, challenged_hosts: set[str],
                      redirect_hosts: dict[str, str]) -> str | None:
    """沿已观测到的跳转链（如 doi.org → linkinghub → sciencedirect）找被拦截的落点。"""
    seen: set[str] = set()
    target = host
    while (next_host := redirect_hosts.get(target)) and next_host not in seen:
        seen.add(next_host)
        target = next_host
        if target in challenged_hosts:
            return target
    return None


def _skip_blocked_host(url: str, challenged_hosts: set[str],
                       redirect_hosts: dict[str, str]) -> tuple[str | None, str]:
    """同一篇内已知被拦截的入口不再重复访问。

    返回 (跳过原因, 主机)；原因为 None 表示可以继续请求。跳转链可能有多跳，
    例如 doi.org → linkinghub.elsevier.com → www.sciencedirect.com，
    只看一跳会漏掉 doi.org 这个入口，导致同一堵墙被撞两次。
    """
    host = urlsplit(url).hostname or ""
    if host in challenged_hosts:
        return "skipped_challenged_host", host
    if target := _chain_challenged(host, challenged_hosts, redirect_hosts):
        return "skipped_challenged_redirect", target
    return None, host


async def save_pdf(page, record, destination, doi):
    if destination.is_file():
        return await resolve_full_text(record["title"], str(destination), doi)
    attempts = []
    tried = set()
    challenged_hosts: set[str] = set()
    challenge_blocked = False
    # 同一篇内对同一堵墙只撞一次：记录已解析的落地页、已知的重定向入口→目标映射。
    inspected: set[str] = set()
    redirect_hosts: dict[str, str] = {}

    async def read_body(response, attempt):
        try:
            return await asyncio.wait_for(response.body(), timeout=45)
        except (TimeoutError, asyncio.TimeoutError):
            attempt["result"] = "read_timeout"
            return None

    async def http_pdf(url, attempt):
        """慢链路兜底：直接用 httpx 流式取 PDF，避免浏览器请求管道整段卡死。"""
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(20, connect=15),
                                         headers=_HTTP_HEADERS) as client:
                async with asyncio.timeout(300):
                    async with client.stream("GET", url) as response:
                        if response.is_error:
                            return None
                        media = response.headers.get("content-type", "").lower()
                        if "pdf" not in media and "octet-stream" not in media:
                            return None
                        data = bytearray()
                        started = time.monotonic()
                        async for block in response.aiter_bytes():
                            data.extend(block)
                            if len(data) > MAX_PDF_BYTES:
                                return None
                            if len(data) < 128_000 and time.monotonic() - started > 25:
                                attempt["error"] = "SlowLink"
                                return None
                        if save_verified_pdf(bytes(data), record["title"], doi, destination):
                            attempt["result"] = "verified"
                            return {"full_text_status": "verified", "pdf_path": str(destination),
                                    "full_text_url": str(response.url), "publisher_attempts": attempts}
        except (httpx.HTTPError, TimeoutError, asyncio.TimeoutError) as error:
            attempt["error"] = type(error).__name__
        return None

    async def fetch(url, referer):
        host = urlsplit(url).hostname or ""
        if url in tried:
            return None, None
        reason, blocked_host = _skip_blocked_host(url, challenged_hosts, redirect_hosts)
        if reason:
            # linkinghub.elsevier.com → www.sciencedirect.com 这类固定跳转已被拦截，
            # 再次请求只会重复撞同一堵墙并把单篇耗时拖长。
            tried.add(url)
            attempts.append({"host": host, "url": url[:160], "result": reason,
                             "redirect_host": blocked_host})
            return None, None
        tried.add(url)
        attempt = {"host": host, "url": url[:160]}
        attempts.append(attempt)
        try:
            response = await page.request.get(url, headers={"Referer": referer}, timeout=25000)
        except (BrowserError, RuntimeError) as error:
            attempt["result"] = "request_failed"
            attempt["error"] = type(error).__name__
            return None, None
        try:
            tried.add(response.url)
            final_host = urlsplit(response.url).hostname or host
            attempt.update(http_status=response.status, host=final_host)
            if final_host != host:
                redirect_hosts[host] = final_host
                if final_host in challenged_hosts or _chain_challenged(final_host, challenged_hosts, redirect_hosts):
                    attempt["result"] = "skipped_challenged_host"
                    return None, None
            if not response.ok:
                attempt["result"] = "http_error"
                # 401/403/429 多半是 HTTP 指纹拦截，交给真实浏览器标签页再试一次。
                if response.status in (401, 403, 429):
                    return None, response.url
                return None, None
            media = response.headers.get("content-type", "").lower()
            disposition = response.headers.get("content-disposition", "").lower()
            size = response.headers.get("content-length", "")
            if ("pdf" in media or "octet-stream" in media or ".pdf" in disposition):
                if size.isdigit() and int(size) > MAX_PDF_BYTES:
                    attempt["result"] = "file_too_large"
                    return None, None
                data = await read_body(response, attempt)
                if data is None:
                    # 慢链路：换 httpx 流式重试一次。
                    if found := await http_pdf(response.url, attempt):
                        return found, None
                    attempt["result"] = attempt.get("result") or "read_failed"
                    return None, None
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

    async def inspect_in_tab(article_url, referer):
        nonlocal challenge_blocked
        key = article_url.split("#", 1)[0]
        if key in inspected:
            return None
        inspected.add(key)
        host = urlsplit(article_url).hostname or ""
        reason, blocked_host = _skip_blocked_host(article_url, challenged_hosts, redirect_hosts)
        if reason:
            attempts.append({"host": host, "url": article_url[:160], "result": reason,
                             "redirect_host": blocked_host})
            return None
        tab = await background_page(page.context)
        try:
            await tab.goto(article_url, referer=referer, wait_until="domcontentloaded", timeout=15000)
            await _wait_if_redirector(tab)
            final_host = urlsplit(tab.url).hostname or host
            if final_host != host:
                redirect_hosts[host] = final_host
            if final_host in challenged_hosts or _chain_challenged(final_host, challenged_hosts, redirect_hosts):
                attempts.append({"host": final_host, "url": tab.url[:160],
                                 "result": "skipped_challenged_host"})
                return None
            if await _is_challenge_page(tab):
                challenge_blocked = True
                challenged_hosts.add(final_host)
                attempts.append({"host": final_host, "url": tab.url[:160],
                                 "result": "bot_challenge_blocked"})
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
        # 在已认证的浏览器上下文里再试几个没试过的 OA 候选；被拦过的站点直接跳过，
        # 机构库落地页优先于出版商 DOI 入口（后者常常只是另一堵 Cloudflare 墙）。
        candidates = [u for u in (result.get("oa_candidate_urls") or [])
                      if u and u not in tried and urlsplit(u).scheme == "https"
                      and (urlsplit(u).hostname or "") not in challenged_hosts]
        candidates.sort(key=lambda u: (urlsplit(u).hostname or "").startswith(
            ("www.sciencedirect.com", "doi.org", "www.tandfonline.com", "link.springer.com")))
        for candidate in candidates[:4]:
            found, landing_url = await fetch(candidate, page.url)
            if found:
                return found
            if landing_url and urlsplit(landing_url).scheme == "https":
                if found := await inspect_in_tab(landing_url, page.url):
                    return found
        if challenge_blocked:
            result["bot_challenge_encountered"] = True
            # 已有开放获取候选时保留 oa_download_failed，别被出版社的人机校验结论掩盖。
            if not result.get("oa_candidate_urls"):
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
    directory.mkdir(parents=True, exist_ok=True)
    path = _existing_target(directory, record["title"], ".ris", None,
                            record["accession"]) or delivery_path(
        directory, record["title"], ".ris", accession=record["accession"])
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
        pdf_path = _existing_target(directory, record["title"], ".pdf", doi or None,
                                    record["accession"]) or delivery_path(
            directory, record["title"], ".pdf", doi, record["accession"])
        record.update(await save_pdf(page, record, pdf_path, doi))
    if collection and record.get("pdf_path") and record.get("ris_path"):
        from wos_archive import wos_archive
        source_url = record.get("full_text_url") or record["url"]
        record["archive"] = await wos_archive(str(path), record["pdf_path"], source_url, collection)
