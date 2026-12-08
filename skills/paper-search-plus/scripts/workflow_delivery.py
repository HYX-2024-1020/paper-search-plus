"""Publish reviewed bibliographic evidence and reconcile local files and Zotero."""

import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import sys
import time
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import pymupdf

from provider import (
    CNKI_CAPTCHA_WAIT, INTERACTIVE_WAIT, PAUSED, incomplete_sources, connect, finish_cnki_login,
    invoke, retry_after, wait_for_cnki_verification,
)
from wos_delivery import delivery_path, pdf_matches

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
    "profile_in_use": "浏览器配置正被占用，待续办",
}
ACCESS_CLASSIFICATION_LABELS = {
    "paywall_or_no_access": "出版商付费墙或无订阅权限",
    "oa_unresolved": "检测到开放获取但暂未解析直链",
    "oa_download_failed": "检测到开放获取候选但下载失败",
    "bot_challenge_blocked": "出版商站点触发人机校验已停止",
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


def normalized_doi(value):
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip(), flags=re.I).casefold()


def record_id(paper):
    title = re.sub(r"\W", "", paper["title"].casefold())
    return normalized_doi(paper.get("doi")) or f"{title}:{paper['year']}"


def validate_database_evidence(papers, report):
    providers = {"cnki", "wos"}
    candidates = {}
    for provider, block in report.get("search", {}).items():
        if provider not in providers:
            continue
        for query in block.get("queries", {}).values():
            for row in query.get("result", {}).get("papers", []):
                if row.get("url") and row.get("title"):
                    candidates.setdefault((provider, row["url"]), []).append(row)

    def normalized_title(value):
        return re.sub(r"\W", "", value.casefold())

    for paper in papers:
        links = [(provider, url) for provider, url in paper["database_urls"].items() if provider in providers]
        if not links:
            raise ValueError(f"缺少知网或 WoS 检索记录：{paper['title']}")
        title = normalized_title(paper["title"])
        doi = normalized_doi(paper.get("doi"))
        for provider, url in links:
            rows = candidates.get((provider, url), ())
            matching = [row for row in rows if normalized_title(row["title"]) == title]
            detail = report.get("search", {}).get(provider, {}).get("details", {}).get(url, {}).get("result", {})
            known_dois = {normalized_doi(row.get("doi")) for row in matching}
            if (detail.get("status") == "ok" and detail.get("doi")
                    and normalized_title(detail.get("title") or "") == title):
                known_dois = {normalized_doi(detail["doi"])}
            known_dois.discard("")
            if not matching or (doi and known_dois and doi not in known_dois):
                raise ValueError(f"检索报告中找不到匹配的 {provider} 题录：{paper['title']}。请在原数据库补查。")


def ris(paper):
    citation = [("TY", RIS_TYPES[paper["item_type"]]), ("TI", paper["title"])]
    citation.extend(("AU", name) for name in paper["authors"])
    database_urls = paper.get("database_urls", {})
    if match := re.search(r"/full-record/(WOS:[A-Za-z0-9]+)(?:[/?#]|$)", database_urls.get("wos", "")):
        citation.extend([("DB", "Web of Science Core Collection"), ("AN", match[1])])
    if database_urls.get("cnki"):
        citation.append(("DB", "CNKI"))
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
                        basis = "单篇题录" if row.get("source_index") else "检索结果分面"
                        meta["sources"].append(f"WoS {authority}（{basis}）")
                meta["date"] = row.get("publication_date") or meta["date"]
                if row.get("citations") is not None:
                    meta["citations"] = row["citations"]
    return records


