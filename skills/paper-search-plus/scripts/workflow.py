"""Run a search plan or deliver an evidence-reviewed shortlist with durable checkpoints."""

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from provider import (CNKI_CAPTCHA_WAIT, INTERACTIVE_WAIT, PAUSED, SKILL, connect,
                      finish_cnki_login, incomplete_sources, invoke, resident_endpoint,
                      retry_after, wait_for_cnki_verification, write_report)

SUCCESS = {"ok", "partial", "zero_hits"}


def hidden_desktop_blocker():
    """非交互隐藏桌面下，知网验证窗口无法显示；返回桌面名，否则返回 None。"""
    try:
        from cnki.foreground import current_desktop_name, is_interactive_desktop
    except Exception:  # noqa: BLE001 - 没有安装知网包时不影响 WoS 流程
        return None
    if is_interactive_desktop():
        return None
    if resident_endpoint("cnki-local"):
        # 常驻服务在交互桌面里运行，浏览器窗口由它负责。
        return None
    return current_desktop_name() or "hidden"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def needs_supplement(result, minimum):
    return (len(result.get("papers", [])) < minimum
            or result.get("sort_observed", {}).get("status") == "contradicted"
            or result.get("status") not in SUCCESS)


async def search_provider(name, spec, project, config_path, plan, state, save, retry_blocked=False):
    registry = spec["operations"]
    query_states = state.setdefault("queries", {})
    details = state.setdefault("details", {})
    state.pop("error", None)
    state.pop("environment", None)
    if name == "cnki":
        desktop = hidden_desktop_blocker()
        if desktop:
            message = (
                f"当前进程运行在非交互隐藏桌面（{desktop}），知网验证窗口无法显示在屏幕上，"
                "本次跳过知网检索。请在交互桌面用宿主的 cnki-local 工具完成检索/验证，"
                "或先在交互桌面启动常驻服务（python mcp/cnki/server.py --http 8848）后重跑。"
            )
            state["error"] = message
            state["environment"] = {"status": "non_interactive_desktop", "desktop_name": desktop,
                                    "message": message}
            save()
            print(message, file=sys.stderr, flush=True)
            return
    async with connect(spec["server"], project, config_path) as client:
        verification_offered = False

        async def run(action, params):
            nonlocal verification_offered
            result = await invoke(client, registry, action, params)
            if name == "cnki":
                async def call_cnki(operation, payload):
                    return await invoke(client, registry, operation, payload)
                result = await finish_cnki_login(action, params, result, call_cnki)
                if (result.get("verification_window_opened")
                        and not result.get("already_paused")
                        and not result.get("verification_waited")
                        and not verification_offered):
                    verification_offered = True
                    if await wait_for_cnki_verification(result, call_cnki):
                        result = await call_cnki(action, params)
            return result

        if not retry_blocked and any(q.get("state") == "blocked" for q in query_states.values()):
            return
        # Resume a stopped query before retrying earlier failures or opening a new search.
        queries = sorted(plan["queries"], key=lambda q: query_states.get(q["id"], {}).get("state")
                         not in {"pending", "blocked"})
        # 同一库连续检索之间留间隔：短时间密集检索会把知网风控从滑块升级为
        # 点选文字验证（clickWord），一旦触发整段知网链路都要人工恢复。
        interval = float(os.environ.get("PSP_QUERY_INTERVAL", "6" if name == "cnki" else "0"))
        first_query = True
        for query in queries:
            query_id = query["id"]
            prior = query_states.get(query_id, {})
            if prior.get("state") in {"complete", "skipped"}:
                continue
            if not first_query and interval > 0:
                await asyncio.sleep(interval)
            first_query = False
            if prior.get("retry_at") and datetime.now(timezone.utc) < datetime.fromisoformat(prior["retry_at"]):
                return
            if parent := query.get("fallback_for"):
                parent_entry = query_states.get(parent) or {}
                original = parent_entry.get("result") or {"status": parent_entry.get("state")}
                if not needs_supplement(original, query.get("minimum_candidates", 3)):
                    query_states[query_id] = {"state": "skipped", "reason": "primary_yield_sufficient"}
                    save()
                    continue
            params = dict(query["parameters"])
            params.setdefault("captcha_wait" if name == "cnki" else "login_wait",
                              CNKI_CAPTCHA_WAIT if name == "cnki" else INTERACTIVE_WAIT)
            print(f"{name} {query_id}", file=sys.stderr, flush=True)
            result = await run("search", params)
            status = result.get("status")
            if status == "login_required_or_page_unavailable" and result.get("host") not in {None, "www.webofscience.com"}:
                status = result["status"] = "institutional_login_pending"
            if status is None:
                status = result["status"] = "ok" if result.get("success") else "search_unconfirmed"
            phase = ("pending" if status in PAUSED else "complete" if status in SUCCESS
                     else "blocked" if status == "access_denied" else "failed")
            query_states[query_id] = {
                "state": phase, "parameters": params, "result": result,
                "retry_at": retry_after(result),
            }
            save()
            if phase in {"pending", "blocked"}:
                if name == "cnki" and result.get("already_paused"):
                    print("cnki 已处于跨进程暂停态，跳过知网并继续其他来源。", file=sys.stderr, flush=True)
                return

        limit = int(plan.get("details_limit") or 0)
        if name != "cnki" or limit <= 0:
            return
        if not retry_blocked and any(d.get("state") == "blocked" for d in details.values()):
            return
        # 检索批次刚打完就拉详情最容易触发风控，先冷却再进入详情阶段。
        settle = float(os.environ.get("PSP_DETAILS_SETTLE", "8"))
        if settle > 0 and query_states:
            await asyncio.sleep(settle)
        # 列表页已有题名/作者/期刊/年份/被引和详情链接，足够初筛；详情只做少量补充。
        cap = int(os.environ.get("PSP_CNKI_DETAILS_MAX", "12"))
        if limit > cap:
            print(f"知网详情上限 {limit} 收敛到 {cap}（PSP_CNKI_DETAILS_MAX）；"
                  "精选后再按需拉详情可显著降低风控。", file=sys.stderr, flush=True)
            limit = cap
        detail_interval = float(os.environ.get("PSP_DETAILS_INTERVAL", "5"))
        distinct = {}
        for entry in query_states.values():
            for paper in entry.get("result", {}).get("papers", []):
                if paper.get("url"):
                    key = (re.sub(r"\W", "", paper["title"].casefold()), paper.get("year", ""))
                    distinct.setdefault(key, {}).setdefault(paper["url"], paper)
        fetched = 0
        for variants in list(distinct.values())[:limit]:
            url = next((url for url in variants if details.get(url, {}).get("state") == "complete"),
                       next(iter(variants)))
            listed_year = variants[url].get("year")
            prior = details.get(url, {})
            if prior.get("state") == "complete":
                continue
            if prior.get("retry_at") and datetime.now(timezone.utc) < datetime.fromisoformat(prior["retry_at"]):
                return
            if fetched and detail_interval > 0:
                await asyncio.sleep(detail_interval)
            fetched += 1
            result = await run("details", {"detail_url": url, "captcha_wait": CNKI_CAPTCHA_WAIT})
            status = result.get("status")
            phase = ("pending" if status in PAUSED else "complete" if status == "ok"
                     else "blocked" if status == "access_denied" else "failed")
            date = re.search(r"\b(?:19|20)\d{2}\b", result.get("date") or "")
            details[url] = {"state": phase, "result": result, "retry_at": retry_after(result),
                            "listed_year": listed_year, "publication_year": int(date[0]) if date else None,
                            "year_conflict": bool(listed_year and date and str(listed_year) != date[0])}
            save()
            if phase in {"pending", "blocked"}:
                return


