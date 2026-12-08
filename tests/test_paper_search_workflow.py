"""Regression checks for evidence, reserve selection and checkpoint recovery."""
import base64
import copy
import io
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pymupdf
from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/paper-search-plus/scripts"
sys.path.insert(0, str(SCRIPTS))
import workflow
import workflow_delivery as delivery
import wos_search


@asynccontextmanager
async def connection(*args):
    yield object()


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        papers = []
        for i, direction in enumerate(("planning", "mapping", "planning", "planning")):
            url = f"https://www.webofscience.com/wos/woscc/full-record/WOS:{i:015}"
            papers.append(dict(title=f"Research on driving method {i}", year=2025, source="Journal",
                               type_label="Article", authors=["Author"], item_type="journalArticle",
                               directions=[direction], database_urls={"wos": url}, url=url))
        self.papers = papers
        self.selection = dict(topic="driving", question="Driving methods?", criteria="Relevant articles",
                              directions=["mapping", "planning"], archive=False, selected=papers[:1], reserves=papers[1:])
        self.report = {"search": {"wos": {"queries": {"one": {"state": "complete", "result": {"papers": papers}}}}}}

    async def run_delivery(self, selection, download):
        with patch.object(delivery, "download", download):
            await delivery.deliver(selection, self.report, self.folder, None, None, {}, lambda: None)

    async def test_same_direction_reserve_stops_at_target_and_resumes(self):
        calls = []
        async def download(paper, directory, *_):
            calls.append(paper["title"])
            if paper is self.papers[0]:
                return {"status": "full_text_unavailable", "routes_checked": True}
            directory.mkdir(exist_ok=True)
            path = directory / "verified.pdf"
            with pymupdf.open() as doc:
                doc.new_page().insert_text((30, 50), paper["title"])
                doc.save(path)
            return {"status": "verified", "path": str(path), "url": paper["url"]}

        await self.run_delivery(self.selection, download)
        self.assertEqual(calls, [p["title"] for p in (self.papers[0], self.papers[2])])
        self.assertEqual(self.report["delivery_summary"]["direction_full_text_shortfall"], {})
        self.assertEqual(self.report["delivery_summary"]["missing_full_text"][0]["title"], self.papers[0]["title"])
        self.assertEqual(self.report["selection"]["selected"], [self.papers[0], self.papers[2]])
        await self.run_delivery(self.selection, AsyncMock(side_effect=AssertionError("unexpected redownload")))
        self.assertEqual(len(list((self.folder/"ris").glob("*.ris"))), 2)
        saved = (self.folder/"文献题录.ris").read_text(encoding="utf-8")
        self.assertEqual(saved.count("AN  - WOS:"), 2)

    async def test_untraced_reserve_rejected_before_any_export(self):
        selection = copy.deepcopy(self.selection)
        selection["reserves"][0]["database_urls"] = {"open": "https://example.org/paper"}
        with self.assertRaisesRegex(ValueError, "缺少知网或 WoS"):
            await self.run_delivery(selection, AsyncMock())
        self.assertEqual(list(self.folder.iterdir()), [])

    async def test_search_verification_pauses_same_site_in_delivery(self):
        self.report["search"]["cnki"] = {"queries": {"paused": {"state": "pending",
                                         "result": {"status": "verification_required"}}}}
        selection = {**self.selection, "reserves": []}
        async def download(paper, directory, provider_call, paused):
            self.assertEqual(paused, {"cnki"})
            return {"status": "full_text_unavailable", "routes_checked": True}
        await self.run_delivery(selection, download)
        self.assertEqual(self.report["delivery_summary"]["pending_sources"], ["cnki"])

    async def test_pending_search_resumes_first_and_denial_stops_next_query(self):
        plan = {"queries": [{"id": name, "parameters": {"query": name}} for name in ("first", "second")]}
        state = {"queries": {"first": {"state": "failed"}, "second": {"state": "pending"}}}
        invoke = AsyncMock(return_value={"status": "access_denied"})
        with patch.object(workflow, "connect", connection), patch.object(workflow, "invoke", invoke):
            for retry in (False, False, True):
                await workflow.search_provider("wos", {"server": "test", "operations": {}},
                                               None, None, plan, state, lambda: None, retry)
        self.assertEqual([c.args[-1]["query"] for c in invoke.await_args_list], ["second", "second"])

    async def test_cnki_redirect_back_to_verification_keeps_profile_paused(self):
        import asyncio
        from cnki import verification as gate

        page = Mock()
        page.main_frame.url = "https://kns.cnki.net/verify/home"
        page.is_closed.return_value = False
        page.close = AsyncMock()
        marker = self.folder / "paused"
        with (patch.object(gate, "_pause_file", marker),
              patch.object(gate, "_pending_page", None),
              patch.object(gate, "_repeat_task", None),
              patch.object(gate, "_last_navigation", 0),
              patch.object(gate, "_silent_after_resume", False),
              patch.object(gate, "minimize_window", AsyncMock()),
              patch.object(gate, "bring_to_front", AsyncMock()),
              patch.object(gate, "active", AsyncMock(return_value=False))):
            await gate.pause_for_verification(page)
            navigate = page.on.call_args.args[1]
            page.main_frame.url = "https://kns.cnki.net/kns8s/AdvSearch"
            navigate(page.main_frame)
            self.assertEqual((await gate.resume_after_verification())["status"], "verification_required")
            page.main_frame.url = "https://kns.cnki.net/verify/home"
            navigate(page.main_frame)
            await asyncio.wait_for(gate._repeat_task, 1)
            page.close.assert_awaited_once()
            self.assertTrue(marker.exists())
            page.is_closed.return_value = True
            for pending in (page, None):
                with patch.object(gate, "_pending_page", pending):
                    state = await gate.resume_after_verification(continue_once=True)
                    self.assertEqual(state["status"], "verification_page_closed")
                    self.assertTrue(marker.exists())
            self.assertEqual((await gate.resume_after_verification())["status"], "resumed")
            self.assertFalse(marker.exists())

    async def test_delayed_wos_redirect_keeps_the_login_tab(self):
        page = Mock(url=wos_search.SEARCH_URL)
        async def redirected():
            page.url = "https://institution.example/login"
            return False
        page.locator.return_value.is_visible = redirected
        state = {"keep_open": False}
        with patch.object(wos_search, "bring_to_front", AsyncMock(return_value=True)), \
             patch.object(wos_search, "is_interactive_desktop", return_value=True):
            result = await wos_search.wait_for_search_form(page, state, login_wait=0)
        self.assertEqual(result["status"], "institutional_login_pending")
        self.assertTrue(state["keep_open"])
        page.goto.assert_not_called()

        # Hidden/sandboxed desktop must short-circuit without foregrounding or waiting
        state_hidden = {"keep_open": False}
        with patch.object(wos_search, "is_interactive_desktop", return_value=False), \
             patch.object(wos_search, "current_desktop_name", return_value="exebox-TEST"):
            hidden_res = await wos_search.wait_for_search_form(page, state_hidden, login_wait=30)
        self.assertEqual(hidden_res["status"], "institutional_login_pending")
        self.assertFalse(hidden_res["interactive_desktop"])
        self.assertEqual(hidden_res["desktop_name"], "exebox-TEST")
        self.assertEqual(hidden_res["waited_seconds"], 0)
        self.assertFalse(state_hidden["keep_open"])

    async def test_cnki_silent_after_resume_resets_after_clean_operation_and_detaches_listener(self):
        from cnki import verification as gate

        page = Mock()
        page.main_frame.url = "https://kns.cnki.net/verify/home"
        page.is_closed.return_value = False
        marker = self.folder / "nested" / "paused"

        @gate.guard_operation
        async def op():
            return {"status": "ok", "success": True}

        with (patch.object(gate, "_pause_file", marker),
              patch.object(gate, "_pending_page", None),
              patch.object(gate, "_pending_listener", None),
              patch.object(gate, "_last_navigation", 0.0),
              patch.object(gate, "_silent_after_resume", False),
              patch.object(gate, "minimize_window", AsyncMock()),
              patch.object(gate, "bring_to_front", AsyncMock()),
              patch.object(gate, "active", AsyncMock(return_value=False))):
            await gate.pause_for_verification(page)
            self.assertTrue(marker.exists())
            attached_listener = page.on.call_args.args[1]
            # Simulate >=4s stability window already elapsed
            gate._last_navigation -= 10
            state = await gate.resume_after_verification(continue_once=True)
            self.assertEqual(state["status"], "resumed")
            self.assertTrue(gate._silent_after_resume)
            page.remove_listener.assert_called_once_with("framenavigated", attached_listener)
            self.assertIsNone(gate._pending_listener)
            # Clean guarded operation resets _silent_after_resume so later verifications still pop up
            res = await op()
            self.assertEqual(res["status"], "ok")
            self.assertFalse(gate._silent_after_resume)

    async def test_delivery_waits_for_cnki_verification_once_and_retries(self):
        cnki_url = "https://kns.cnki.net/kcms2/article/abstract?v=abc"
        paper = dict(
            title="CNKI Test Paper [Review]", year=2025, source="测试期刊",
            type_label="期刊论文", authors=["张三"], item_type="journalArticle",
            directions=["planning"], database_urls={"cnki": cnki_url},
            doi="https://doi.org/10.1234/cnki.test", url=cnki_url,
        )
        selection = dict(
            topic="cnki-test", question="Q?", criteria="C",
            directions=["planning"], archive=False, selected=[paper], reserves=[],
        )
        report = {"search": {"cnki": {"queries": {"q1": {"state": "complete", "result": {"papers": [
            {"title": paper["title"], "url": cnki_url, "doi": "10.1234/cnki.test"}
        ]}}}}}}
        pdf_path = self.folder / "sources" / "ok.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        with pymupdf.open() as doc:
            doc.new_page().insert_text((30, 50), f"{paper['title']}\nDOI: 10.1234/cnki.test")
            doc.save(pdf_path)

        calls = []
        async def fake_invoke(client, ops, action, payload):
            calls.append(action)
            if action == "reuse_zotero_full_text":
                return {"full_text_status": "zotero_pdf_unavailable"}
            if action == "download" and calls.count("download") == 1:
                return {"status": "verification_required", "verification_required": True,
                        "verification_window_opened": True}
            if action == "download":
                return {"success": True, "status": "ok", "file_path": str(pdf_path)}
            return {"status": "unexpected"}

        providers = {
            "wos": {"server": "wos-local", "operations": {}},
            "cnki": {"server": "cnki-local", "operations": {}},
        }
        with (patch.object(delivery, "connect", connection),
              patch.object(delivery, "invoke", fake_invoke),
              patch.object(delivery, "wait_for_cnki_verification", AsyncMock(return_value=True)) as wait_mock):
            await delivery.deliver(selection, report, self.folder, None, None, providers, lambda: None)

        wait_mock.assert_awaited_once()
        self.assertEqual(calls.count("download"), 2)
        self.assertEqual(report["delivery_summary"]["verified_files"], 1)
        inventory_md = (self.folder / "文献清单.md").read_text(encoding="utf-8")
        self.assertIn(r"[CNKI Test Paper \[Review\]]", inventory_md)

    async def test_wos_url_with_query_suffix_and_doi_normalization_in_delivery(self):
        wos_url = "https://www.webofscience.com/wos/woscc/full-record/WOS:000123456789012?lang=en"
        paper = dict(
            title="WoS Suffix Paper", year=2025, source="Journal",
            type_label="Article", authors=["Author"], item_type="journalArticle",
            directions=["planning"], database_urls={"wos": wos_url},
            doi="https://doi.org/10.5555/test.1", url=wos_url,
        )
        seen_calls = []
        async def provider_call(name, action, params):
            seen_calls.append((name, action, params))
            return {"full_text_status": "authorized_pdf_unavailable"}

        result = await delivery.download(paper, self.folder / "sources", provider_call, set())
        self.assertEqual(result["status"], "full_text_unavailable")
        wos_search_calls = [p for n, a, p in seen_calls if n == "wos" and a == "search"]
        self.assertEqual(len(wos_search_calls), 1)
        self.assertEqual(wos_search_calls[0]["query"], "WOS:000123456789012")
        resolve_calls = [p for n, a, p in seen_calls if n == "wos" and a == "resolve_full_text"]
        self.assertEqual(resolve_calls[0]["doi"], "10.5555/test.1")

    async def test_workflow_fallback_without_parent_result_and_details_blocks_on_403(self):
        plan = {
            "details_limit": 2,
            "queries": [
                {"id": "primary", "parameters": {"query": "p"}},
                {"id": "backup", "fallback_for": "primary", "parameters": {"query": "b"}},
            ],
        }
        state = {"queries": {"primary": {"state": "failed"}}}
        invocations = []
        async def fake_invoke(client, ops, action, params):
            invocations.append((action, params))
            if action == "search":
                return {"status": "ok", "papers": [
                    {"title": "Paper A", "year": "2025", "url": "https://kns.cnki.net/kcms2/article/abstract?v=1"},
                    {"title": "Paper B", "year": "2025", "url": "https://kns.cnki.net/kcms2/article/abstract?v=2"},
                ]}
            return {"status": "access_denied"}

        with (patch.object(workflow, "hidden_desktop_blocker", return_value=None),
              patch.object(workflow, "connect", connection),
              patch.object(workflow, "invoke", fake_invoke)):
            await workflow.search_provider("cnki", {"server": "test", "operations": {}},
                                           None, None, plan, state, lambda: None)

        detail_calls = [p for a, p in invocations if a == "details"]
        self.assertEqual(len(detail_calls), 1)
        self.assertEqual(state["details"]["https://kns.cnki.net/kcms2/article/abstract?v=1"]["state"], "blocked")

    async def test_zotero_match_skips_standalone_notes_and_collection_paginates(self):
        import zotero_delivery

        class FakeClient:
            def __init__(self):
                self.calls = []

            async def get(self, url, params=None):
                self.calls.append((url, params))
                resp = Mock()
                resp.raise_for_status = Mock()
                if url.endswith("/items/top"):
                    resp.json.return_value = [
                        {"key": "NOTE0001", "data": {"itemType": "note", "note": "<p>standalone</p>"}},
                        {"key": "ITEM0001", "data": {
                            "itemType": "journalArticle", "title": "Target Paper",
                            "date": "2025", "creators": [{"lastName": "Smith"}], "collections": [],
                        }},
                    ]
                elif url.endswith("/collections/top"):
                    start = (params or {}).get("start", 0)
                    if start == 0:
                        resp.json.return_value = [
                            {"key": f"COL{i:03}", "data": {"name": f"Col {i}"}} for i in range(100)
                        ]
                    else:
                        resp.json.return_value = [{"key": "COL100", "data": {"name": "Target Collection"}}]
                return resp

        lib = zotero_delivery.LocalLibrary(FakeClient(), "srv")
        rec = zotero_delivery.ArchiveRecord(
            title="Target Paper", authors=["Smith"], year=2025,
            source="Journal", url="https://example.org/p", item_type="journalArticle",
        )
        matches = await lib.match(rec)
        self.assertEqual([m["key"] for m in matches], ["ITEM0001"])
        col_key = await lib.collection("Target Collection")
        self.assertEqual(col_key, "COL100")

    def test_provider_discovers_antigravity_mcp_config_and_pdf_meta_chinese_colon(self):
        import json
        import os
        import provider
        from cnki.pdf_meta import _DOI_RE

        match = _DOI_RE.search("DOI：10.13334/j.0258-8013.pcsee.240123。")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "10.13334/j.0258-8013.pcsee.240123")

        agy_dir = self.folder / "agy"
        agy_dir.mkdir()
        (agy_dir / "mcp_config.json").write_text(json.dumps({
            "mcpServers": {
                "cnki-local": {"command": "python", "args": ["server.py"], "env": {"PROFILE_DIR": "p"}}
            }
        }), encoding="utf-8")
        with patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": str(agy_dir), "CODEX_HOME": str(self.folder / "no-codex")}):
            cfg, _ = provider.server_config("cnki-local", None, None)
        self.assertEqual(cfg["command"], "python")
        self.assertEqual(cfg["env"]["PROFILE_DIR"], "p")

    async def test_wos_deliver_reused_pdf_does_not_fail_without_full_text_url(self):
        import wos_delivery

        record = {"title": "Sample Paper", "accession": "WOS:000000000000001",
                  "url": "https://www.webofscience.com/wos/woscc/full-record/WOS:000000000000001"}
        page = Mock(url=record["url"])
        stem = wos_delivery.delivery_stem(record["title"], accession=record["accession"])
        pdf_path = self.folder / (stem + ".pdf")
        with pymupdf.open() as doc:
            doc.new_page().insert_text((30, 50), "Sample Paper\nDOI: 10.1000/sample.1")
            doc.save(pdf_path)

        archive_mock = AsyncMock(return_value={"success": True})
        with (patch.object(wos_delivery, "export_ris", AsyncMock(return_value="DO  - 10.1000/sample.1\n")),
              patch("wos_archive.wos_archive", archive_mock)):
            await wos_delivery.deliver(page, record, self.folder, full_text=True, collection="Test")
        archive_mock.assert_awaited_once_with(
            str(self.folder / (stem + ".ris")), str(pdf_path), record["url"], "Test"
        )

    async def test_wos_apply_sort_dismisses_overlay_on_failure(self):
        from playwright.async_api import TimeoutError as BrowserTimeout

        page = Mock()
        sort_btn = Mock()
        sort_btn.inner_text = AsyncMock(return_value="Relevance")
        sort_btn.click = AsyncMock()
        failing_item = Mock()
        failing_item.count = AsyncMock(return_value=1)
        failing_item.wait_for = AsyncMock(side_effect=BrowserTimeout("timed out"))
        backdrop = Mock()
        backdrop.count = AsyncMock(return_value=1)
        backdrop.first.wait_for = AsyncMock()
        links = Mock()
        links.count = AsyncMock(return_value=0)

        def locator(sel):
            if sel == "#selectSortOption":
                return sort_btn
            if "times-cited-descending" in sel:
                m = Mock()
                m.first = failing_item
                return m
            if sel == ".cdk-overlay-backdrop-showing":
                return backdrop
            if sel == 'h3 a[href*="/full-record/"]':
                return links
            m = Mock()
            m.count = AsyncMock(return_value=0)
            return m

        page.locator = locator
        page.keyboard.press = AsyncMock()

        result = await wos_search._apply_sort(page, "citations")
        self.assertEqual(result, "unconfirmed")
        page.keyboard.press.assert_awaited_once_with("Escape")

    def test_wos_metadata_parsers_and_oa_html_parser(self):
        import wos_delivery

        authors = wos_search.parse_wos_authors(
            "Forrer, F (Forrer, Felicitas) [1] ; Rubo, M (Rubo, Marius) [2] ; Meyer, AH (Meyer, Andrea H.) [1] , [4]"
        )
        self.assertEqual(authors, ["Forrer, Felicitas", "Rubo, Marius", "Meyer, Andrea H."])

        inline = wos_search._parse_inline_biblio("Free Full Text\nVolume33Issue1Page163-173\nDOI10.1002/erv.3135")
        self.assertEqual(inline["volume"], "33")
        self.assertEqual(inline["issue"], "1")
        self.assertEqual(inline["pages"], "163-173")

        codes = wos_search._extract_index_codes([
            "Social Sciences Citation Index (SSCI)",
            "Science Citation Index Expanded (SCI-EXPANDED)",
            "in SSCI edition",
        ])
        self.assertEqual(codes, ["SSCI", "SCI-EXPANDED"])
        self.assertIsNotNone(wos_search._index_facet_pattern("AHCI").search("Arts & Humanities Citation Index (A&HCI)"))

        parser = wos_delivery.ArticlePDFLinks()
        parser.feed(
            '<head><meta HTTP-EQUIV="REFRESH" content="2; url=\'/retrieve/articleSelectSinglePerm?Redirect=https%3A%2F%2Fwww.sciencedirect.com%2Fscience%2Farticle%2Fpii%2FS123\'"/>'
            '<meta name="citation_pdf_url" content="https://example.org/paper.pdf"></head>'
            '<body><a href="/1660-4601/19/5/2848/pdf?version=1">Download PDF</a></body>'
        )
        self.assertEqual(len(parser.redirects), 1)
        self.assertIn("articleSelectSinglePerm", parser.redirects[0])
        self.assertEqual(parser.links, ["https://example.org/paper.pdf"])
        self.assertEqual(parser.body_links, ["/1660-4601/19/5/2848/pdf?version=1"])
        self.assertTrue(wos_delivery._looks_like_challenge_html("<title>Just a moment...</title><div class='cf-turnstile'>"))
        self.assertFalse(wos_delivery._looks_like_challenge_html("<title>Normal Academic Article</title>"))

    async def test_cnki_already_paused_vs_fresh_wait_and_profile_in_use(self):
        import provider
        from cnki import browser as cnki_browser, verification as gate

        marker = self.folder / "paused"
        marker.touch()
        called = False

        @gate.guard_operation
        async def sample_op(captcha_wait: int = 30):
            nonlocal called
            called = True
            return {"status": "ok"}

        with (patch.object(gate, "_pause_file", marker),
              patch.object(gate, "_pending_page", None),
              patch.object(cnki_browser, "schedule_idle_close", Mock())):
            res = await sample_op()
        self.assertFalse(called)
        self.assertTrue(res["already_paused"])
        self.assertFalse(res["verification_window_opened"])
        self.assertFalse(res["verification_waited"])
        self.assertFalse(await provider.wait_for_cnki_verification(res, AsyncMock()))

        # Fresh verification: waits passively and retries once upon resolution
        marker.unlink(missing_ok=True)
        page = Mock()
        page.is_closed.return_value = False
        attempts = 0

        @gate.guard_operation
        async def fresh_op(captcha_wait: int = 2):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                gate._pending_page = page
                marker.touch()
                return gate.verification_result()
            return {"status": "ok", "papers": [{"title": "Recovered"}]}

        with (patch.object(gate, "_pause_file", marker),
              patch.object(gate, "_pending_page", None),
              patch.object(gate, "_silent_after_resume", False),
              patch.object(gate, "is_interactive_desktop", return_value=True),
              patch.object(gate, "_wait_for_manual_verification", AsyncMock(return_value=(True, 3, "resumed"))) as wait_mock,
              patch.object(cnki_browser, "schedule_idle_close", Mock())):
            res2 = await fresh_op(captcha_wait=5)
        wait_mock.assert_awaited_once_with(5)
        self.assertEqual(attempts, 2)
        self.assertEqual(res2["status"], "ok")

        # Non-interactive hidden desktop short-circuits wait immediately and closes hidden tab
        marker.unlink(missing_ok=True)
        hidden_page = Mock()
        hidden_page.is_closed.return_value = False
        hidden_page.close = AsyncMock()

        @gate.guard_operation
        async def hidden_op(captcha_wait: int = 30):
            gate._pending_page = hidden_page
            marker.touch()
            return gate.verification_result()

        with (patch.object(gate, "_pause_file", marker),
              patch.object(gate, "_pending_page", None),
              patch.object(gate, "_silent_after_resume", False),
              patch.object(gate, "is_interactive_desktop", return_value=False),
              patch.object(gate, "current_desktop_name", return_value="exebox-SANDBOX"),
              patch.object(gate, "minimize_window", AsyncMock()),
              patch.object(gate, "_wait_for_manual_verification", AsyncMock()) as hidden_wait_mock,
              patch.object(cnki_browser, "schedule_idle_close", Mock())):
            res_hidden = await hidden_op(captcha_wait=60)
        hidden_wait_mock.assert_not_awaited()
        hidden_page.close.assert_awaited_once()
        self.assertFalse(res_hidden["interactive_desktop"])
        self.assertEqual(res_hidden["desktop_name"], "exebox-SANDBOX")
        self.assertEqual(res_hidden["verification_state"], "non_interactive_desktop")
        self.assertFalse(res_hidden["verification_window_opened"])
        self.assertFalse(res_hidden["verification_waited"])

        # Already waited in MCP: workflow wait_for_cnki_verification must not double-wait
        waited_res = gate.verification_result(already_paused=False, verification_window_opened=True,
                                              verification_waited=True, waited_seconds=30)
        call_cnki = AsyncMock()
        self.assertFalse(await provider.wait_for_cnki_verification(waited_res, call_cnki))
        call_cnki.assert_not_awaited()

        # Profile lock surfaces structured status
        @gate.guard_operation
        async def locked_op():
            raise cnki_browser.ProfileInUseError("profile locked")

        with (patch.object(gate, "_pause_file", self.folder / "none"),
              patch.object(cnki_browser, "schedule_idle_close", Mock())):
            res3 = await locked_op()
        self.assertEqual(res3["status"], "profile_in_use")

    async def test_cnki_idle_auto_close_respects_waiting_state(self):
        import asyncio
        from cnki import browser as cnki_browser, verification as gate

        close_mock = AsyncMock()
        with (patch.object(cnki_browser, "_context", object()),
              patch.object(cnki_browser, "_login_page_active", False),
              patch.object(cnki_browser, "close_context", close_mock),
              patch.object(gate, "is_busy_or_waiting", return_value=True)):
            cnki_browser.schedule_idle_close(0.03)
            await asyncio.sleep(0.08)
        close_mock.assert_not_awaited()

        with (patch.object(cnki_browser, "_context", object()),
              patch.object(cnki_browser, "_login_page_active", False),
              patch.object(cnki_browser, "close_context", close_mock),
              patch.object(gate, "is_busy_or_waiting", return_value=False)):
            cnki_browser.schedule_idle_close(0.03)
            await asyncio.sleep(0.08)
        close_mock.assert_awaited_once()

    async def test_workflow_already_paused_cnki_does_not_poll_resume(self):
        plan = {"queries": [{"id": "q1", "parameters": {"query": "SU='测试'"}}]}
        state = {}
        invoke = AsyncMock(return_value={
            "status": "verification_required",
            "verification_required": True,
            "already_paused": True,
            "verification_window_opened": False,
        })
        wait_mock = AsyncMock(return_value=True)
        with (patch.object(workflow, "hidden_desktop_blocker", return_value=None),
              patch.object(workflow, "connect", connection),
              patch.object(workflow, "invoke", invoke),
              patch.object(workflow, "wait_for_cnki_verification", wait_mock)):
            await workflow.search_provider("cnki", {"server": "cnki-local", "operations": {}},
                                           None, None, plan, state, lambda: None)
        wait_mock.assert_not_awaited()
        self.assertEqual(state["queries"]["q1"]["state"], "pending")

    async def test_targets_met_banner_and_scaffold_selection(self):
        # 1. Verify targets_met=True when direction shortfalls are 0 despite retained paywalled paper
        async def download(paper, directory, *_):
            if paper is self.papers[0]:
                return {
                    "status": "full_text_unavailable", "routes_checked": True,
                    "attempts": [{"access_classification": "paywall_or_no_access"}],
                }
            directory.mkdir(exist_ok=True)
            path = directory / "ok.pdf"
            with pymupdf.open() as doc:
                doc.new_page().insert_text((30, 50), paper["title"])
                doc.save(path)
            return {"status": "verified", "path": str(path), "url": paper["url"]}

        await self.run_delivery(self.selection, download)
        summary = self.report["delivery_summary"]
        self.assertEqual(summary["status"], "partial")
        self.assertTrue(summary["targets_met"])
        inv = (self.folder / "文献清单.md").read_text(encoding="utf-8")
        self.assertIn("目标已达成（保留暂缺全文题录）", inv)
        self.assertIn("出版商付费墙或无订阅权限", inv)

        # 2. Verify scaffold_selection merges WoS + CNKI and filters by accession/URL cleanly
        report = {
            "topic": "Test Topic",
            "plan": {
                "topic": "Test Topic", "question": "Q?", "scope": "2022-2026",
                "directions": ["D1", "D2"],
                "providers": {
                    "wos": {"queries": [{"id": "w1", "direction": "D1"}]},
                    "cnki": {"queries": [{"id": "c1", "direction": "D2"}]},
                },
            },
            "search": {
                "wos": {"queries": {"w1": {"state": "complete", "result": {"papers": [
                    {
                        "title": "Alpha Study", "accession": "WOS:0001", "year": 2025,
                        "url": "https://www.webofscience.com/wos/woscc/full-record/WOS:0001",
                        "authors": "Doe, J (Doe, Jane) [1] ; Roe, R (Roe, Richard) [2]",
                        "journal": "Journal A", "document_type": "Review", "doi": "10.1000/alpha",
                        "volume": "12", "issue": "3", "pages": "10-20", "open_access": True,
                    }
                ]}}}},
                "cnki": {
                    "queries": {"c1": {"state": "complete", "result": {"papers": [
                        {
                            "title": "中文综述", "year": "2024", "journal": "心理学报",
                            "authors": "张三; 李四", "document_type": "CJFD",
                            "url": "https://kns.cnki.net/kcms2/article/abstract?v=xyz",
                        }
                    ]}}},
                    "details": {
                        "https://kns.cnki.net/kcms2/article/abstract?v=xyz": {
                            "state": "complete",
                            "result": {"status": "ok", "doi": "10.1000/cnki1", "abstract": "摘要内容", "authors": ["张三", "李四"]},
                        }
                    },
                },
            },
        }
        draft = workflow.scaffold_selection(report, ids=["WOS:0001", "https://kns.cnki.net/kcms2/article/abstract?v=xyz"])
        self.assertEqual(len(draft["selected"]), 2)
        first, second = draft["selected"]
        self.assertEqual(first["authors"], ["Doe, Jane", "Roe, Richard"])
        self.assertEqual(first["type_label"], "综述")
        self.assertEqual(first["volume"], "12")
        self.assertTrue(first["open_access"])
        self.assertEqual(second["authors"], ["张三", "李四"])
        self.assertEqual(second["doi"], "10.1000/cnki1")
        self.assertEqual(second["directions"], ["D2"])

    def test_wos_clean_abstract_rejects_heading_only_capture(self):
        body = (
            "Title Line\n"
            "Abstract\n"
            "Background: Self-help interventions reduce depressive symptoms.\n"
            "Methods: A randomized controlled trial was conducted.\n"
            "Keywords\n"
            "depression; self-help\n"
        )
        # Heading-only DOM capture must fall back to body extraction
        self.assertEqual(
            wos_search._clean_wos_abstract("Abstract", body),
            "Background: Self-help interventions reduce depressive symptoms.\n"
            "Methods: A randomized controlled trial was conducted.",
        )
        self.assertEqual(
            wos_search._clean_wos_abstract("Abstract:", body),
            "Background: Self-help interventions reduce depressive symptoms.\n"
            "Methods: A randomized controlled trial was conducted.",
        )
        # DOM capture with leading heading prefix is stripped cleanly
        self.assertEqual(
            wos_search._clean_wos_abstract("Abstract: Real abstract text.", ""),
            "Real abstract text.",
        )
        # Empty input yields None
        self.assertIsNone(wos_search._clean_wos_abstract("Abstract", "No abstract section"))

    async def test_cnki_campus_cookie_recognition_and_polite_interval(self):
        import time
        from urllib.parse import quote
        from cnki import browser as cnki_browser, verification as gate

        ctx = Mock()
        future = time.time() + 3600
        past = time.time() - 60
        login_json = quote('{"ShowName":"长安大学","UserName":"chd"}')
        ctx.cookies = AsyncMock(return_value=[
            {"name": "Ecp_LoginStuts", "value": login_json, "expires": future},
            {"name": "LID", "value": "abc", "expires": future},
            {"name": "Ecp_session", "value": "stale", "expires": past},
        ])
        sig = await cnki_browser._cookie_login_signals(ctx)
        self.assertTrue(sig["hit"])
        self.assertEqual(sig["org"], "长安大学")
        self.assertIn("Ecp_LoginStuts", sig["names"])
        self.assertNotIn("Ecp_session", sig["names"])

        # Polite interval sleeps when consecutive throttled operations happen too quickly
        slept = []
        async def fake_sleep(sec):
            slept.append(sec)

        with (patch.object(gate, "MIN_REQUEST_INTERVAL", 2.0),
              patch.object(gate, "_last_request_at", gate.asyncio.get_running_loop().time()),
              patch.object(gate.asyncio, "sleep", fake_sleep)):
            await gate._apply_polite_interval("details")
            await gate._apply_polite_interval("check_login_status")
        self.assertEqual(len(slept), 1)
        self.assertGreaterEqual(slept[0], 1.5)


