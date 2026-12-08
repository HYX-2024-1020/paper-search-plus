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


_UNPAYWALL_EMAIL = os.getenv("UNPAYWALL_EMAIL", "paper-search-plus@users.noreply.github.com")
_PDF_URL_RE = re.compile(
    r"(?:\.pdf(?:[?#]|$)|(?:/pdf|/pdfft|/pdfdirect|/epdf|/stamp/stamp\.jsp|/stampPDF/getPDF\.jsp"
    r"|blobtype=pdf|pdf=render|type=printable)(?:[/?#&]|$)"
    r"|/bitstreams?/|/files/[^?#]+\.pdf|(?:[?&]download=1|/download(?:[/?#]|$)))",
    re.I,
)
_ARXIV_ID_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/([A-Za-z0-9.\-/]+?)(?:\.pdf)?(?:[?#]|$)", re.I)
_ARXIV_DOI_RE = re.compile(r"^10\.48550/arxiv\.([A-Za-z0-9.\-]+)$", re.I)
_FREE_LINK_HINT_RE = re.compile(
    r"free|open\s*access|repository|pubmed\s*central|pmc|arxiv|zenodo|bitstream|\.pdf\b|pdfdirect|ptpmcrender",
    re.I,
)
_CHALLENGE_PRONE_HOSTS = (
    "www.sciencedirect.com", "sciencedirect.com", "doi.org", "dx.doi.org",
    "linkinghub.elsevier.com", "www.tandfonline.com", "academic.oup.com",
    "link.springer.com", "onlinelibrary.wiley.com",
)


def _derived_pdf_urls(url: str | None) -> list[str]:
    """从已知学术站点的落地页或 DOI URL 推导直接 PDF 链接。"""
    if not url:
        return []
    derived: list[str] = []
    if match := _ARXIV_ID_RE.search(url):
        derived.append(f"https://arxiv.org/pdf/{match.group(1)}.pdf")
    if "onlinelibrary.wiley.com/doi/" in url and "/doi/pdfdirect/" not in url:
        if match := re.search(r"(https://onlinelibrary\.wiley\.com/doi/)(?:full/|abs/|epdf/|pdf/)?(10\.\d+/[^?#]+)", url):
            derived.append(f"{match.group(1)}pdfdirect/{match.group(2)}")
    if "link.springer.com/article/" in url:
        if match := re.search(r"https://link\.springer\.com/article/(10\.\d+/[^?#]+)", url):
            derived.append(f"https://link.springer.com/content/pdf/{match.group(1).rstrip('/')}.pdf")
    if "nature.com/articles/" in url and not url.rstrip("/").endswith(".pdf"):
        if match := re.search(r"(https://www\.nature\.com/articles/[A-Za-z0-9._\-]+)", url):
            derived.append(f"{match.group(1)}.pdf")
    if "frontiersin.org/articles/" in url and "/full" in url:
        derived.append(re.sub(r"/full(?:[?#].*)?$", "/pdf", url))
    return derived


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
        elif tag in ("iframe", "embed", "object"):
            src = (fields.get("src") or fields.get("data") or "").strip()
            media = (fields.get("type") or "").lower()
            if src and not src.startswith(("javascript:", "about:", "data:")):
                if "pdf" in media or _PDF_URL_RE.search(src):
                    if self._same_site(src):
                        self.links.append(src)
                    elif resolved := urljoin(self.base_url, src):
                        if resolved not in self.external_links:
                            self.external_links.append(resolved)
        elif tag == "a":
            href = (fields.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                return
            if _PDF_URL_RE.search(href):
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


_TITLE_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "via", "using",
    "based", "over", "under", "between", "through", "towards", "toward", "about",
    "its", "their", "our", "are", "was", "were", "all", "you", "need",
})


def _canonical_attempt_key(url: str) -> str:
    """对同源等价 URL（如 arxiv.org/pdf/<id> 与 .pdf）归一化，避免重复下载大文件。"""
    if match := _ARXIV_ID_RE.search(url):
        return f"https://arxiv.org/pdf/{match.group(1).lower()}"
    return url


def _title_tokens(text: str) -> list[str]:
    cleaned = unicodedata.normalize("NFKC", text or "").replace("\u00ad", "").casefold()
    words = re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", cleaned)
    return [w for w in words if w not in _TITLE_STOPWORDS]


def pdf_matches(data, title, doi=None):
    if not data.startswith(b"%PDF-"):
        return False
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if doc.page_count == 0:
            return False
        # 机构库或出版商 PDF 常在第 1 页加封面/版权声明页，核验前 2 页以防误拒合法全文。
        front = "\n".join(doc[i].get_text() for i in range(min(2, doc.page_count)))
    front = front.replace("\u00ad", "")
    def normalize(value):
        return re.sub(r"\W+", "", unicodedata.normalize("NFKC", value).casefold())
    normalized_title = normalize(title)
    clean_doi = _clean_doi(doi)
    if ((bool(normalized_title) and normalized_title in normalize(front))
            or bool(clean_doi and re.search(re.escape(clean_doi) + r"(?=\s|$|[.,;:)\]>，。；）](?:\s|$))",
                                            unicodedata.normalize("NFKC", front), re.IGNORECASE))):
        return True
    # 预印本（arXiv 等）与正式发表版偶有增删副词/副标题的微调：
    # 仅在标题+摘要头部区域做高阈值实义词核验，避开正文参考文献区误匹配。
    title_words = list(dict.fromkeys(_title_tokens(title)))
    if len(title_words) >= 4:
        header_tokens = set(_title_tokens(front[:1000]))
        matched = [w for w in title_words if w in header_tokens]
        lead = title_words[:4]
        lead_hits = sum(1 for w in lead if w in header_tokens)
        if len(matched) / len(title_words) >= 0.75 and lead_hits >= 3:
            return True
    return False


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
            canon = _canonical_attempt_key(url) if url else ""
            if not url or url in attempted or canon in attempted or urlsplit(url).scheme != "https" or depth > 2:
                return None
            attempted.add(url)
            attempted.add(canon)
            html_page = False
            try:
                async with client.stream("GET", url) as response:
                    if response.is_error:
                        errors.add(response.status_code)
                        return None
                    final_url = str(response.url)
                    attempted.add(final_url)
                    attempted.add(_canonical_attempt_key(final_url))
                    if "error429" in final_url.lower():
                        errors.add(429)
                        return None
                    content_type = response.headers.get("content-type", "").lower()
                    html_page = landing and "html" in content_type
                    if not html_page and "pdf" not in content_type and "octet-stream" not in content_type:
                        # 既不是落地页也不是 PDF，直接放弃，避免对错误内容长时间流式读取。
                        return None
                    # 落地页 75 秒足够；PDF 允许可配置预算（默认 180 秒），并用持续低速看门狗兜底。
                    pdf_budget = int(os.getenv("PSP_PDF_TIMEOUT", "180"))
                    budget = 90 if html_page else pdf_budget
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
                            # 慢链路看门狗：前 25 秒不足 128KB，或 60 秒后平均速率仍低于 15KB/s，
                            # 提前放弃并切换下一 OA 源（如 Springer/OSTI），避免单篇拖住整条流水线。
                            elapsed = time.monotonic() - started
                            if not html_page and (
                                (elapsed > 25 and len(data) < 128_000)
                                or (elapsed > 60 and len(data) / elapsed < 15_360)
                            ):
                                transport_errors.append(
                                    f"SlowLink: {(urlsplit(url).hostname or url)} {int(elapsed)} 秒仅收到 {len(data) // 1024}KB")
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
                        # citation_pdf_url / iframe / 同域 bitstream 优先；跨域参考文献链接不再尝试。
                        for link in dict.fromkeys(parser.links + parser.body_links[:6]):
                            if not link:
                                continue
                            resolved = _site_download_link(str(response.url), link)
                            for candidate in dict.fromkeys(_derived_pdf_urls(resolved) + [resolved]):
                                # IEEE stamp.jsp / Wiley epdf 等 PDF 壳页本身是 HTML，需要允许 landing=True 解析内嵌 iframe。
                                is_shell = bool(re.search(r"/stamp/stamp\.jsp|/doi/epdf/", candidate, re.I))
                                if found := await attempt(candidate, landing=is_shell, depth=depth + 1):
                                    return found
                        return None
                    if len(data) <= MAX_PDF_BYTES and save_verified_pdf(bytes(data), title, doi, destination):
                        return {"full_text_status": "verified", "pdf_path": str(destination),
                                "full_text_url": str(response.url), "verification_basis": "first_page_title_or_doi"}
                    if data.startswith(b"%PDF-"):
                        transport_errors.append(f"IdentityMismatch: {(urlsplit(str(response.url)).hostname or url)}")
            except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                transport_errors.append(f"{type(error).__name__}: {str(error)[:100]}")
                # 偶发 TCP/TLS 建连抖动：允许本轮内退避 1 秒重试一次（非死循环）。
                if depth == 0:
                    attempted.discard(url)
                    attempted.discard(canon)
                    await asyncio.sleep(1.0)
                    return await attempt(url, landing=landing, depth=depth + 1)
                return None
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
        for derived in _derived_pdf_urls(publisher_url):
            if result := await attempt(derived):
                return result

        def _norm_title(value: str | None) -> str:
            return re.sub(r"\W+", "", unicodedata.normalize("NFKC", value or "").casefold())

        oa_lookup = "doi_missing"
        locations = []
        if doi:
            # 1) arXiv DOI 直推：10.48550/arXiv.<id> 直接取官方 PDF，免去外部查询。
            if arxiv_doi := _ARXIV_DOI_RE.match(doi):
                arxiv_pdf = f"https://arxiv.org/pdf/{arxiv_doi.group(1)}.pdf"
                is_oa = True
                oa_status = "green"
                _record_oa_candidate(arxiv_pdf)
                if result := await attempt(arxiv_pdf):
                    return result

            # 2) OpenAlex by exact DOI
            try:
                response = await client.get("https://api.openalex.org/works/https://doi.org/" + quote(doi, safe="/"))
                response.raise_for_status()
                work = response.json()
                locations = work.get("locations") or []
                oa_info = work.get("open_access") or {}
                is_oa = is_oa or bool(oa_info.get("is_oa"))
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
        else:
            # 无 DOI 时通过 OpenAlex 精确题名反查（只接受归一化题名完全一致的记录）。
            try:
                response = await client.get(
                    "https://api.openalex.org/works",
                    params={"search": title, "per-page": "5"},
                    timeout=10,
                )
                response.raise_for_status()
                target_norm = _norm_title(title)
                for work in (response.json() or {}).get("results") or []:
                    if not isinstance(work, dict):
                        continue
                    if _norm_title(work.get("title")) != target_norm:
                        continue
                    found_doi = _clean_doi(work.get("doi"))
                    if found_doi and re.fullmatch(r"10\.\d+/\S+", found_doi):
                        doi = found_doi
                    locations = work.get("locations") or []
                    oa_info = work.get("open_access") or {}
                    is_oa = bool(oa_info.get("is_oa"))
                    oa_status = oa_info.get("oa_status") or ("oa" if is_oa else "closed")
                    raw_pmcid = (work.get("ids") or {}).get("pmcid") or ""
                    if match := re.search(r"(PMC\d+)", str(raw_pmcid), re.I):
                        pmcid = match.group(1).upper()
                    oa_lookup = "title_matched"
                    break
            except (httpx.HTTPError, KeyError, ValueError):
                oa_lookup = "title_lookup_failed"

        oa_direct_pdfs: list[str] = []
        if is_oa and doi and doi.startswith("10.1007/"):
            springer_pdf = f"https://link.springer.com/content/pdf/{doi}.pdf"
            _record_oa_candidate(springer_pdf)
            oa_direct_pdfs.append(springer_pdf)
        for location in locations:
            if location.get("is_oa"):
                is_oa = True
                if pdf_u := location.get("pdf_url"):
                    _record_oa_candidate(pdf_u)
                    oa_direct_pdfs.append(pdf_u)
                for derived in _derived_pdf_urls(location.get("landing_page_url")):
                    _record_oa_candidate(derived)
                    oa_direct_pdfs.append(derived)
        # 高速出版商 OA 直链（Springer/Cambridge/MDPI/Frontiers 等）优先于易慢速的 arXiv，
        # 容易触发 Cloudflare 校验的出版商主域排最后。
        def _pdf_priority(u: str) -> int:
            host = (urlsplit(u).hostname or "").casefold()
            if host in _CHALLENGE_PRONE_HOSTS and host != "link.springer.com":
                return 2
            if host.endswith("arxiv.org"):
                return 1
            return 0
        for pdf_u in sorted(dict.fromkeys(oa_direct_pdfs), key=_pdf_priority):
            if result := await attempt(pdf_u):
                return result
        for location in locations:
            if location.get("is_oa"):
                land_u = location.get("landing_page_url")
                if not pmcid and land_u and (match := re.search(r"\b(PMC\d+)\b", land_u, re.I)):
                    pmcid = match.group(1).upper()
                _record_oa_candidate(land_u)
                if result := await attempt(land_u, landing=True):
                    return result

        if doi:
            # 3) Unpaywall API: 补充 OpenAlex 尚未收录或滞后的出版商/机构库 OA PDF。
            try:
                upw = await client.get(
                    "https://api.unpaywall.org/v2/" + quote(doi, safe="/"),
                    params={"email": _UNPAYWALL_EMAIL},
                    timeout=10,
                )
                if upw.status_code == 200:
                    upw_data = upw.json() or {}
                    if upw_data.get("is_oa"):
                        is_oa = True
                        if oa_status in {"unknown", "closed"}:
                            oa_status = upw_data.get("oa_status") or "oa"
                    upw_locs = []
                    if best := upw_data.get("best_oa_location"):
                        upw_locs.append(best)
                    upw_locs.extend(upw_data.get("oa_locations") or [])
                    for loc in upw_locs:
                        if not isinstance(loc, dict):
                            continue
                        for pdf_u in dict.fromkeys(
                            [loc.get("url_for_pdf")] + _derived_pdf_urls(loc.get("url_for_landing_page"))
                        ):
                            _record_oa_candidate(pdf_u)
                            if result := await attempt(pdf_u):
                                return result
                    for loc in upw_locs:
                        if not isinstance(loc, dict):
                            continue
                        land_u = loc.get("url_for_landing_page")
                        if not pmcid and land_u and (match := re.search(r"\b(PMC\d+)\b", land_u, re.I)):
                            pmcid = match.group(1).upper()
                        _record_oa_candidate(land_u)
                        if result := await attempt(land_u, landing=True):
                            return result
            except (httpx.HTTPError, ValueError):
                pass

            # 4) Semantic Scholar Graph API: 直接给出 openAccessPdf 与 ArXiv / PMC ID。
            try:
                s2 = await client.get(
                    "https://api.semanticscholar.org/graph/v1/paper/DOI:" + quote(doi, safe="/"),
                    params={"fields": "openAccessPdf,externalIds"},
                    timeout=10,
                )
                if s2.status_code == 200:
                    s2_data = s2.json() or {}
                    ext_ids = s2_data.get("externalIds") or {}
                    if ext_ids.get("PubMedCentral") and not pmcid:
                        raw_pmc = str(ext_ids["PubMedCentral"]).strip()
                        pmcid = raw_pmc.upper() if raw_pmc.upper().startswith("PMC") else f"PMC{raw_pmc}"
                    if arxiv_id := ext_ids.get("ArXiv"):
                        arxiv_pdf = f"https://arxiv.org/pdf/{str(arxiv_id).strip()}.pdf"
                        is_oa = True
                        if oa_status in {"unknown", "closed"}:
                            oa_status = "green"
                        _record_oa_candidate(arxiv_pdf)
                        if result := await attempt(arxiv_pdf):
                            return result
                    oa_pdf = (s2_data.get("openAccessPdf") or {}).get("url")
                    if oa_pdf:
                        is_oa = True
                        if oa_status in {"unknown", "closed"}:
                            oa_status = "oa"
                        _record_oa_candidate(oa_pdf)
                        if result := await attempt(oa_pdf):
                            return result
                        if result := await attempt(oa_pdf, landing=True):
                            return result
            except (httpx.HTTPError, ValueError):
                pass

            # 5) Official Europe PMC REST API: discovers OA PMCID & repository PDF/HTML links by exact DOI.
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
                        oa_pdf_urls.insert(0, f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf")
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

            # 6) 若任一上游已查出 PMCID，补试 Europe PMC 官方 PDF 渲染直链。
            if pmcid:
                epmc_render = f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf"
                _record_oa_candidate(epmc_render)
                if result := await attempt(epmc_render):
                    return result

            # 7) OSTI exposes accepted manuscripts and publisher copies by exact DOI.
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

            # 8) Crossref metadata PDF links (publisher-declared direct PDF / TDM URLs).
            try:
                cr = await client.get(
                    "https://api.crossref.org/works/" + quote(doi, safe="/"),
                    timeout=8,
                )
                if cr.status_code == 200:
                    cr_links = ((cr.json() or {}).get("message") or {}).get("link") or []
                    for link in cr_links:
                        if not isinstance(link, dict):
                            continue
                        ctype = (link.get("content-type") or "").lower()
                        href = link.get("URL") or ""
                        if href and ("pdf" in ctype or _PDF_URL_RE.search(href)):
                            if result := await attempt(href):
                                return result
            except (httpx.HTTPError, ValueError):
                pass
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
            'a[href*="/pdfdirect/" i], a[href*="/epdf/" i], a[href*="/stamp/stamp.jsp" i], '
            'a[href*="type=printable" i], '
            # DSpace 7（/server/api/core/bitstreams/<uuid>/content）、Pure、Worktribe 等
            # 机构库的下载形态：链接不一定以 .pdf 结尾。
            'a[href*="/bitstream" i], a[href*="/download" i], a[href*="download=1" i]'
        ).evaluate_all(
            "tags => tags.map(tag => tag.getAttribute('content') || tag.getAttribute('href'))"
        )
        # 嵌入式 PDF 壳页（IEEE stamp.jsp、部分机构库与在线阅读器）把真实 PDF 放在 iframe/embed/object 里。
        embedded = await page.locator(
            'iframe[src], embed[src], object[data]'
        ).evaluate_all(
            """tags => tags.map(tag => ({
                src: tag.getAttribute('src') || tag.getAttribute('data') || '',
                type: (tag.getAttribute('type') || '').toLowerCase()
            }))"""
        )
        embed_urls = [
            item["src"] for item in embedded
            if item.get("src") and not item["src"].startswith(("javascript:", "about:", "data:"))
            and ("pdf" in item.get("type", "") or _PDF_URL_RE.search(item["src"]))
        ]
        pattern = r"\b(?:PDF|Download article|View PDF|Download PDF|Download full text)\b|下载全文|PDF下载"
        urls = await scope.get_by_role("link", name=re.compile(pattern, re.I)).evaluate_all(
            "links => links.map(link => link.getAttribute('href'))"
        )
        raw_targets = []
        for link in metadata + embed_urls + urls:
            if not link or link.startswith("#"):
                continue
            resolved = urljoin(page.url, link)
            raw_targets.extend(_derived_pdf_urls(resolved))
            raw_targets.append(resolved)
        return list(dict.fromkeys(url for url in raw_targets if urlsplit(url).scheme == "https"))

    # WoS 详情页：除 app-full-record-links 外，Angular Material 展开的 Full Text Options 菜单
    # 渲染在 .cdk-overlay-pane 下，必须一并采集；免费/开放/机构库入口优先排在普通出版商前。
    pattern = re.compile(
        r"^Full Text$|Full Text (?:at|from) Publisher|View at Publisher|Publisher Full Text|"
        r"Full Text Options|Find It|View PDF|Download PDF|Free Full Text|"
        r"Free (?:Published|Accepted|Submitted) Article|View Free Full Text|PubMed Central|"
        r"Open Access|Repository",
        re.I,
    )
    entries = await page.evaluate("""() => {
        const scopes = [
            ...document.querySelectorAll('app-full-record-links'),
            ...document.querySelectorAll('.cdk-overlay-pane'),
        ];
        const out = [];
        for (const root of scopes) {
            for (const a of root.querySelectorAll('a[href]')) {
                const href = (a.getAttribute('href') || '').trim();
                const text = (a.innerText || a.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                if (href && !href.startsWith('#') && !href.startsWith('javascript:')) {
                    out.push({href, text});
                }
            }
        }
        return out;
    }""")
    free_targets: list[str] = []
    other_targets: list[str] = []
    for item in entries:
        text = item.get("text") or ""
        href = item.get("href") or ""
        if not pattern.search(text) and not _PDF_URL_RE.search(href):
            continue
        resolved = urljoin(page.url, href)
        if urlsplit(resolved).scheme != "https":
            continue
        if _FREE_LINK_HINT_RE.search(text) or _FREE_LINK_HINT_RE.search(resolved):
            free_targets.append(resolved)
        else:
            other_targets.append(resolved)
    return list(dict.fromkeys(free_targets + other_targets))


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

    async def _download_via_tab(tab, pdf_url, referer):
        """当 page.request.get 遇到 401/403/429 或 PDF 壳页（如 IEEE stamp.jsp）时，用真实浏览器标签页接管下载。"""
        nonlocal challenge_blocked
        host = urlsplit(pdf_url).hostname or ""
        reason, blocked_host = _skip_blocked_host(pdf_url, challenged_hosts, redirect_hosts)
        if reason:
            attempts.append({"host": host, "url": pdf_url[:160], "result": reason,
                             "redirect_host": blocked_host})
            return None
        try:
            async with tab.expect_download(timeout=15000) as pending:
                try:
                    await tab.goto(pdf_url, referer=referer, wait_until="domcontentloaded", timeout=15000)
                except BrowserError:
                    # 浏览器触发附件下载时 goto 常抛出 "Download is starting"，属于正常现象。
                    pass
            download = await pending.value
            with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
                tmp_file = Path(staging) / "downloaded.pdf"
                await download.save_as(tmp_file)
                data = tmp_file.read_bytes()
            if len(data) <= MAX_PDF_BYTES and save_verified_pdf(data, record["title"], doi, destination):
                attempts.append({"host": host, "url": pdf_url[:160], "result": "verified_via_browser_download"})
                return {"full_text_status": "verified", "pdf_path": str(destination),
                        "full_text_url": download.url or pdf_url, "publisher_attempts": attempts}
            attempts.append({"host": host, "url": pdf_url[:160], "result": "pdf_identity_unverified"})
            return None
        except BrowserTimeout:
            # 没有直接触发文件下载：可能是 HTML PDF 壳页（如 IEEE stamp.jsp 含 iframe）或人机校验页。
            final_host = urlsplit(tab.url).hostname or host
            if final_host != host:
                redirect_hosts[host] = final_host
            if await _is_challenge_page(tab):
                challenge_blocked = True
                challenged_hosts.add(final_host)
                attempts.append({"host": final_host, "url": tab.url[:160], "result": "bot_challenge_blocked"})
                return None
            for nested_url in (await article_links(tab, publisher=True))[:3]:
                if nested_url == pdf_url or nested_url in tried:
                    continue
                found, _ = await fetch(nested_url, tab.url)
                if found:
                    return found
        except BrowserError:
            pass
        return None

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
            for pdf_url in (await article_links(tab, publisher=True))[:6]:
                result, fallback_url = await fetch(pdf_url, tab.url)
                if result:
                    return result
                if fallback_url and urlsplit(fallback_url).scheme == "https":
                    if found := await _download_via_tab(tab, fallback_url, tab.url):
                        return found
        except BrowserError:
            attempts.append({"host": urlsplit(article_url).hostname, "result": "navigation_failed"})
        finally:
            if not tab.is_closed():
                try:
                    await tab.close()
                except Exception:
                    pass
        return None

    urls = await article_links(page)
    # 即使主区域已有出版商链接，也展开 Full Text Options 菜单以捕获隐藏的免费/机构库/PMC 入口。
    try:
        menu = page.locator("app-full-record-links").get_by_role(
            "button", name=re.compile(r"^(?:Full Text|Full Text Options|Free Full Text|View Full Text)$", re.I)
        ).first
        if await menu.count():
            try:
                await menu.click(timeout=4000)
                await asyncio.sleep(0.3)
                urls = list(dict.fromkeys(await article_links(page) + urls))
            finally:
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
    except (BrowserError, TypeError, AttributeError):
        pass
    urls = urls[:6]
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
        # 机构库/arXiv/Europe PMC 优先于容易触发人机校验的出版商主域。
        candidates = [u for u in (result.get("oa_candidate_urls") or [])
                      if u and u not in tried and urlsplit(u).scheme == "https"
                      and (urlsplit(u).hostname or "") not in challenged_hosts]
        candidates.sort(key=lambda u: (urlsplit(u).hostname or "").casefold() in _CHALLENGE_PRONE_HOSTS)
        for candidate in candidates[:6]:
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