async def search(plan, report, project, config_path, providers, save, retry_blocked=False):
    previous = report.get("plan")
    if previous:
        if any(previous.get(key) != plan.get(key) for key in previous if key not in {"providers", "directions"}):
            raise ValueError("Keep the existing question and scope when adding queries")
        old_directions = previous.get("directions", [])
        if old_directions and plan.get("directions", [])[:len(old_directions)] != old_directions:
            raise ValueError("Append new directions without removing or relabeling existing directions")
        for name, old in previous["providers"].items():
            new = plan["providers"].get(name, {})
            if (new.get("queries", [])[:len(old["queries"])] != old["queries"]
                    or new.get("details_limit", 0) < old.get("details_limit", 0)):
                raise ValueError(f"Append to the existing {name} queries without editing them")
    report["plan"] = plan
    for name, block in plan["providers"].items():
        if name == "cnki":
            # 列表页题录（题名/作者/期刊/年份/被引/详情链接）已足够初筛；
            # 详情默认不拉，精选用 scaffold-selection --details 按需补少量。
            block.setdefault("details_limit", 0)
    all_states = report.setdefault("search", {})
    directions = plan.get("directions", [])
    if (not isinstance(directions, list) or any(not isinstance(name, str) or not name.strip() for name in directions)
            or len(directions) != len(set(directions))):
        raise ValueError("Directions must be distinct nonempty labels")
    for name, block in plan["providers"].items():
        known = {}
        covered = set()
        for query in block["queries"]:
            parent = query.get("fallback_for")
            if query["id"] in known or (parent and parent not in known):
                raise ValueError(f"Duplicate query id or invalid fallback in {name}")
            known[query["id"]] = query.get("direction")
            if directions:
                if query.get("direction") not in directions:
                    raise ValueError(f"Query {query['id']} must name a declared direction")
                if parent and known[parent] != query["direction"]:
                    raise ValueError(f"Fallback {query['id']} must stay in its original direction")
                if not parent:
                    covered.add(query["direction"])
        if covered != set(directions):
            raise ValueError(f"Missing primary queries for {name}: {sorted(set(directions) - covered)}")
    save()

    async def run_provider(name, block):
        state = all_states.setdefault(name, {})
        try:
            await search_provider(name, providers[name], project, config_path, block, state, save, retry_blocked)
        except (ExceptionGroup, OSError, RuntimeError, ValueError) as error:
            state["error"] = str(error)
            save()

    await asyncio.gather(*(run_provider(name, block) for name, block in plan["providers"].items()))