def delivery_summary(report):
    selection = report["selection"]
    items = report["delivery"]
    papers = selection["selected"]
    missing = [p for p in papers if items[record_id(p)].get("full_text", {}).get("status") != "verified"]
    archive = report.get("zotero", {})
    full = len(papers) - len(missing)
    archived = archive.get("archived_count", 0)
    attached = archive.get("attachment_count", 0)
    enabled = selection.get("archive") is not False
    pending_sources = incomplete_sources(report)
    targets = report.get("full_text_targets", {})
    gaps = {}
    for direction in sorted(set(targets) | {d for p in missing for d in p.get("directions", [])}):
        group = [p for p in papers if direction in p.get("directions", [])]
        obtained = sum(items[record_id(p)].get("full_text", {}).get("status") == "verified" for p in group)
        needed = targets.get(direction, len(group)) - obtained
        if needed > 0:
            gaps[direction] = needed
    seen = {p["title"].casefold() for p in papers + selection.get("reserves", []) + selection.get("excluded", [])}
    candidates = []
    for name, plan in report.get("plan", {}).get("providers", {}).items():
        queries = report.get("search", {}).get(name, {}).get("queries", {})
        for query in plan.get("queries", []):
            if query.get("direction") not in gaps:
                continue
            result = queries.get(query["id"], {}).get("result", {})
            for row in result.get("papers", []):
                if row.get("url") and row.get("title") and row["title"].casefold() not in seen:
                    seen.add(row["title"].casefold())
                    candidates.append({"direction": query["direction"], "database": name,
                                       "title": row["title"], "url": row["url"]})
    archive_ok = not enabled or (
        archive.get("status") == "ok" and archived == len(papers) and attached == full
    )
    targets_met = not gaps and not pending_sources and archive_ok
    complete = not missing and targets_met
    return {"status": "complete" if complete else "partial", "targets_met": targets_met,
            "selected": len(papers), "verified_files": full,
            "archived": archived, "attachments": attached, "archive_requested": enabled,
            "archive_status": archive.get("status", "pending"), "authorization_storage": archive.get("authorization_storage"),
            "pending_sources": pending_sources,
            "direction_full_text_shortfall": gaps, "same_direction_candidates_for_review": candidates,
            "missing_full_text": [{"title": p["title"], "directions": p.get("directions", [])} for p in missing]}


def _access_classification(full_text_entry: dict) -> str | None:
    for attempt in reversed(full_text_entry.get("attempts") or []):
        if cls := attempt.get("access_classification"):
            return cls
    return None


