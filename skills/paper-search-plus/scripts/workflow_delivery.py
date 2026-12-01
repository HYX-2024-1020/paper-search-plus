"""Publish reviewed bibliographic evidence and reconcile local files and Zotero."""

from contextlib import AsyncExitStack
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import pymupdf

from provider import INTERACTIVE_WAIT, PAUSED, connect, finish_cnki_login, invoke, retry_after
from wos_delivery import delivery_stem, pdf_matches

ARCHIVE_FIELDS = ("title", "authors", "year", "source", "url", "item_type", "doi", "abstract",
                  "volume", "issue", "pages")
RIS_TYPES = {"journalArticle": "JOUR", "conferencePaper": "CONF", "thesis": "THES", "preprint": "UNPB"}
FULL_TEXT_STATUS = {
    "full_text_unavailable": "尚未取得可核验的授权全文",
    "verification_required": "等待站点人工验证",
    "cnki_waiting_on_previous_record": "等待知网恢复",
    "wos_waiting_on_previous_record": "等待 WoS 恢复",
    "institutional_login_pending": "等待机构登录",
    "cnki_login_pending": "等待知网机构登录",
    "rate_limited": "站点限流，待续办",
}


def text_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                            dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
        except BaseException:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def record_id(paper):
    title = re.sub(r"\W", "", paper["title"].casefold())
    return (paper.get("doi") or "").casefold() or f"{title}:{paper['year']}"


def ris(paper):
    citation = [("TY", RIS_TYPES[paper["item_type"]]), ("TI", paper["title"])]
    citation.extend(("AU", name) for name in paper["authors"])
    citation.extend((tag, paper.get(key)) for tag, key in
                    (("PY", "year"), ("T2", "source"), ("DO", "doi"), ("UR", "url"),
                     ("VL", "volume"), ("IS", "issue"), ("AB", "abstract")))
    if pages := paper.get("pages"):
        citation.extend(zip(("SP", "EP"), re.split(r"[–—-]", pages, maxsplit=1)))
    elif number := paper.get("article_number"):
        citation.append(("SP", number))
    return "".join(f"{tag}  - {' '.join(str(value).split())}\n" for tag, value in citation if value) + "ER  - \n"


def source_metadata(report):
    records = {}
    for name, block in report.get("search", {}).items():
        for query in block.get("queries", {}).values():
            result = query.get("result", {})
            for row in result.get("papers", []):
                if not row.get("url"):
                    continue
                meta = records.setdefault((name, row["url"]), {"sources": [], "date": None})
                if name == "cnki":
                    authority = row.get("source_category")
                    if not authority and (result.get("source_filter") or {}).get("status") == "confirmed":
                        authority = result["source_filter"]["label"]
                    if authority:
                        meta["sources"].append(f"知网来源类别 {authority}")
                elif name == "wos":
                    authority = row.get("source_index") or result.get("source_index")
                    if authority:
                        meta["sources"].append(f"WoS 核心合集索引 {authority}")
                meta["date"] = row.get("publication_date") or meta["date"]
    return records