def _clean_scaffold_doi(value: str | None) -> str | None:
    cleaned = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip(), flags=re.I)
    return cleaned or None


def _parse_scaffold_authors(row: dict, detail: dict, provider_name: str) -> list[str]:
    if isinstance(row.get("authors_list"), list) and row["authors_list"]:
        return [str(a).strip() for a in row["authors_list"] if str(a).strip()]
    if isinstance(detail.get("authors"), list) and detail["authors"]:
        return [str(a).strip() for a in detail["authors"] if str(a).strip()]
    raw = row.get("authors")
    if isinstance(raw, list):
        return [str(a).strip() for a in raw if str(a).strip()]
    if not isinstance(raw, str) or not raw.strip():
        return []
    if provider_name == "wos":
        from wos_search import parse_wos_authors
        return parse_wos_authors(raw)
    parts = [p.strip() for p in re.split(r"[;；,，、]+", raw) if p.strip()]
    return parts or [raw.strip()]


def _infer_item_type(row: dict, detail: dict, provider_name: str) -> tuple[str, str]:
    raw_type = (detail.get("document_type") or row.get("document_type") or row.get("site_document_type") or "").strip()
    lowered = raw_type.casefold()
    if "review" in lowered or "综述" in raw_type:
        return "journalArticle", "综述"
    if "conference" in lowered or "proceeding" in lowered or lowered == "cpfd" or "会议" in raw_type:
        return "conferencePaper", "会议论文"
    if "thesis" in lowered or "dissertation" in lowered or lowered in {"cdfd", "cmfd"} or "博士" in raw_type or "硕士" in raw_type:
        return "thesis", "学位论文"
    return "journalArticle", "期刊论文"