def inventory(report, directory, summary=None):
    selection, items = report["selection"], report["delivery"]
    lines = [f"# {selection['topic']}", "", selection["question"], "", selection["criteria"], ""]
    summary = summary or delivery_summary(report)
    if summary["status"] == "partial" and summary.get("targets_met") and summary.get("missing_full_text"):
        phase = "目标已达成（保留暂缺全文题录）"
    else:
        phase = {"complete": "已完成", "partial": "部分交付", "in_progress": "交付中"}[summary["status"]]
    lines.extend([f"**{phase}**　入选 {summary['selected']} 篇，核验全文 {summary['verified_files']} 份。", ""])
    if summary["archive_requested"]:
        lines.extend([f"Zotero 回查：条目 {summary['archived']} 篇，附件 {summary['attachments']} 份。"
                      f"归档状态：{summary['archive_status']}。", ""])
        if summary["archive_status"] == "zotero_authorization_required":
            reason = (report.get("zotero", {}).get("message") or
                      ("Zotero 返回了单次授权。" if summary["authorization_storage"] == "single_use"
                       else "Zotero 等待写入授权。"))
            lines.extend([f"{reason} 续办时运行 `archive` 阶段，在 Zotero 中选择“始终允许”可复用授权。", ""])
    for name, block in report.get("search", {}).items():
        for query_id, entry in block.get("queries", {}).items():
            if entry.get("state") in {"pending", "blocked", "failed"}:
                status = entry.get("result", {}).get("status") or entry["state"]
                reason = {"index_unavailable": "该次查询未能确认所选索引",
                          "verification_required": "该来源等待人工验证"}.get(status, status)
                lines.extend([f"- {name} 检索轮次 {query_id}：{reason}", ""])
    source_evidence = source_metadata(report)
    lines.extend(["## 逐篇对照", "", "| 题名与记录 | 方向 | 刊物与类型 | 权威性依据（已核实收录） | "
                  "前沿性线索（发表时间、研究内容） | 同库被引 | 全文 | Zotero |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- |"])
    for paper in selection["selected"]:
        item = items[record_id(paper)]
        links = [(name, url) for name, url in paper["database_urls"].items() if name in {"cnki", "wos"}]
        metas = [(name, source_evidence.get((name, url), {})) for name, url in links]
        indexes = dict.fromkeys(label for _, meta in metas for label in meta.get("sources", []))
        cites = [f"{name} {meta['citations']}" for name, meta in metas if "citations" in meta]
        focus = paper.get("research_focus")
        if not focus and paper.get("abstract"):
            sentences = re.split(r"(?<=[。.!?])\s+|(?<=。)", paper["abstract"].strip())
            focus = next((s for s in sentences if re.search(
                r"\b(we (?:propose|present|introduce|review)|this (?:paper|study|survey))\b|本文|本研究",
                s, re.I)), sentences[0])
        archive_row = item.get("archive", {})
        archive_label = "待归档" if summary["archive_requested"] else "未请求"
        if summary["archive_requested"] and archive_row.get("item_key"):
            archive_label = "条目和附件已回查" if archive_row.get("attachment_key") else "题录已回查"
            if archive_row.get("attachment_error"):
                archive_label += "，附件待处理"
        safe_title = paper["title"].replace("[", r"\[").replace("]", r"\]")
        cells = [f"[{safe_title}]({links[0][1]})" if links else paper["title"],
                 "、".join(paper.get("directions", [])), f"{paper['source']} · {paper['type_label']}",
                 "、".join(indexes) or "未核实",
                 f"{paper.get('publication_date') or paper['year']} · {focus or '研究内容待核实'}",
                 "、".join(cites) or "未知", "已核验" if item.get("full_text", {}).get("status") == "verified" else "待获取",
                 archive_label]
        lines.append("| " + " | ".join(" ".join(str(c).split()).replace("|", r"\|") for c in cells) + " |")
    lines.append("")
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
            f"- 作者　{'；'.join(paper['authors'])}",
            f"- **来源类别与索引**　{'、'.join(filters) or '数据库题录未确认'}",
            f"- **发表时间**　{publication}",
            f"- DOI　{paper.get('doi') or '未核实'}",
            f"- RIS　[单篇题录]({quote(item['ris_path'])})",
        ])
        if paper.get("directions"):
            lines.append(f"- 方向　{'、'.join(paper['directions'])}")
        if paper.get("reason"):
            lines.append(f"- 入选依据　{paper['reason']}")
        if item.get("full_text", {}).get("status") == "verified" and (path := item["full_text"].get("path")):
            resolved = Path(path).resolve()
            root = directory.resolve()
            rel = resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else resolved.as_posix()
            lines.append(f"- 全文　[已核验原文]({quote(rel)})")
        else:
            ft_entry = item.get("full_text", {})
            status = ft_entry.get("status", "待办")
            label = FULL_TEXT_STATUS.get(status, status)
            if status == "full_text_unavailable" and (cls := _access_classification(ft_entry)):
                if detail_label := ACCESS_CLASSIFICATION_LABELS.get(cls):
                    label += f"（{detail_label}）"
            lines.append(f"- 全文　{label}")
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
                and pdf_matches(path.read_bytes(), paper["title"], normalized_doi(paper.get("doi")) or None))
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
        result.update(status=status, provider=name, operation=action)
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
    public = {"title": paper["title"], "doi": normalized_doi(paper.get("doi")) or None, "output_dir": str(source_dir)}
    if paper.get("pdf_url"):
        public["publisher_url"] = paper["pdf_url"]
        result = await attempt("wos", "resolve_full_text", public)
        if result:
            return result
    cnki_status = None
    if url := paper["database_urls"].get("cnki"):
        if "cnki" not in paused:
            result = await attempt("cnki", "download", {"detail_url": url, "title": paper["title"],
                                                       "output_dir": str(source_dir),
                                                       "captcha_wait": CNKI_CAPTCHA_WAIT})
            if result:
                return result
            cnki_status = attempts[-1]
        else:
            cnki_status = {"status": "cnki_waiting_on_previous_record"}
    wos_status = None
    if match := re.search(r"/full-record/(WOS:[A-Za-z0-9]+)(?:[/?#]|$)", paper["database_urls"].get("wos", "")):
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
    return {"status": "full_text_unavailable", "routes_checked": True, "attempts": attempts}