def inventory(report, directory):
    selection, items = report["selection"], report["delivery"]
    lines = [f"# {selection['topic']}", "", selection["question"], "", selection["criteria"], ""]
    directions = report.get("plan", {}).get("directions") or selection.get("directions", [])
    if directions:
        lines.extend(["## 方向覆盖", "", "| 方向 | 知网入选 | WoS 入选 | 去重入选 | 核验全文 |",
                      "| --- | ---: | ---: | ---: | ---: |"])
        for direction in directions:
            group = [paper for paper in selection["selected"] if direction in paper.get("directions", [])]
            cnki = sum("cnki" in paper["database_urls"] for paper in group)
            wos = sum("wos" in paper["database_urls"] for paper in group)
            downloaded = sum(items[record_id(paper)].get("full_text", {}).get("status") == "verified" for paper in group)
            lines.append(f"| {direction} | {cnki} | {wos} | {len(group)} | {downloaded} |")
        lines.extend(["", "一篇论文可以覆盖多个方向，题录与全文按篇去重。", ""])
    if report.get("search"):
        lines.extend(["## 检索记录概览", "",
                      "| 来源与检索轮 | 页面命中 | 候选读取 | 硬筛选后可用 | 返回 | 样本排序 |",
                      "| --- | ---: | ---: | ---: | ---: | --- |"])
        order_label = {"contradicted": "样本矛盾", "consistent_in_sample": "样本一致",
                       "insufficient_evidence": "证据不足", "not_measurable": "相关性排序"}
        for name, block in report["search"].items():
            for key, query in block.get("queries", {}).items():
                result = query.get("result")
                if result is None:
                    continue
                values = [result.get(field, "—") for field in ("site_total", "candidates_read", "eligible_count")]
                order = result.get("sort_observed", {}).get("status")
                lines.append(f"| {name} · {key} | {' | '.join(str(x) if x is not None else '—' for x in values)}"
                             f" | {len(result.get('papers', []))} | {order_label.get(order, query['state'])} |")
        lines.extend(["", "各轮可能返回同一篇论文。命中数取自页面，可用数仅覆盖实际读取的候选。", "",
                      "[完整检索与续办记录](search-report.json)", ""])
    entries = []
    source_evidence = source_metadata(report)
    for paper in selection["selected"]:
        item = items[record_id(paper)]
        metadata = [source_evidence.get(pair, {}) for pair in paper["database_urls"].items()]
        filters = list(dict.fromkeys(value for meta in metadata for value in meta.get("sources", [])))
        candidates = [str(meta["date"]) for meta in metadata if meta.get("date")]
        publication = paper.get("publication_date") or next(
            (date for date in candidates if str(paper["year"]) in date), paper["year"]
        )
        lines.extend([
            f"## {paper['title']}", "",
            f"{paper['source']} · {paper['year']} · {paper['type_label']} · "
            f"{' / '.join(paper['database_urls'])}", "",
            f"- **来源类别与索引**　{'、'.join(filters) or paper.get('authority') or '题录未确认'}",
            f"- **发表时间**　{publication}",
            f"- DOI　{paper.get('doi') or '未核实'}",
            f"- RIS　[单篇题录]({quote(item['ris_path'])})",
        ])
        if paper.get("directions"):
            lines.append(f"- 方向　{'、'.join(paper['directions'])}")
        if paper.get("reason"):
            lines.append(f"- 入选依据　{paper['reason']}")
        if path := item.get("full_text", {}).get("path"):
            lines.append(f"- 全文　[已核验原文]({quote(Path(path).relative_to(directory).as_posix())})")
        else:
            status = item.get("full_text", {}).get("status", "待办")
            lines.append(f"- 全文　{FULL_TEXT_STATUS.get(status, status)}")
        if archive := item.get("archive"):
            lines.append(f"- Zotero　{archive.get('item_key') or archive.get('status') or '待确认'}")
        lines.append(f"- [出版记录]({paper['url']})")
        lines.extend([f"- [{name} 原始记录]({url})" for name, url in paper["database_urls"].items()])
        lines.append("")
        entries.append(ris(paper))
    if selection.get("excluded"):
        lines.extend(["## 排除记录", ""])
        lines.extend(f"- {paper['title']}。{paper['reason']}" for paper in selection["excluded"])
    text_file(directory / "文献清单.md", "\n".join(lines) + "\n")
    text_file(directory / "文献题录.ris", "\n".join(entries))


def verified(path, paper, directory):
    if not path:
        return False
    try:
        path = Path(path).resolve()
        return (path.is_relative_to(directory) and path.is_file()
                and pdf_matches(path.read_bytes(), paper["title"], paper.get("doi")))
    except (OSError, pymupdf.FileDataError, RuntimeError, IndexError):
        return False