def scaffold_selection(report: dict, *, ids: list[str] | None = None, spec: dict | None = None) -> dict:
    """Build a review-ready selection.json draft from search-report.json without ad-hoc parsing scripts."""
    spec = spec or {}
    plan = report.get("plan") or {}
    query_directions: dict[tuple[str, str], str] = {}
    for prov, block in (plan.get("providers") or {}).items():
        for q in block.get("queries") or []:
            if q.get("id") and q.get("direction"):
                query_directions[(prov, q["id"])] = q["direction"]

    records_by_key: dict[str, dict] = {}
    key_by_title_year: dict[tuple[str, int], str] = {}
    id_lookup: dict[str, str] = {}

    for prov in ("wos", "cnki"):
        block = (report.get("search") or {}).get(prov) or {}
        details_map = block.get("details") or {}
        for qid, entry in (block.get("queries") or {}).items():
            if entry.get("state") == "skipped":
                continue
            direction = query_directions.get((prov, qid))
            result = entry.get("result") or {}
            for row in result.get("papers") or []:
                title = (row.get("title") or "").strip()
                url = (row.get("url") or "").strip()
                if not title or not url:
                    continue
                detail = (details_map.get(url) or {}).get("result") or {}
                if detail.get("status") != "ok":
                    detail = {}
                doi = _clean_scaffold_doi(detail.get("doi") or row.get("doi"))
                raw_year = row.get("year")
                year_match = re.search(r"\b(?:19|20)\d{2}\b", str(raw_year or detail.get("date") or row.get("publication_date") or ""))
                year = int(year_match.group(0)) if year_match else None
                if year is None:
                    continue
                norm_title = re.sub(r"\W", "", title.casefold())
                ty_key = (norm_title, year)
                key = doi.casefold() if doi else key_by_title_year.get(ty_key, f"{norm_title}:{year}")
                if key not in records_by_key and ty_key in key_by_title_year:
                    key = key_by_title_year[ty_key]
                key_by_title_year[ty_key] = key

                item_type, type_label = _infer_item_type(row, detail, prov)
                authors = _parse_scaffold_authors(row, detail, prov)
                source = (detail.get("journal") or row.get("journal") or detail.get("conference")
                          or detail.get("institution") or "").strip()
                existing = records_by_key.get(key)
                if existing is None:
                    existing = {
                        "title": title,
                        "authors": authors,
                        "year": year,
                        "source": source,
                        "url": f"https://doi.org/{doi}" if doi else url,
                        "item_type": item_type,
                        "type_label": type_label,
                        "database_urls": {prov: url},
                        "directions": [direction] if direction else [],
                        "publication_date": detail.get("date") or row.get("publication_date"),
                        "research_focus": "",
                        "reason": "",
                    }
                    if doi:
                        existing["doi"] = doi
                    for opt in ("volume", "issue", "pages", "article_number", "abstract"):
                        val = detail.get(opt) or row.get(opt)
                        if val:
                            existing[opt] = val
                    if row.get("open_access"):
                        existing["open_access"] = True
                    records_by_key[key] = existing
                else:
                    existing["database_urls"].setdefault(prov, url)
                    if direction and direction not in existing["directions"]:
                        existing["directions"].append(direction)
                    if not existing.get("authors") and authors:
                        existing["authors"] = authors
                    if not existing.get("doi") and doi:
                        existing["doi"] = doi
                        existing["url"] = f"https://doi.org/{doi}"
                    if not existing.get("source") and source:
                        existing["source"] = source
                    for opt in ("volume", "issue", "pages", "article_number", "abstract"):
                        if not existing.get(opt) and (val := detail.get(opt) or row.get(opt)):
                            existing[opt] = val
                    if row.get("open_access"):
                        existing["open_access"] = True

                id_lookup[url] = key
                if acc := row.get("accession"):
                    id_lookup[str(acc).strip().upper()] = key
                if doi:
                    id_lookup[doi.casefold()] = key

    requested_ids = list(ids or [])
    for field_name in ("accessions", "urls", "ids"):
        requested_ids.extend(spec.get(field_name) or [])
    if requested_ids:
        selected = []
        seen_keys = set()
        for raw_id in requested_ids:
            token = str(raw_id).strip()
            matched_key = (
                id_lookup.get(token)
                or id_lookup.get(token.upper())
                or id_lookup.get((_clean_scaffold_doi(token) or "").casefold())
            )
            if matched_key and matched_key not in seen_keys:
                seen_keys.add(matched_key)
                selected.append(records_by_key[matched_key])
    else:
        selected = list(records_by_key.values())

    output = {
        "topic": spec.get("topic") or report.get("topic") or plan.get("topic") or "",
        "question": spec.get("question") or plan.get("question") or "",
        "criteria": spec.get("criteria") or plan.get("scope") or "",
        "directions": spec.get("directions") or plan.get("directions") or [],
        "selected": selected,
        "reserves": [],
        "excluded": [],
    }
    if spec.get("collection_name"):
        output["collection_name"] = spec["collection_name"]
    if spec.get("full_text_targets"):
        output["full_text_targets"] = spec["full_text_targets"]
    return output