class Round2RegressionTests(unittest.IsolatedAsyncioTestCase):
    """R2-1 … R2-5：知网暂停状态机、Windows 长路径、WoS 下载去重、OUP OA、Skill 同步。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    # ── R2-2：Windows MAX_PATH ──────────────────────────────
    def test_long_title_delivery_path_fits_windows_max_path(self):
        import wos_delivery

        title = ("Generative spatial artificial intelligence for sustainable smart cities: "
                 "A pioneering large flow model for urban digital twin")
        deep = self.folder
        while len(str(deep)) < 150:
            deep = deep / ("nested-segment-" + "x" * 8)
        deep.mkdir(parents=True, exist_ok=True)

        ris = wos_delivery.delivery_path(deep, title, ".ris", accession="WOS:001424275700001")
        pdf = wos_delivery.delivery_path(deep, title, ".pdf", accession="WOS:001424275700001")
        self.assertLessEqual(len(str(ris)), wos_delivery.MAX_PATH_CHARS)
        self.assertLessEqual(len(str(pdf)), wos_delivery.MAX_PATH_CHARS)
        self.assertIn("[WOS-001424275700001]", ris.name)
        self.assertTrue(ris.name.startswith("Generative spatial"))
        # 短目录下题名段按 TITLE_CHARS 截断，仍保留可辨认的开头
        shallow = wos_delivery.delivery_path(self.folder, title, ".ris",
                                             accession="WOS-001424275700001")
        segment = shallow.stem.split(" [")[0]
        self.assertTrue(wos_delivery._clean_title(title).startswith(segment))
        self.assertLessEqual(len(segment), wos_delivery.TITLE_CHARS)
        # 原始症状就是「连 RIS 都写不进去」；这里真的落盘一次。
        ris.write_text("TY  - JOUR\n", encoding="utf-8")
        self.assertTrue(ris.is_file())
        self.assertEqual(ris.stem.split(" [")[0], pdf.stem.split(" [")[0])

        # 旧版 150 字节命名（只在不超 MAX_PATH 的目录里写得下）仍能被续办找回
        long_title = "Deep residual attention networks for long horizon forecasting in smart grids " * 3
        legacy_dir = self.folder
        new_pdf = wos_delivery.delivery_path(legacy_dir, long_title, ".pdf")
        legacy_pdf = legacy_dir / (wos_delivery.legacy_delivery_stem(long_title) + ".pdf")
        self.assertNotEqual(new_pdf, legacy_pdf)
        legacy_pdf.write_bytes(b"%PDF-1.4")
        self.assertEqual(wos_delivery.pdf_destination(long_title, None, None, str(legacy_dir)), legacy_pdf)
        self.assertLessEqual(len(str(new_pdf)), wos_delivery.MAX_PATH_CHARS)

    # ── R2-3b：机构库页面只约同域 PDF ──────────────────────
    def test_institution_page_ignores_cross_domain_reference_pdfs(self):
        import wos_delivery

        html = (
            '<head><meta name="citation_pdf_url" '
            'content="https://infoscience.epfl.ch/bitstream/handle/1/2/paper.pdf"></head>'
            '<body>'
            '<a href="/bitstream/handle/20.500.14299/246949/main.pdf">Download PDF</a>'
            '<a href="https://arxiv.org/pdf/2305.00510v4">ref</a>'
            '<a href="https://proceedings.neurips.cc/paper/2020/file/1457c0d6bfcb4967418bfb8ac142f64aPaper.pdf">r2</a>'
            '</body>'
        )
        parser = wos_delivery.ArticlePDFLinks("https://infoscience.epfl.ch/handle/20.500.14299/246949")
        parser.feed(html)
        self.assertEqual(parser.links, ["https://infoscience.epfl.ch/bitstream/handle/1/2/paper.pdf"])
        self.assertEqual(parser.body_links, ["/bitstream/handle/20.500.14299/246949/main.pdf"])
        self.assertEqual(len(parser.external_links), 2)
        self.assertTrue(any("arxiv.org" in url for url in parser.external_links))

        dspace7 = wos_delivery.ArticlePDFLinks("https://infoscience.epfl.ch/handle/x")
        dspace7.feed('<a href="/server/api/core/bitstreams/abc/content">PDF</a>')
        self.assertEqual(dspace7.body_links, ["/server/api/core/bitstreams/abc/content"])

    # ── R2-3a：同一堵墙只撞一次 ────────────────────────────
    async def test_publisher_wall_is_skipped_after_first_block(self):
        import wos_delivery

        challenged = {"www.sciencedirect.com"}
        redirects = {"linkinghub.elsevier.com": "www.sciencedirect.com"}
        reason, target = wos_delivery._skip_blocked_host(
            "https://linkinghub.elsevier.com/retrieve/pii/S1566253524001", challenged, redirects)
        self.assertEqual((reason, target), ("skipped_challenged_redirect", "www.sciencedirect.com"))
        reason, _ = wos_delivery._skip_blocked_host(
            "https://www.sciencedirect.com/science/article/pii/S1566253524001", challenged, redirects)
        self.assertEqual(reason, "skipped_challenged_host")
        reason, _ = wos_delivery._skip_blocked_host("https://arxiv.org/pdf/2305.00510v4",
                                                    challenged, redirects)
        self.assertIsNone(reason)

        # 多跳链：doi.org → linkinghub → sciencedirect 也要被识别出来
        chain = {"doi.org": "linkinghub.elsevier.com",
                 "linkinghub.elsevier.com": "www.sciencedirect.com"}
        reason, target = wos_delivery._skip_blocked_host(
            "https://doi.org/10.1016/j.inffus.2024.102606", challenged, chain)
        self.assertEqual((reason, target), ("skipped_challenged_redirect", "www.sciencedirect.com"))

    async def test_save_pdf_does_not_repeat_the_linkinghub_wall(self):
        import wos_delivery

        record = {"title": "Fusion paper", "accession": "WOS:001291047000001",
                  "url": "https://www.webofscience.com/wos/woscc/full-record/WOS:001291047000001"}
        requests: list[str] = []

        class Response:
            def __init__(self, url):
                self.url = url
                self.status = 200
                self.ok = True
                self.headers = {"content-type": "text/html; charset=utf-8"}

            async def body(self):
                return b"<html><body>article shell</body></html>"

            async def dispose(self):
                pass

        page = Mock()
        page.url = record["url"]
        page.context = Mock()

        async def request_get(url, **kwargs):
            requests.append(url)
            return Response(url)

        page.request.get = request_get
        tab = Mock()
        tab.url = "https://www.sciencedirect.com/science/article/pii/S1566253524001"
        tab.is_closed = Mock(return_value=False)
        tab.goto = AsyncMock()
        tab.close = AsyncMock()
        tab.wait_for_url = AsyncMock()
        tab.wait_for_load_state = AsyncMock()

        async def evaluate(script, *args):
            if "hasTurnstile" in script:
                return {"title": "Are you a robot?", "text": "verify you are human",
                        "hasTurnstile": True}
            return {"title": "", "refresh": None}

        tab.evaluate = evaluate
        links = ["https://linkinghub.elsevier.com/retrieve/pii/S1566253524001",
                 "https://linkinghub.elsevier.com/retrieve/pii/S1566253524001?showall=true"]

        with (patch.object(wos_delivery, "article_links", AsyncMock(return_value=links)),
              patch.object(wos_delivery, "background_page", AsyncMock(return_value=tab)),
              patch.object(wos_delivery, "resolve_full_text",
                           AsyncMock(return_value={"full_text_status": "authorized_pdf_unavailable"}))):
            result = await wos_delivery.save_pdf(page, record, self.folder / "x.pdf", None)

        attempts = result["publisher_attempts"]
        challenges = [a for a in attempts if a.get("result") == "bot_challenge_blocked"]
        skipped = [a for a in attempts if a.get("result") == "skipped_challenged_redirect"]
        self.assertEqual(len(challenges), 1)
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["redirect_host"], "www.sciencedirect.com")
        self.assertEqual(len(requests), 1)  # 第二个 linkinghub 入口被直接跳过，不再发请求

    # ── R2-4：OUP Gold OA 标识 ─────────────────────────────
    async def test_full_record_uses_openalex_when_badge_missing(self):
        page = Mock()
        section = Mock()
        section.wait_for = AsyncMock()
        page.get_by_role.return_value = section
        text_locator = Mock()
        text_locator.first = Mock()
        text_locator.first.wait_for = AsyncMock()
        page.get_by_text.return_value = text_locator

        def locator(selector):
            node = Mock()
            node.first = Mock()
            node.first.wait_for = AsyncMock()
            node.first.count = AsyncMock(return_value=0)
            node.count = AsyncMock(return_value=1 if "editionWOS" in selector else 0)
            node.inner_text = AsyncMock(return_value="")
            return node

        page.locator.side_effect = locator
        dom = {
            "title": "Policy learning in the platform economy", "title_meta": None,
            "title_document": None, "authors_standard": ["Doe, J"],
            "authors_display": [], "journal": "Policy and Society",
            "volume": "43", "issue": "2", "pages": "100-120", "article_number": None,
            "pubdate": "2024", "doi": "10.1093/polsoc/puae025",
            "document_types": ["Article"], "abstract": "Open access abstract.",
            "editions": ["Social Sciences Citation Index (SSCI)"], "jcr_editions": [],
            "oa_labels": [],
        }
        page.evaluate = AsyncMock(return_value=dom)
        record = {"title": "", "accession": "WOS:001281754400001", "citation_scope": "WOSCC",
                  "url": "https://www.webofscience.com/wos/woscc/full-record/WOS:001281754400001"}
        lookup = AsyncMock(return_value={"is_oa": True, "oa_status": "gold"})
        with patch.object(wos_search, "_open_access_from_openalex", lookup):
            await wos_search._extract_full_record_data(page, record)
        self.assertTrue(record["open_access"])
        self.assertEqual(record["open_access_labels"], ["OpenAlex: gold"])
        self.assertEqual(record["oa_status"], "gold")
        lookup.assert_awaited_once_with("10.1093/polsoc/puae025")

        # 页面已有徽章时不再额外回查
        record2 = dict(record)
        record2.pop("open_access_labels", None)
        dom2 = dict(dom, oa_labels=["Open Access"])
        page.evaluate = AsyncMock(return_value=dom2)
        lookup.reset_mock()
        with patch.object(wos_search, "_open_access_from_openalex", lookup):
            await wos_search._extract_full_record_data(page, {**record2, "title": ""})
        lookup.assert_not_awaited()

    # ── R2-1：知网暂停状态机 ───────────────────────────────
    async def test_cnki_pause_expires_and_probes_instead_of_deadlocking(self):
        import json as jsonlib
        import time
        from cnki import browser as cnki_browser, verification as gate

        marker = self.folder / "paused"
        ran = []

        @gate.guard_operation
        async def op():
            ran.append(1)
            return {"status": "ok"}

        with (patch.object(gate, "_pause_file", marker),
              patch.object(gate, "_pending_page", None),
              patch.object(gate, "_silent_after_resume", False),
              patch.object(gate, "_last_request_at", 0.0),
              patch.object(gate.random, "uniform", return_value=0.0),
              patch.object(cnki_browser, "schedule_idle_close", Mock())):
            gate._note_challenge("blockPuzzle")
            blocked = await op()
            self.assertFalse(ran)
            self.assertTrue(blocked["already_paused"])
            self.assertTrue(blocked["can_auto_resume"])
            self.assertIs(blocked["verification_window_opened"], False)
            self.assertLessEqual(blocked["retry_after_seconds"], 8)

            # 冷却期内用户主动重跑：自动重新探测，而不是陈旧标记直接拒绝
            marker.write_text(jsonlib.dumps({"paused_at": time.time() - 20, "streak": 1,
                                             "reason": "blockPuzzle"}), encoding="utf-8")
            recovered = await op()
            self.assertEqual(recovered["status"], "ok")
            self.assertEqual(len(ran), 1)
            self.assertFalse(marker.exists())

            # 连续触发才升级冷却，且封顶
            self.assertEqual(gate._note_challenge("clickWord")["streak"], 1)
            self.assertEqual(gate._note_challenge("clickWord")["streak"], 2)
            self.assertGreater(gate.cooldown_seconds(2), gate.cooldown_seconds(1))
            self.assertLessEqual(gate.cooldown_seconds(9), gate.PAUSE_COOLDOWN_MAX)

            # 冷却过后自动放行
            marker.write_text(jsonlib.dumps({"paused_at": time.time() - gate.PAUSE_COOLDOWN - 5,
                                             "streak": 1, "reason": "blockPuzzle"}), encoding="utf-8")
            self.assertEqual((await op())["status"], "ok")
            self.assertEqual(len(ran), 2)

    async def test_cnki_login_status_reads_cookie_file_without_browser(self):
        import json as jsonlib
        import time
        from urllib.parse import quote
        from cnki import browser as cnki_browser

        cookie_file = self.folder / "cookies.json"
        cookie_file.write_text(jsonlib.dumps([
            {"name": "_shibsession_abcdef", "value": "x", "domain": ".cnki.net",
             "path": "/", "expires": time.time() + 600},
            {"name": "last_org", "value": quote("长安大学"), "domain": ".cnki.net",
             "path": "/", "expires": -1},
        ], ensure_ascii=False), encoding="utf-8")

        with (patch.object(cnki_browser, "_context", None),
              patch.object(cnki_browser, "COOKIE_FILE", str(cookie_file)),
              patch.object(cnki_browser, "get_context",
                           AsyncMock(side_effect=AssertionError("browser started")))):
            result = await cnki_browser.check_login_status()
            self.assertTrue(result["logged_in"])
            self.assertEqual(result["probe"], "cookie_file")
            self.assertEqual(result["org"], "长安大学")
            self.assertLess(result["elapsed_seconds"], 0.5)

            cookie_file.write_text("[]", encoding="utf-8")
            empty = await cnki_browser.check_login_status(probe=False)
            self.assertFalse(empty["logged_in"])
            self.assertEqual(empty["probe"], "none")
            self.assertEqual(empty["status"], "login_unconfirmed")

    async def test_workflow_skips_cnki_on_hidden_desktop(self):
        plan = {"queries": [{"id": "q1", "parameters": {"query": "SU='测试'"}}]}
        state = {}
        with (patch.object(workflow, "hidden_desktop_blocker", return_value="exebox-ABC"),
              patch.object(workflow, "connect",
                           Mock(side_effect=AssertionError("should not launch a browser")))):
            await workflow.search_provider("cnki", {"server": "cnki-local", "operations": {}},
                                           None, None, plan, state, lambda: None)
        self.assertEqual(state["environment"]["status"], "non_interactive_desktop")
        self.assertIn("exebox-ABC", state["error"])
        self.assertIn("cnki", workflow.incomplete_sources({"search": {"cnki": state}}))

    async def test_workflow_cnki_details_default_off(self):
        plan = {"topic": "t", "providers": {"cnki": {"queries": [
            {"id": "q1", "parameters": {"query": "SU='测试'"}}]}}}
        report = {"topic": "t"}
        calls = []

        async def fake_invoke(client, ops, action, params):
            calls.append(action)
            return {"status": "ok", "papers": [
                {"title": "A", "year": 2025, "url": "https://kns.cnki.net/kcms2/article/abstract?v=1"}]}

        providers = {"cnki": {"server": "cnki-local", "operations": {}}}
        with (patch.object(workflow, "connect", connection),
              patch.object(workflow, "invoke", fake_invoke),
              patch.object(workflow, "hidden_desktop_blocker", return_value=None)):
            await workflow.search(plan, report, None, None, providers, lambda: None)

        self.assertEqual(calls, ["search"])
        self.assertEqual(report["plan"]["providers"]["cnki"]["details_limit"], 0)

    # ── R2-5：Skill 安装目录同步 ───────────────────────────
    def test_sync_skill_is_idempotent_and_detects_drift(self):
        import importlib.util
        import hashlib

        repo = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("sync_skill", repo / "scripts/sync_skill.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        files = module.source_files()
        self.assertIn("scripts/workflow.py", files)
        self.assertNotIn("SKILL_BUILD.json", files)
        manifest = module.build_manifest(files)
        target = self.folder / "installed"
        first = module.sync(target, files, manifest, clean=False)
        self.assertGreater(first["copied"], 0)
        self.assertEqual(module.check(target, files, manifest)["status"], "current")
        self.assertEqual(module.sync(target, files, manifest, clean=False)["copied"], 0)

        (target / "scripts/workflow.py").write_text("# stale copy\n", encoding="utf-8")
        drift = module.check(target, files, manifest)
        self.assertEqual(drift["status"], "outdated")
        self.assertIn("scripts/workflow.py", [item["file"] for item in drift["drift"]])
        self.assertEqual(module.sync(target, files, manifest, clean=False)["copied"], 1)

        stale_manifest = self.folder / "no-manifest"
        self.assertEqual(module.check(stale_manifest, files, manifest)["status"], "missing_manifest")
        self.assertEqual(hashlib.sha256(b"x").hexdigest(),
                         "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881")

    def test_workflow_warns_when_installed_copy_is_stale(self):
        import hashlib
        import json as jsonlib

        fake_skill = self.folder / "installed-skill"
        (fake_skill / "scripts").mkdir(parents=True)
        (fake_skill / "scripts/workflow.py").write_text("v1", encoding="utf-8")
        manifest = {"files": {"scripts/workflow.py": hashlib.sha256(b"v1").hexdigest()}}
        (fake_skill / "SKILL_BUILD.json").write_text(jsonlib.dumps(manifest), encoding="utf-8")
        with patch.object(workflow, "SKILL", fake_skill):
            self.assertIsNone(workflow.installation_warning())
            (fake_skill / "scripts/workflow.py").write_text("v2", encoding="utf-8")
            self.assertIn("不一致", workflow.installation_warning())
            (fake_skill / "scripts/workflow.py").unlink()
            self.assertIn("不一致", workflow.installation_warning())
            (fake_skill / "SKILL_BUILD.json").unlink()
            self.assertIn("SKILL_BUILD.json", workflow.installation_warning())

    def test_cnki_download_filename_respects_path_budget(self):
        from cnki import download as cnki_download

        long_title = "面向城市数字孪生的生成式空间人工智能大流模型研究" * 6
        name = cnki_download._safe_filename(long_title, ".pdf", self.folder)
        self.assertTrue(name.endswith(".pdf"))
        self.assertLessEqual(len(name) - 4, cnki_download._TITLE_CHARS)
        self.assertTrue(long_title.startswith(name[:-4]))

        deep = self.folder
        while len(str(deep)) < 150:
            deep = deep / ("nested-segment-" + "x" * 8)
        deep.mkdir(parents=True, exist_ok=True)
        deep_name = cnki_download._safe_filename(long_title, ".pdf", deep)
        self.assertLessEqual(len(str(deep / deep_name)), cnki_download._MAX_PATH_CHARS)
        (deep / deep_name).write_bytes(b"%PDF-1.4")
        self.assertTrue((deep / deep_name).is_file())

    async def test_cnki_manual_verification_window_is_never_stolen(self):
        """点选文字验证靠人工：冷却到期也不许收走窗口，人工完成后再自动续办。"""
        import json as jsonlib
        import time
        from cnki import browser as cnki_browser, verification as gate

        marker = self.folder / "paused"
        page = Mock()
        page.is_closed.return_value = False
        page.close = AsyncMock()
        ran = []

        @gate.guard_operation
        async def op():
            ran.append(1)
            return {"status": "ok"}

        def pause_state(age):
            return jsonlib.dumps({"paused_at": time.time() - age, "streak": 1,
                                  "reason": "clickWord"}, ensure_ascii=False)

        # 1) 冷却早已到期，但验证页仍在等待人工 → 不关闭窗口、不发起新请求
        marker.write_text(pause_state(gate.PAUSE_COOLDOWN + 120), encoding="utf-8")
        closer = AsyncMock()
        with (patch.object(gate, "_pause_file", marker),
              patch.object(gate, "_pending_page", page),
              patch.object(gate, "_pending_listener", None),
              patch.object(gate, "_silent_after_resume", False),
              patch.object(gate, "active", AsyncMock(return_value=True)),
              patch.object(gate, "close_repeated_page", closer),
              patch.object(cnki_browser, "schedule_idle_close", Mock())):
            blocked = await op()
        self.assertEqual(ran, [])
        self.assertTrue(blocked["already_paused"])
        self.assertTrue(blocked["verification_window_opened"])
        self.assertNotIn("retry_after_seconds", blocked)
        self.assertIn("等待人工完成", blocked["message"])
        closer.assert_not_awaited()
        page.close.assert_not_awaited()
        self.assertTrue(marker.exists())

        # 2) 人工点完、页面离开验证页 → 下一次调用自动续办并收起任务页
        marker.write_text(pause_state(gate.PAUSE_COOLDOWN + 120), encoding="utf-8")
        closer = AsyncMock()
        with (patch.object(gate, "_pause_file", marker),
              patch.object(gate, "_pending_page", page),
              patch.object(gate, "_pending_listener", None),
              patch.object(gate, "_silent_after_resume", False),
              patch.object(gate, "active", AsyncMock(return_value=False)),
              patch.object(gate, "close_repeated_page", closer),
              patch.object(cnki_browser, "schedule_idle_close", Mock())):
            resumed = await op()
        self.assertEqual(resumed["status"], "ok")
        self.assertEqual(len(ran), 1)
        closer.assert_awaited_once()
        self.assertFalse(marker.exists())


class ClickWordSolverTests(unittest.IsolatedAsyncioTestCase):
    """点选文字（clickWord）自动尝试：提示解析、定位、点击顺序与降级。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    def _render_captcha(self, words, decoy="中"):
        from PIL import Image as PILImage, ImageDraw, ImageFont
        from cnki import clickword

        img = PILImage.new("RGB", (310, 155), (236, 232, 228))
        draw = ImageDraw.Draw(img)
        for name, filename in clickword._FONT_CANDIDATES:
            font_path = clickword._windows_font(filename)
            if font_path:
                break
        else:
            raise unittest.SkipTest("运行环境没有可用的中文字体，跳过点选字形用例")
        # 合成图与模板用同一款字体，避免不同机器字体可用性差异导致误判
        self.font_entry = (name, filename)
        font = ImageFont.truetype(font_path, 30)
        spots = [(30, 20), (120, 60), (220, 95), (60, 100)]
        colors = [(36, 200, 60), (200, 40, 160), (20, 60, 200), (210, 170, 20)]
        placed = {}
        for index, text in enumerate(list(words) + [decoy]):
            x, y = spots[index]
            draw.text((x, y), text, fill=colors[index], font=font)
            left, top, right, bottom = draw.textbbox((x, y), text, font=font)
            placed[text] = ((left + right) / 2.0, (top + bottom) / 2.0)
        return img, placed

    def test_parse_prompt_extracts_ordered_words(self):
        from cnki import clickword

        self.assertEqual(clickword.parse_prompt("请依次点击【应,活,也 】"), ["应", "活", "也"])
        self.assertEqual(clickword.parse_prompt("请依次点击【应、活】"), ["应", "活"])
        self.assertEqual(clickword.parse_prompt("请完成安全验证"), [])

    def test_candidates_find_glyph_blocks(self):
        """切分只依赖颜色/形状，与识别质量解耦：至少切出提示需要的 3 个块。"""
        from cnki import clickword

        img, _placed = self._render_captcha(["应", "活", "也"])
        comps = clickword.candidates(img)
        self.assertGreaterEqual(len(comps), 3)
        for comp in comps:
            x0, y0, x1, y1 = comp["box"]
            self.assertTrue(0 <= x0 < x1 <= img.width, comp["box"])
            self.assertTrue(0 <= y0 < y1 <= img.height, comp["box"])
            self.assertIsNotNone(comp["glyph"])

    async def test_solve_clicks_in_prompt_order_with_mapped_coordinates(self):
        """点击阶段：坐标按显示比例映射、顺序与提示一致、缺字时放弃。"""
        from cnki import clickword

        img = Image.new("RGB", (310, 155), (236, 232, 228))
        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        clicks = []

        page = Mock()
        page.url = "https://kns.cnki.net/verify/home?captchaType=clickWord"
        prompt_locator = Mock()
        prompt_locator.inner_text = AsyncMock(return_value="请依次点击【应,活,也 】")
        image_locator = Mock()
        image_locator.get_attribute = AsyncMock(return_value=f"data:image/png;base64,{encoded}")
        image_locator.bounding_box = AsyncMock(return_value={"x": 100.0, "y": 50.0,
                                                             "width": 620.0, "height": 310.0})
        container = Mock()
        container.first = prompt_locator
        image_container = Mock()
        image_container.first = image_locator

        def locator(selector):
            return container if "verify-msg" in selector else image_container

        page.locator.side_effect = locator
        page.mouse.move = AsyncMock()
        page.mouse.click = AsyncMock(side_effect=lambda x, y, delay=0: clicks.append((x, y)))
        canned = {
            "words": ["应", "活", "也"],
            "chosen": {
                "应": {"center": [40.0, 30.0]},
                "活": {"center": [150.0, 90.0]},
                "也": {"center": [250.0, 120.0]},
            },
            "complete": True,
        }

        with (patch.object(clickword, "solve_image", return_value=canned),
              patch.object(clickword, "_wait_outcome", AsyncMock(return_value=True)),
              patch.object(clickword.random, "uniform", return_value=0.0)):
            outcome = await clickword.solve(page)

        self.assertTrue(outcome["solved"])
        self.assertEqual(len(clicks), 3)
        # 图片按 2 倍显示、左上角在 (100,50)
        expected = [(100.0 + 40 * 2, 50.0 + 30 * 2),
                    (100.0 + 150 * 2, 50.0 + 90 * 2),
                    (100.0 + 250 * 2, 50.0 + 120 * 2)]
        for (x, y), (ex, ey) in zip(clicks, expected):
            self.assertAlmostEqual(x, ex, delta=0.5)
            self.assertAlmostEqual(y, ey, delta=0.5)

    async def test_solve_abstains_when_prompt_missing(self):
        from cnki import clickword

        page = Mock()
        page.url = "https://kns.cnki.net/verify/home"
        prompt_locator = Mock()
        prompt_locator.inner_text = AsyncMock(return_value="请完成安全验证")
        container = Mock()
        container.first = prompt_locator
        page.locator.return_value = container
        page.mouse.click = AsyncMock()
        outcome = await clickword.solve(page)
        self.assertFalse(outcome["solved"])
        self.assertEqual(outcome["reason"], "prompt_unparsed")
        page.mouse.click.assert_not_awaited()

    async def test_is_click_word_detects_component(self):
        from cnki import clickword

        page = Mock()
        page.url = "https://kns.cnki.net/verify/home?captchaType=clickWord"
        self.assertTrue(await clickword.is_click_word(page))

        page2 = Mock()
        page2.url = "https://kns.cnki.net/verify/home"
        counts = {"app-full-record-links": 0}

        def locator(selector):
            node = Mock()
            node.count = AsyncMock(return_value=0 if "verify-move-block" in selector else 1)
            if "verify-msg" in selector:
                inner = Mock()
                inner.inner_text = AsyncMock(return_value="请依次点击【甲,乙】")
                node.first = inner
            return node

        page2.locator.side_effect = locator
        self.assertTrue(await clickword.is_click_word(page2))
        self.assertFalse(clickword.enabled())