async def deliver(selection, report, directory, project, config_path, providers, save, retry_missing=False,
                  archive_only=False):
    papers = list(selection["selected"])
    reserves = list(selection.get("reserves", []))
    selection = {**selection, "selected": papers, "reserves": reserves.copy()}
    if archive_only and (not report.get("delivery") or selection.get("archive") is False):
        raise ValueError("归档续办需要本次交付的检查点和已启用的 Zotero 归档。")
    if not papers or not selection["question"].strip() or not selection["criteria"].strip():
        raise ValueError("A bibliographic selection, search question and criteria are required")
    directions = report.get("plan", {}).get("directions") or selection.get("directions", [])
    ids = set()
    titles = set()
    for paper in papers + reserves:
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
    validate_database_evidence(papers + reserves, report)
    targets = report.setdefault("full_text_targets", {})
    for direction in directions:
        targets.setdefault(direction, sum(direction in p.get("directions", []) for p in papers))
    for direction, target in selection.get("full_text_targets", {}).items():
        if direction not in directions or type(target) is not int or target < 0:
            raise ValueError(f"Invalid full text target for {direction}")
        targets[direction] = target
    old_selection = {record_id(paper): paper for paper in report.get("selection", {}).get("selected", [])}
    old_by_title_year = {
        (re.sub(r"\W", "", paper["title"].casefold()), paper["year"]): record_id(paper)
        for paper in report.get("selection", {}).get("selected", [])
    }
    # A previously promoted record remains selected on resume, even after the gap closes.
    def _was_selected(paper):
        key = (re.sub(r"\W", "", paper["title"].casefold()), paper["year"])
        return record_id(paper) in old_selection or key in old_by_title_year
    resumed = [p for p in reserves if _was_selected(p)]
    papers.extend(resumed)
    reserves = [p for p in reserves if not _was_selected(p)]
    selection["reserves"] = reserves.copy()
    report["selection"] = selection
    old_items = report.get("delivery", {})

    def _previous_item(paper):
        rid = record_id(paper)
        if rid in old_items:
            return old_items[rid]
        prev_id = old_by_title_year.get((re.sub(r"\W", "", paper["title"].casefold()), paper["year"]))
        return old_items.get(prev_id, {}) if prev_id else {}

    if archive_only and any(not _previous_item(p) for p in papers):
        raise ValueError("归档续办只能使用已交付题录。请先交付新增论文。")
    items = report["delivery"] = {record_id(paper): _previous_item(paper) for paper in papers}
    source_dir = directory / "sources"

    def checkpoint(final=False):
        summary = delivery_summary(report)
        if not final:
            summary["status"] = "in_progress"
        report["delivery_summary"] = summary
        inventory(report, directory, summary)
        save()

    def export_record(paper):
        item = items.setdefault(record_id(paper), {})
        doi_or_id = paper.get("doi") or sha256(record_id(paper).encode()).hexdigest()
        target = delivery_path(directory / "ris", paper["title"], ".ris", doi_or_id)
        if previous_ris := item.get("ris_path"):
            previous_path = (directory / previous_ris).resolve()
            if previous_path.parent == (directory / "ris").resolve() and previous_path.is_file():
                target = previous_path
        text_file(target, ris(paper))
        item["ris_path"] = target.relative_to(directory).as_posix()
    for paper in papers:
        export_record(paper)
    checkpoint()

    async with AsyncExitStack() as stack:
        sessions = {}
        failures = {}
        cnki_verification_offered = False

        async def provider_call(name, action, params):
            nonlocal cnki_verification_offered
            spec = providers[name]
            if name not in sessions and name not in failures:
                try:
                    sessions[name] = await stack.enter_async_context(connect(spec["server"], project, config_path))
                except (ExceptionGroup, OSError, RuntimeError, ValueError) as error:
                    failures[name] = str(error)
            if name in failures:
                return {"status": "provider_unavailable", "message": failures[name]}
            result = await invoke(sessions[name], spec["operations"], action, params)
            if name == "cnki" and action not in {"login", "resume_after_verification"}:
                async def call_cnki(operation, payload):
                    return await invoke(sessions[name], spec["operations"], operation, payload)
                result = await finish_cnki_login(action, params, result, call_cnki)
                if (result.get("verification_window_opened")
                        and not result.get("already_paused")
                        and not result.get("verification_waited")
                        and not cnki_verification_offered):
                    cnki_verification_offered = True
                    if await wait_for_cnki_verification(result, call_cnki):
                        result = await call_cnki(action, params)
            return result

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
                full_text = item.get("full_text", {})
                has_file = verified(full_text.get("path"), paper, source_dir)
                record = {key: paper[key] for key in ARCHIVE_FIELDS if paper.get(key) is not None}
                record.setdefault("pages", paper.get("article_number"))
                if has_file:
                    record.update(file_path=full_text["path"], full_text_verified=True, full_text_url=full_text["url"])
                pending.append((item, record))
            if pending:
                verified_ct = sum(bool(rec.get("full_text_verified")) for _, rec in pending)
                print(
                    f"[archive] submitting {len(pending)} records ({verified_ct} verified PDFs) to '{collection}'...",
                    file=sys.stderr, flush=True,
                )
                result = await provider_call("wos", "archive_selection", {
                    "collection_name": collection, "records": [record for _, record in pending],
                })
                archive.update({key: value for key, value in result.items() if key != "records"})
                rows = result.get("records", [])
                for index, (item, record) in enumerate(pending):
                    row = rows[index] if index < len(rows) else None
                    if row and row.get("title") != record["title"]:
                        row = {"status": "archive_response_mismatch"}
                    item["archive"] = {"collection_name": collection, **(
                        row or {"status": result.get("status", "archive_pending")}
                    )}
            else:
                archive["status"] = "ok"
            archive["archived_count"] = sum(bool(item.get("archive", {}).get("item_key")) for item in items.values())
            archive["attachment_count"] = sum(bool(item.get("archive", {}).get("attachment_key")) for item in items.values())
            print(
                f"[archive] status={archive.get('status')}, archived={archive['archived_count']}/{len(papers)}, "
                f"attachments={archive['attachment_count']}",
                file=sys.stderr, flush=True,
            )

        # Search and delivery may run in different MCP processes. Retain the site's
        # pending interaction across stages while still allowing DOI/Zotero lookups.
        paused = {name for name, block in report.get("search", {}).items()
                  if any(entry.get("state") in {"pending", "blocked"}
                         and (entry.get("result", {}).get("status") in PAUSED or entry.get("state") == "blocked")
                         for section in ("queries", "details") for entry in block.get(section, {}).values())}
        queue = papers if archive_only else papers + reserves
        reserve_attempts = report.setdefault("reserve_attempts", {})
        processed = 0
        # 知网一次抓取会连开详情页和下载，连续提交最容易把风控抬到点选文字验证。
        # 交付阶段按库限速，宁可慢一点也不要整段失效。
        pace = {
            "cnki": float(os.environ.get("PSP_CNKI_DOWNLOAD_INTERVAL", "10")),
            "wos": float(os.environ.get("PSP_WOS_DOWNLOAD_INTERVAL", "1")),
        }
        last_call = {}

        async def pace_provider(paper):
            provider = "cnki" if (paper.get("database_urls") or {}).get("cnki") else "wos"
            gap = pace.get(provider, 0.0)
            if gap <= 0:
                return
            waited = time.monotonic() - last_call.get(provider, 0.0)
            if waited < gap:
                await asyncio.sleep(gap - waited)
            last_call[provider] = time.monotonic()

        for paper in queue:
            if record_id(paper) not in items:
                gaps = delivery_summary(report)["direction_full_text_shortfall"]
                if not any(direction in gaps for direction in paper.get("directions", [])):
                    continue
                providers_of = {name for name in (paper.get("database_urls") or {})
                                if name in {"cnki", "wos"}}
                has_public_route = bool(paper.get("pdf_url") or normalized_doi(paper.get("doi")))
                if providers_of and providers_of <= paused and not has_public_route:
                    # 该库处于暂停/待人工验证状态且无 DOI/公开全文路径，明知下不到就不提升，避免清单与 Zotero 膨胀。
                    print(
                        f"[deliver reserve] skipped ({'/'.join(sorted(providers_of))} 暂停中): "
                        f"{paper['title'][:80]}",
                        file=sys.stderr, flush=True,
                    )
                    continue
                # 先尝试拿到全文，成功后才转正；未补齐全文的备选只在报告里留尝试记录。
                await pace_provider(paper)
                outcome = await download(paper, source_dir, provider_call, paused)
                reserve_attempts[record_id(paper)] = outcome
                if outcome.get("status") != "verified":
                    print(
                        f"[deliver reserve] not promoted ({outcome.get('status')}): {paper['title'][:80]}",
                        file=sys.stderr, flush=True,
                    )
                    checkpoint()
                    continue
                papers.append(paper)
                try:
                    selection["reserves"].remove(paper)
                except ValueError:
                    pass
                items[record_id(paper)] = {"full_text": outcome}
                export_record(paper)
                print(
                    f"[deliver reserve] promoted ({'/'.join(paper.get('directions', []))}): {paper['title'][:80]}",
                    file=sys.stderr, flush=True,
                )
                checkpoint()
                continue
            processed += 1
            total_active = len(papers)
            item = items[record_id(paper)]
            previous = item.get("full_text", {})
            if verified(previous.get("path"), paper, source_dir):
                previous["status"] = "verified"
                print(f"[deliver {processed}/{total_active}] reused: {paper['title'][:80]}", file=sys.stderr, flush=True)
                continue
            if archive_only:
                if previous.get("status") == "verified":
                    item["full_text"] = {**previous, "status": "local_file_unverified"}
                continue
            if (not retry_missing and previous.get("status") == "full_text_unavailable"
                    and (previous.get("routes_checked") or any(
                        a.get("operation") in {"download", "search"} for a in previous.get("attempts", [])))
                    and old_selection.get(record_id(paper)) == paper):
                print(
                    f"[deliver {processed}/{total_active}] skipped (previously unavailable): {paper['title'][:80]}",
                    file=sys.stderr, flush=True,
                )
                continue
            if previous.get("retry_at"):
                if datetime.now(timezone.utc) < datetime.fromisoformat(previous["retry_at"]):
                    paused.add(previous.get("retry_provider", "cnki"))
                    continue
            print(f"[deliver {processed}/{total_active}] fetching: {paper['title'][:80]}", file=sys.stderr, flush=True)
            await pace_provider(paper)
            outcome = await download(paper, source_dir, provider_call, paused)
            item["full_text"] = outcome
            detail_tag = _access_classification(outcome) or ""
            suffix = f" ({detail_tag})" if detail_tag else ""
            print(
                f"[deliver {processed}/{total_active}] {outcome.get('status')}{suffix}: {paper['title'][:80]}",
                file=sys.stderr, flush=True,
            )
            checkpoint()

        if selection.get("archive") is not False:
            await archive_items()
        checkpoint(final=True)
