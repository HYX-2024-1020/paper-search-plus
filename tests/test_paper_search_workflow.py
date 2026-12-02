"""Regression checks for evidence, reserve selection and checkpoint recovery."""
import copy
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pymupdf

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

        with patch.object(workflow, "connect", connection), patch.object(workflow, "invoke", fake_invoke):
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
        with (patch.object(workflow, "connect", connection),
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