class ChainReviewTests(unittest.IsolatedAsyncioTestCase):
    """全链路复查补充：API 版拼图定位、换判前置条件、常驻服务回退。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    async def test_resident_endpoint_falls_back_to_stdio(self):
        import provider

        calls = []

        @asynccontextmanager
        async def broken_http(*args, **kwargs):
            calls.append("http")
            raise OSError("connection refused")
            yield  # pragma: no cover

        @asynccontextmanager
        async def fake_stdio(*args, **kwargs):
            calls.append("stdio")
            yield [object(), object()]

        class FakeSession:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def initialize(self):
                return None

        with (patch.object(provider, "resident_endpoint", return_value={"url": "http://127.0.0.1:9/mcp"}),
              patch("mcp.client.streamable_http.streamablehttp_client", broken_http),
              patch("mcp.client.stdio.stdio_client", fake_stdio),
              patch("mcp.ClientSession", FakeSession),
              patch.object(provider, "server_config", return_value=({"command": "python", "args": []}, Path(".")))):
            async with provider.connect("cnki-local", None, None) as client:
                self.assertIsInstance(client, FakeSession)
        self.assertEqual(calls, ["http", "stdio"])


class WosDownloadPathTests(unittest.IsolatedAsyncioTestCase):
    """验证补全后的 WoS 下载路径：overlay 菜单、嵌入式 PDF、多源 OA 与封面页核验。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    def _make_pdf(self, pages: list[str]) -> bytes:
        with pymupdf.open() as doc:
            for text in pages:
                doc.new_page().insert_text((30, 50), text)
            return doc.tobytes()

    def test_article_pdf_links_parses_iframe_ieee_plos_and_wiley(self):
        import wos_delivery

        html = """
        <html><body>
          <a href="/stamp/stamp.jsp?tp=&amp;arnumber=10123456">PDF</a>
          <iframe src="https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&amp;arnumber=10123456"></iframe>
          <a href="/plosone/article/file?id=10.1371/journal.pone.0123456&amp;type=printable">Download PDF</a>
          <a href="https://arxiv.org/pdf/2401.99999.pdf">Ref</a>
        </body></html>
        """
        parser = wos_delivery.ArticlePDFLinks("https://ieeexplore.ieee.org/document/10123456")
        parser.feed(html)
        self.assertIn("https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=10123456", parser.links)
        self.assertTrue(any("stamp.jsp" in u for u in parser.body_links))
        self.assertTrue(any("type=printable" in u for u in parser.body_links))
        self.assertEqual(parser.external_links, ["https://arxiv.org/pdf/2401.99999.pdf"])

        self.assertEqual(
            wos_delivery._derived_pdf_urls("https://arxiv.org/abs/2501.01234v2"),
            ["https://arxiv.org/pdf/2501.01234v2.pdf"],
        )
        self.assertEqual(
            wos_delivery._derived_pdf_urls("https://onlinelibrary.wiley.com/doi/full/10.1002/advs.202400001"),
            ["https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/advs.202400001"],
        )
        self.assertEqual(
            wos_delivery._derived_pdf_urls("https://link.springer.com/article/10.1007/s10462-025-11322-7"),
            ["https://link.springer.com/content/pdf/10.1007/s10462-025-11322-7.pdf"],
        )
        self.assertEqual(
            wos_delivery._derived_pdf_urls("https://www.nature.com/articles/s41586-024-00001-0"),
            ["https://www.nature.com/articles/s41586-024-00001-0.pdf"],
        )
        self.assertEqual(
            wos_delivery._derived_pdf_urls("https://www.frontiersin.org/articles/10.3389/fphy.2024.12345/full"),
            ["https://www.frontiersin.org/articles/10.3389/fphy.2024.12345/pdf"],
        )

    def test_pdf_matches_second_page_cover_sheet_and_soft_hyphen(self):
        import wos_delivery

        pdf_bytes = self._make_pdf([
            "Institutional Repository Cover Sheet\nDeposited version",
            "Quantum-Enhanced Algo\u00adrithms for Lattice Optimization\nDOI: 10.1000/test.2025",
        ])
        self.assertTrue(wos_delivery.pdf_matches(
            pdf_bytes, "Quantum-Enhanced Algorithms for Lattice Optimization", "10.1000/test.2025",
        ))
        self.assertTrue(wos_delivery.pdf_matches(
            pdf_bytes, "Quantum-Enhanced Algorithms for Lattice Optimization", None,
        ))
        self.assertIn("oa_download_failed", delivery.ACCESS_CLASSIFICATION_LABELS)

    async def test_wos_article_links_reads_overlay_and_prioritizes_free_links(self):
        import wos_delivery

        page = Mock()
        page.url = "https://www.webofscience.com/wos/woscc/full-record/WOS:001"
        page.evaluate = AsyncMock(return_value=[
            {"href": "https://www.sciencedirect.com/science/article/pii/S1", "text": "Full Text at Publisher"},
            {"href": "https://repo.example.edu/bitstreams/abc/download", "text": "Free Published Article from Repository"},
            {"href": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/", "text": "PubMed Central"},
            {"href": "https://www.webofscience.com/help", "text": "Help"},
        ])
        links = await wos_delivery.article_links(page, publisher=False)
        self.assertEqual(links[0], "https://repo.example.edu/bitstreams/abc/download")
        self.assertEqual(links[1], "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/")
        self.assertEqual(links[2], "https://www.sciencedirect.com/science/article/pii/S1")
        self.assertEqual(len(links), 3)

    async def test_resolve_full_text_arxiv_doi_and_unpaywall_and_title_fallback(self):
        import httpx
        import wos_delivery

        title = "Direct ArXiv Resolution Test"
        pdf_bytes = self._make_pdf([f"{title}\n10.48550/arXiv.2501.00001"])
        seen_urls = []

        def make_client(routes):
            class FakeResp:
                def __init__(self, status=404, headers=None, body=b"", json_data=None, url=""):
                    self.status_code = status
                    self.is_error = status >= 400
                    self.headers = headers or {}
                    self._body = body
                    self._json = json_data
                    self.url = url
                    self.encoding = "utf-8"

                def raise_for_status(self):
                    if self.is_error:
                        req = httpx.Request("GET", self.url or "https://example.invalid")
                        raise httpx.HTTPStatusError("err", request=req, response=httpx.Response(self.status_code, request=req))

                def json(self):
                    return self._json

                async def aiter_bytes(self):
                    if self._body:
                        yield self._body

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return False

            class FakeClient:
                def __init__(self, *args, **kwargs):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return False

                def stream(self, method, url, **kwargs):
                    seen_urls.append(url)
                    return routes.get(url, FakeResp(404, url=url))

                async def get(self, url, params=None, **kwargs):
                    seen_urls.append(url)
                    for key, resp in routes.items():
                        if url.startswith(key):
                            return resp
                    return FakeResp(404, url=url)

            return FakeClient, FakeResp

        # 1) arXiv DOI 直接命中，无需查 OpenAlex
        FakeClient, FakeResp = make_client({})
        routes = {
            "https://arxiv.org/pdf/2501.00001.pdf": FakeResp(
                200, {"content-type": "application/pdf"}, pdf_bytes,
                url="https://arxiv.org/pdf/2501.00001.pdf",
            ),
        }
        FakeClient, _ = make_client(routes)
        with patch.object(wos_delivery.httpx, "AsyncClient", FakeClient):
            res = await wos_delivery.resolve_full_text(
                title, doi="10.48550/arXiv.2501.00001", output_dir=str(self.folder / "case1"),
            )
        self.assertEqual(res["full_text_status"], "verified")
        self.assertEqual(res["full_text_url"], "https://arxiv.org/pdf/2501.00001.pdf")

        # 2) OpenAlex 无 OA，Unpaywall 命中 PDF
        t2 = "Unpaywall Fallback Paper"
        pdf2 = self._make_pdf([f"{t2}\n10.1234/upw.1"])
        routes2 = {
            "https://api.openalex.org/works/https://doi.org/": FakeResp(
                200, json_data={"open_access": {"is_oa": False}, "locations": []},
                url="https://api.openalex.org/works/https://doi.org/10.1234/upw.1",
            ),
            "https://api.unpaywall.org/v2/": FakeResp(
                200, json_data={
                    "is_oa": True, "oa_status": "green",
                    "best_oa_location": {"url_for_pdf": "https://repo.example.org/upw.pdf"},
                },
                url="https://api.unpaywall.org/v2/10.1234/upw.1",
            ),
            "https://repo.example.org/upw.pdf": FakeResp(
                200, {"content-type": "application/pdf"}, pdf2,
                url="https://repo.example.org/upw.pdf",
            ),
        }
        FakeClient2, _ = make_client(routes2)
        with patch.object(wos_delivery.httpx, "AsyncClient", FakeClient2):
            res2 = await wos_delivery.resolve_full_text(
                t2, doi="10.1234/upw.1", output_dir=str(self.folder / "case2"),
            )
        self.assertEqual(res2["full_text_status"], "verified")
        self.assertEqual(res2["full_text_url"], "https://repo.example.org/upw.pdf")

        # 3) 无 DOI 时通过 OpenAlex 精确题名匹配拿到 Europe PMC ptpmcrender PDF
        t3 = "Title Only OpenAlex PMC Paper"
        pdf3 = self._make_pdf([t3])
        routes3 = {
            "https://api.openalex.org/works": FakeResp(
                200, json_data={
                    "results": [{
                        "title": t3,
                        "doi": "https://doi.org/10.1234/pmc.3",
                        "ids": {"pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC9999999"},
                        "open_access": {"is_oa": True, "oa_status": "green"},
                        "locations": [],
                    }]
                },
                url="https://api.openalex.org/works",
            ),
            "https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC9999999&blobtype=pdf": FakeResp(
                200, {"content-type": "application/pdf"}, pdf3,
                url="https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC9999999&blobtype=pdf",
            ),
        }
        FakeClient3, _ = make_client(routes3)
        with patch.object(wos_delivery.httpx, "AsyncClient", FakeClient3):
            res3 = await wos_delivery.resolve_full_text(
                t3, doi=None, output_dir=str(self.folder / "case3"),
            )
        self.assertEqual(res3["full_text_status"], "verified")
        self.assertIn("PMC9999999", res3["full_text_url"])

    def test_preprint_title_variant_verification_and_cnki_or_fallback_guard(self):
        import wos_delivery
        from cnki.search import _basic_query_from_professional

        # 1) arXiv 预印本标题比正式刊多出 "is all you need"：应通过核验
        preprint_pdf = self._make_pdf([
            "RESPECTING CAUSALITY IS ALL YOU NEED FOR TRAINING\n"
            "PHYSICS-INFORMED NEURAL NETWORKS\nSifan Wang, Paris Perdikaris\nABSTRACT",
        ])
        self.assertTrue(wos_delivery.pdf_matches(
            preprint_pdf,
            "Respecting causality for training physics-informed neural networks",
            "10.1016/j.cma.2024.116813",
        ))
        # 无关论文不得误通过
        unrelated_pdf = self._make_pdf([
            "Deep Reinforcement Learning for Autonomous Quadrotor Racing\nABSTRACT",
        ])
        self.assertFalse(wos_delivery.pdf_matches(
            unrelated_pdf,
            "Respecting causality for training physics-informed neural networks",
            "10.1016/j.cma.2024.116813",
        ))
        # arXiv URL 规范去重键
        self.assertEqual(
            wos_delivery._canonical_attempt_key("https://arxiv.org/pdf/2203.07404"),
            wos_delivery._canonical_attempt_key("https://arxiv.org/pdf/2203.07404.pdf"),
        )
        # 2) CNKI 专业检索降级：纯 AND 的 SU 子句可降级，含 OR/NOT/括号必须拒绝降级
        self.assertEqual(
            _basic_query_from_professional("SU='物理信息神经网络' and SU='流体力学'"),
            "物理信息神经网络 流体力学",
        )
        self.assertIsNone(
            _basic_query_from_professional("SU='物理信息神经网络' and (SU='流体力学' or SU='湍流')")
        )
        self.assertIsNone(
            _basic_query_from_professional("SU='物理信息神经网络' not SU='综述'")
        )

    async def test_reserve_with_doi_still_promoted_when_wos_browser_paused(self):
        # 当 wos 浏览器处于 paused（如机构登录待办），但备选论文带有 DOI 时，仍应允许走公开 OA 路径下载转正。
        url1 = "https://www.webofscience.com/wos/woscc/full-record/WOS:000001"
        url2 = "https://www.webofscience.com/wos/woscc/full-record/WOS:000002"
        p1 = {
            "title": "Primary Paywalled Paper", "year": 2025, "source": "J1", "type_label": "Article",
            "authors": ["A"], "item_type": "journalArticle", "directions": ["d1"],
            "database_urls": {"wos": url1}, "url": url1,
        }
        p2 = {
            "title": "Reserve OA Paper With DOI", "year": 2025, "source": "J2", "type_label": "Article",
            "authors": ["B"], "item_type": "journalArticle", "directions": ["d1"],
            "database_urls": {"wos": url2}, "url": url2, "doi": "10.1007/s10915-025-00001-x",
        }
        report = {
            "search": {
                "wos": {
                    "queries": {
                        "q1": {
                            "state": "pending",
                            "result": {"status": "institutional_login_pending", "papers": [p1, p2]},
                        }
                    }
                }
            }
        }
        selection = {
            "topic": "t", "question": "q", "criteria": "c", "directions": ["d1"],
            "archive": False, "selected": [p1], "reserves": [p2],
        }
        seen = []

        async def fake_download(paper, directory, provider_call, paused):
            seen.append(paper["title"])
            if paper is p1:
                return {"status": "full_text_unavailable", "routes_checked": True}
            directory.mkdir(parents=True, exist_ok=True)
            out = directory / "reserve.pdf"
            out.write_bytes(self._make_pdf([f"{paper['title']}\n{paper['doi']}"]))
            return {"status": "verified", "path": str(out), "url": "https://link.springer.com/r.pdf"}

        with patch.object(delivery, "download", fake_download):
            await delivery.deliver(selection, report, self.folder, None, None, {}, lambda: None)
        self.assertEqual(seen, ["Primary Paywalled Paper", "Reserve OA Paper With DOI"])
        self.assertEqual(report["delivery_summary"]["verified_files"], 1)
        self.assertEqual(report["delivery_summary"]["selected"], 2)