async def enrich_selected_details(draft, providers, project, config_path, limit=None):
    """只对已精选的知网记录按需拉详情，砍掉检索阶段的批量详情页访问。"""
    spec = providers.get("cnki") or {}
    if spec.get("status") != "connected":
        return {"status": "skipped", "reason": "cnki_unavailable"}
    registry = spec["operations"]
    urls = []
    for record in draft.get("selected", []):
        url = (record.get("database_urls") or {}).get("cnki")
        if url and url not in urls:
            urls.append(url)
    cap = limit or int(os.environ.get("PSP_CNKI_DETAILS_MAX", "12"))
    urls = urls[:cap]
    if not urls:
        return {"status": "skipped", "reason": "no_cnki_records"}
    desktop = hidden_desktop_blocker()
    if desktop:
        return {"status": "non_interactive_desktop", "desktop_name": desktop,
                "message": "隐藏桌面无法完成知网验证，请改用宿主的 cnki-local 工具。"}
    interval = float(os.environ.get("PSP_DETAILS_INTERVAL", "5"))
    enriched, failed = [], []

    async def call_cnki(operation, payload):
        return await invoke(client, registry, operation, payload)

    async with connect(spec["server"], project, config_path) as client:
        for index, url in enumerate(urls):
            if index and interval > 0:
                await asyncio.sleep(interval)
            result = await invoke(client, registry, "details",
                                  {"detail_url": url, "captcha_wait": CNKI_CAPTCHA_WAIT})
            if result.get("verification_required") and result.get("verification_window_opened"):
                if await wait_for_cnki_verification(result, call_cnki):
                    result = await invoke(client, registry, "details",
                                          {"detail_url": url, "captcha_wait": CNKI_CAPTCHA_WAIT})
            if result.get("status") != "ok":
                failed.append({"url": url, "status": result.get("status") or "unknown"})
                continue
            for record in draft.get("selected", []):
                if (record.get("database_urls") or {}).get("cnki") != url:
                    continue
                for key, target in (("doi", "doi"), ("abstract", "abstract"), ("volume", "volume"),
                                    ("issue", "issue"), ("pages", "pages"),
                                    ("article_number", "article_number"), ("date", "publication_date")):
                    value = result.get(key)
                    if value and not record.get(target):
                        record[target] = value
                enriched.append(url)
                break
    return {"status": "ok" if enriched else ("partial" if failed else "skipped"),
            "requested": len(urls), "enriched": len(enriched), "failed": failed}