async def download(paper, source_dir, provider_call, paused):
    record = {key: paper[key] for key in ARCHIVE_FIELDS if paper.get(key) is not None}
    attempts = []

    async def attempt(name, action, params):
        result = await provider_call(name, action, params)
        if name == "cnki":
            async def call_cnki(operation, payload):
                return await provider_call(name, operation, payload)
            result = await finish_cnki_login(action, params, result, call_cnki)
        if name == "wos" and action == "search" and (rows := result.get("papers")):
            result = rows[0]
            if path := result.get("ris_path"):
                native = Path(path).resolve()
                if native.parent == source_dir and native.is_file():
                    destination = source_dir.parent / "ris" / "native" / native.name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(native, destination)
                    result["ris_path"] = str(destination)
        status = result.get("full_text_status") or result.get("status") or (
            "downloaded" if result.get("success") else "download_unavailable"
        )
        result["status"] = status
        path = result.get("pdf_path") or result.get("file_path")
        if path and verified(path, paper, source_dir):
            return {"status": "verified", "path": path, "url": result.get("full_text_url") or
                    paper["database_urls"].get(name) or paper["url"], "attempts": attempts + [result]}
        if path:
            result["verification"] = "first_page_identity_unverified"
        attempts.append(result)
        if status in PAUSED:
            paused.add(name)
        return None

    source_dir.mkdir(parents=True, exist_ok=True)
    result = await attempt("wos", "reuse_zotero_full_text", {"record": record, "output_dir": str(source_dir)})
    if result:
        return result
    public = {"title": paper["title"], "doi": paper.get("doi"), "output_dir": str(source_dir)}
    if paper.get("pdf_url"):
        public["publisher_url"] = paper["pdf_url"]
        result = await attempt("wos", "resolve_full_text", public)
        if result:
            return result
    cnki_status = None
    if url := paper["database_urls"].get("cnki"):
        if "cnki" not in paused:
            result = await attempt("cnki", "download", {"detail_url": url, "title": paper["title"],
                                                       "output_dir": str(source_dir), "captcha_wait": INTERACTIVE_WAIT})
            if result:
                return result
            cnki_status = attempts[-1]
        else:
            cnki_status = {"status": "cnki_waiting_on_previous_record"}
    wos_status = None
    if match := re.search(r"/full-record/(WOS:\d+)$", paper["database_urls"].get("wos", "")):
        if "wos" not in paused:
            result = await attempt("wos", "search", {"query": match[1], "field": "UT", "max_results": 1,
                                                       "output_dir": str(source_dir), "full_text": True,
                                                       "login_wait": INTERACTIVE_WAIT})
            if result:
                return result
            wos_status = attempts[-1]
        else:
            wos_status = {"status": "wos_waiting_on_previous_record"}
    if not paper.get("pdf_url") and paper.get("doi") and not (wos_status or {}).get("open_access_lookup"):
        result = await attempt("wos", "resolve_full_text", public)
        if result:
            return result
    for name, status in (("cnki", cnki_status), ("wos", wos_status)):
        if status and status["status"] in PAUSED | {"cnki_waiting_on_previous_record", "wos_waiting_on_previous_record"}:
            return {"status": status["status"], "retry_at": retry_after(status), "retry_provider": name,
                    "attempts": attempts}
    return {"status": "full_text_unavailable", "attempts": attempts}


