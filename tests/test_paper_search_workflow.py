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

    async def test_delayed_wos_redirect_keeps_the_login_tab(self):
        page = Mock(url=wos_search.SEARCH_URL)
        async def redirected():
            page.url = "https://institution.example/login"
            return False
        page.locator.return_value.is_visible = redirected
        state = {"keep_open": False}
        with patch.object(wos_search, "bring_to_front", AsyncMock(return_value=True)):
            result = await wos_search.wait_for_search_form(page, state, login_wait=0)
        self.assertEqual(result["status"], "institutional_login_pending")
        self.assertTrue(state["keep_open"])
        page.goto.assert_not_called()