def installation_warning() -> str | None:
    """比对构建戳，提示「仓库已更新但安装目录没同步」——这是旧版脚本继续运行的根因。"""
    manifest_path = SKILL / "SKILL_BUILD.json"
    if (SKILL.parents[1] / "mcp" / "cnki" / "server.py").is_file():
        # 在仓库检出里直接运行（开发态）：没有构建戳是正常的。
        return None
    if not manifest_path.is_file():
        return ("本地 Skill 缺少 SKILL_BUILD.json（可能是手工复制的旧副本）。"
                "请在仓库根目录运行 python -X utf8 scripts/sync_skill.py 同步后再跑。")
    try:
        recorded = (json.loads(manifest_path.read_text(encoding="utf-8")).get("files") or {})
    except (OSError, ValueError):
        return "SKILL_BUILD.json 无法解析，请重新运行 python -X utf8 scripts/sync_skill.py。"
    drift = []
    for rel, expected in recorded.items():
        try:
            actual = hashlib.sha256((SKILL / rel).read_bytes()).hexdigest()
        except OSError:
            drift.append(rel)
            continue
        if actual != expected:
            drift.append(rel)
    if drift:
        sample = "、".join(drift[:3]) + ("…" if len(drift) > 3 else "")
        return (f"本地 Skill 有 {len(drift)} 个文件与构建记录不一致（{sample}）："
                "多半是仓库已更新但安装目录未同步；运行 python -X utf8 scripts/sync_skill.py 后再跑。")
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("search", "deliver", "archive", "scaffold-selection"))
    parser.add_argument("--input", type=Path, help="Search plan, reviewed selection JSON, or optional scaffold filter JSON")
    parser.add_argument("--report", required=True, type=Path, help="Path to search-report.json")
    parser.add_argument("--output", type=Path, help="Optional output path for scaffold-selection JSON")
    parser.add_argument("--ids", help="Comma-separated accessions, DOIs, or database URLs for scaffold-selection")
    parser.add_argument("--details", action="store_true",
                        help="Fetch CNKI details only for the selected records (scaffold-selection)")
    configuration = parser.add_mutually_exclusive_group()
    configuration.add_argument("--project", type=Path, help="Optional Codex project overriding MCP configuration")
    configuration.add_argument("--mcp-config", type=Path, help="Explicit stdio MCP JSON or TOML configuration")
    parser.add_argument("--retry-missing", action="store_true", help="Try previously unavailable full texts again")
    parser.add_argument("--retry-blocked", action="store_true", help="Resume a previously denied search after access is restored")
    args = parser.parse_args()
    if warning := installation_warning():
        print(warning, file=sys.stderr, flush=True)
    path = args.report.resolve()

    if args.stage == "scaffold-selection":
        if not path.is_file():
            parser.error(f"Report file not found: {path}")
        report = read_json(path)
        spec = read_json(args.input) if args.input else {}
        ids = [item.strip() for item in (args.ids or "").split(",") if item.strip()]
        draft = scaffold_selection(report, ids=ids or None, spec=spec)
        details_summary = None
        if args.details:
            details_summary = asyncio.run(enrich_selected_details(
                draft, read_json(SKILL / "providers.json"), args.project, args.mcp_config))
            print(json.dumps({"stage": "details", **details_summary}, ensure_ascii=False),
                  file=sys.stderr, flush=True)
        rendered = json.dumps(draft, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            from workflow_delivery import text_file
            out_path = args.output.resolve()
            text_file(out_path, rendered)
            print(json.dumps({"stage": "scaffold-selection", "output": str(out_path),
                              "selected_count": len(draft["selected"]),
                              **({"details": details_summary} if details_summary else {})},
                             ensure_ascii=False))
        else:
            print(rendered, end="")
        return

    if not args.input:
        parser.error("--input is required for search, deliver, and archive stages")
    data = read_json(args.input)
    report = read_json(path) if path.is_file() else {"topic": data["topic"]}
    if data["topic"] != report["topic"]:
        parser.error("The input topic must match the report topic")
    providers = read_json(SKILL / "providers.json")

    def save():
        write_report(path, report)

    if args.stage == "search":
        asyncio.run(search(data, report, args.project, args.mcp_config, providers, save, args.retry_blocked))
    else:
        from workflow_delivery import deliver
        asyncio.run(deliver(data, report, path.parent, args.project, args.mcp_config, providers, save,
                            args.retry_missing, archive_only=args.stage == "archive"))
    result = {"report": str(path), "stage": args.stage}
    if args.stage == "search":
        result["pending_sources"] = incomplete_sources(report)
        result["stage_status"] = "partial" if result["pending_sources"] else "complete"
    if args.stage in {"deliver", "archive"}:
        result.update(report["delivery_summary"])
        result["stage_status"] = result["status"]
        if args.stage == "archive":
            reconciled = (result["archive_status"] == "ok" and result["archived"] == result["selected"]
                          and result["attachments"] == result["verified_files"])
            result["stage_status"] = "complete" if reconciled else "partial"
    print(json.dumps(result, ensure_ascii=False))
    if result.get("stage_status") == "partial":
        raise SystemExit(3)


if __name__ == "__main__":
    main()