async def deliver(selection, report, directory, project, config_path, providers, save, retry_missing=False):
    papers = selection["selected"]
    if not papers or not selection["question"].strip() or not selection["criteria"].strip():
        raise ValueError("A bibliographic selection, search question and criteria are required")
    directions = report.get("plan", {}).get("directions") or selection.get("directions", [])
    ids = set()
    titles = set()
    for paper in papers:
        identity = record_id(paper)
        title_year = (re.sub(r"\W", "", paper["title"].casefold()), paper["year"])
        if identity in ids or title_year in titles:
            raise ValueError("Merge duplicate papers and retain all database URLs before delivering")
        if (any(not str(paper.get(key) or "").strip() for key in ("title", "source", "type_label", "url"))
                or not paper.get("database_urls") or not paper.get("authors")
                or paper.get("item_type") not in RIS_TYPES or not isinstance(paper.get("year"), int)):
            raise ValueError(f"Missing bibliographic metadata for {paper['title']}")
        if directions and (not paper.get("directions") or set(paper["directions"]) - set(directions)):
            raise ValueError(f"Assign {paper['title']} to at least one declared direction")
        ids.add(identity)
        titles.add(title_year)
    old_selection = {record_id(paper): paper for paper in report.get("selection", {}).get("selected", [])}
    report["selection"] = selection
    old_items = report.get("delivery", {})
    items = report["delivery"] = {record_id(paper): old_items.get(record_id(paper), {}) for paper in papers}
    source_dir = directory / "sources"
    for paper in papers:
        item = items[record_id(paper)]
        stem = delivery_stem(paper["title"], paper.get("doi") or sha256(record_id(paper).encode()).hexdigest())
        target = directory / "ris" / (stem + ".ris")
        text_file(target, ris(paper))
        item["ris_path"] = target.relative_to(directory).as_posix()
    save()
    inventory(report, directory)

    async with AsyncExitStack() as stack:
        sessions = {}
        failures = {}

        async def provider_call(name, action, params):
            spec = providers[name]
            if name not in sessions and name not in failures:
                try:
                    sessions[name] = await stack.enter_async_context(connect(spec["server"], project, config_path))
                except (ExceptionGroup, OSError, RuntimeError, ValueError) as error:
                    failures[name] = str(error)
            if name in failures:
                return {"status": "provider_unavailable", "message": failures[name]}
            return await invoke(sessions[name], spec["operations"], action, params)

        previous_archive = report.get("zotero", {})
        archive = report["zotero"] = {"status": "disabled"} if selection.get("archive") is False else {}
        async def archive_items():
            pending = []
            collection = selection.get("collection_name") or selection["topic"]
            archive["collection_name"] = collection
            if previous_archive.get("collection_name") == collection:
                archive.update({key: previous_archive[key] for key in ("collection_key", "collection_url")
                                if key in previous_archive})
            for paper in papers:
                item = items[record_id(paper)]
                previous = item.get("archive", {})
                full_text = item.get("full_text", {})
                has_file = verified(full_text.get("path"), paper, source_dir)
                if (previous.get("collection_name") == collection and previous.get("item_key")
                        and (not has_file or previous.get("attachment_key"))):
                    continue
                record = {key: paper[key] for key in ARCHIVE_FIELDS if paper.get(key) is not None}
                record.setdefault("pages", paper.get("article_number"))
                if has_file:
                    record.update(file_path=full_text["path"], full_text_verified=True, full_text_url=full_text["url"])
                pending.append((item, record))
            if pending:
                result = await provider_call("wos", "archive_selection", {
                    "collection_name": collection, "records": [record for _, record in pending],
                })
                archive.update({key: value for key, value in result.items() if key != "records"})
                rows = result.get("records", [])
                for index, (item, _) in enumerate(pending):
                    row = rows[index] if index < len(rows) else None
                    item["archive"] = {"collection_name": collection, **(
                        row or {"status": result.get("status", "archive_pending")}
                    )}
            else:
                archive["status"] = "ok"
            archive["archived_count"] = sum(bool(item.get("archive", {}).get("item_key")) for item in items.values())
            archive["attachment_count"] = sum(bool(item.get("archive", {}).get("attachment_key")) for item in items.values())
            save()
            inventory(report, directory)

        if selection.get("archive") is not False:
            await archive_items()

        paused = set()
        new_files = False
        for paper in papers:
            item = items[record_id(paper)]
            previous = item.get("full_text", {})
            if verified(previous.get("path"), paper, source_dir):
                continue
            if (not retry_missing and previous.get("status") == "full_text_unavailable"
                    and old_selection.get(record_id(paper)) == paper):
                continue
            if previous.get("retry_at"):
                if datetime.now(timezone.utc) < datetime.fromisoformat(previous["retry_at"]):
                    paused.add(previous.get("retry_provider", "cnki"))
                    continue
            item["full_text"] = await download(paper, source_dir, provider_call, paused)
            new_files |= item["full_text"]["status"] == "verified"
            save()
            inventory(report, directory)

        if new_files and archive.get("status") in {"ok", "partial"}:
            await archive_items()
        save()
        inventory(report, directory)
