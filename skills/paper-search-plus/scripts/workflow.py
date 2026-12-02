"""Run a search plan or deliver an evidence-reviewed shortlist with durable checkpoints."""

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys

from provider import INTERACTIVE_WAIT, PAUSED, SKILL, connect, finish_cnki_login, incomplete_sources, invoke, retry_after, wait_for_cnki_verification, write_report

SUCCESS = {"ok", "partial", "zero_hits"}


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
    async with connect(spec["server"], project, config_path) as client:
        verification_offered = False

        async def run(action, params):
            nonlocal verification_offered
            result = await invoke(client, registry, action, params)
            if name == "cnki":
                async def call_cnki(operation, payload):
                    return await invoke(client, registry, operation, payload)
                result = await finish_cnki_login(action, params, result, call_cnki)
                if result.get("verification_window_opened") and not verification_offered:
                    verification_offered = True
                    if await wait_for_cnki_verification(result, call_cnki):
                        result = await call_cnki(action, params)
            return result

        if not retry_blocked and any(q.get("state") == "blocked" for q in query_states.values()):
            return
        # Resume a stopped query before retrying earlier failures or opening a new search.
        queries = sorted(plan["queries"], key=lambda q: query_states.get(q["id"], {}).get("state")
                         not in {"pending", "blocked"})
        for query in queries:
            query_id = query["id"]
            prior = query_states.get(query_id, {})
            if prior.get("state") in {"complete", "skipped"}:
                continue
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
            params.setdefault("captcha_wait" if name == "cnki" else "login_wait", INTERACTIVE_WAIT)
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
                return

        if name != "cnki" or not plan.get("details_limit"):
            return
        if not retry_blocked and any(d.get("state") == "blocked" for d in details.values()):
            return
        distinct = {}
        for entry in query_states.values():
            for paper in entry.get("result", {}).get("papers", []):
                if paper.get("url"):
                    key = (re.sub(r"\W", "", paper["title"].casefold()), paper.get("year", ""))
                    distinct.setdefault(key, {}).setdefault(paper["url"], paper)
        for variants in list(distinct.values())[:plan["details_limit"]]:
            url = next((url for url in variants if details.get(url, {}).get("state") == "complete"),
                       next(iter(variants)))
            listed_year = variants[url].get("year")
            prior = details.get(url, {})
            if prior.get("state") == "complete":
                continue
            if prior.get("retry_at") and datetime.now(timezone.utc) < datetime.fromisoformat(prior["retry_at"]):
                return
            result = await run("details", {"detail_url": url, "captcha_wait": INTERACTIVE_WAIT})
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("search", "deliver", "archive"))
    parser.add_argument("--input", required=True, type=Path, help="Search plan or reviewed selection JSON")
    parser.add_argument("--report", required=True, type=Path, help="Path to search-report.json")
    configuration = parser.add_mutually_exclusive_group()
    configuration.add_argument("--project", type=Path, help="Optional Codex project overriding MCP configuration")
    configuration.add_argument("--mcp-config", type=Path, help="Explicit stdio MCP JSON or TOML configuration")
    parser.add_argument("--retry-missing", action="store_true", help="Try previously unavailable full texts again")
    parser.add_argument("--retry-blocked", action="store_true", help="Resume a previously denied search after access is restored")
    args = parser.parse_args()
    data = read_json(args.input)
    path = args.report.resolve()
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
