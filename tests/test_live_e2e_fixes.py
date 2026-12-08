"""Regression tests for live E2E bugs discovered in Round 5 (WoS login/DOI + CNKI verify repeat)."""
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "paper-search-plus" / "scripts"))
sys.path.insert(0, str(ROOT / "mcp" / "cnki"))


class LiveE2EFixTests(unittest.IsolatedAsyncioTestCase):
    async def test_wos_extract_full_record_parses_doi_from_url_and_multiline_body(self):
        import wos_search

        def make_page(dom_data, body_text):
            page = Mock()
            region = Mock()
            region.wait_for = AsyncMock()
            page.get_by_role.return_value = region

            text_loc = Mock()
            text_loc.first = Mock()
            text_loc.first.wait_for = AsyncMock()
            page.get_by_text.return_value = text_loc

            def locator(sel):
                loc = Mock()
                loc.first = Mock()
                loc.first.wait_for = AsyncMock()
                loc.count = AsyncMock(return_value=1 if "editionWOS" in sel else 0)
                loc.inner_text = AsyncMock(return_value=body_text)
                return loc

            page.locator.side_effect = locator
            page.evaluate = AsyncMock(return_value=dom_data)
            return page

        base_dom = {
            "title": "CAN-PINN",
            "title_meta": None,
            "title_document": None,
            "authors_standard": ["Chiu, Pao-Hsiung"],
            "authors_display": [],
            "journal": "CMAME",
            "volume": "395",
            "issue": None,
            "pages": None,
            "article_number": "114909",
            "pubdate": "May 15 2022",
            "document_types": ["Article"],
            "abstract": "Abstract body",
            "editions": ["Science Citation Index Expanded (SCI-EXPANDED)"],
            "jcr_editions": [],
            "oa_labels": ["Free Full Text"],
        }

        # Case 1: DOM returns full https://doi.org/... link
        page1 = make_page({**base_dom, "doi": "https://doi.org/10.1016/j.cma.2022.114909."}, "")
        rec1 = {"title": "", "accession": "WOS:000797998700006", "url": "https://www.webofscience.com/wos/woscc/full-record/WOS:000797998700006"}
        await wos_search._extract_full_record_data(page1, rec1)
        self.assertEqual(rec1["doi"], "10.1016/j.cma.2022.114909")

        # Case 2: DOM doi is None, body has multiline "DOI:\n10.1063/5.0095270"
        page2 = make_page({**base_dom, "doi": None}, "Published: Jul 2022\nDOI:\nhttps://doi.org/10.1063/5.0095270\n")
        rec2 = {"title": "", "accession": "WOS:000842733900004", "url": "https://www.webofscience.com/wos/woscc/full-record/WOS:000842733900004"}
        await wos_search._extract_full_record_data(page2, rec2)
        self.assertEqual(rec2["doi"], "10.1063/5.0095270")

    async def test_wos_wait_for_search_form_accepts_modern_shell_and_resets_timeout(self):
        import wos_search

        page = Mock()
        page.url = "https://www.webofscience.com/wos/woscc/smart-search"
        primary = Mock()
        primary.is_visible = AsyncMock(return_value=False)
        alt_first = Mock()
        alt_first.is_visible = AsyncMock(return_value=True)
        alt = Mock()
        alt.first = alt_first
        page.locator.side_effect = lambda sel: primary if sel == "#search-option-0" else alt

        session = {"resuming": False, "keep_open": False}
        failure = await wos_search.wait_for_search_form(page, session, login_wait=10)
        self.assertIsNone(failure)
        selectors = [call.args[0] for call in page.locator.call_args_list]
        self.assertIn("#search-option-0", selectors)
        self.assertTrue(any("app-smart-search" in s for s in selectors))

    async def test_cnki_pause_keeps_window_on_first_repeat_in_interactive_desktop(self):
        from cnki import verification

        listeners = []
        page = Mock()
        page.url = "https://kns.cnki.net/verify/home?captchaType=blockPuzzle&ident=abc"
        page.main_frame = Mock()
        page.on = lambda event, fn: listeners.append(fn)
        page.remove_listener = Mock()
        page.close = AsyncMock()

        close_mock = AsyncMock()
        with (patch.object(verification, "is_interactive_desktop", return_value=True),
              patch.object(verification, "bring_to_front", AsyncMock(return_value=True)),
              patch.object(verification, "close_repeated_page", close_mock),
              patch.object(verification, "_note_challenge", Mock())):
            verification._silent_after_resume = False
            await verification.pause_for_verification(page)
            self.assertEqual(len(listeners), 1)
            navigated = listeners[0]

            # Leave verify -> first bounce back: should keep window open for manual solve
            page.main_frame.url = "https://kns.cnki.net/kns8s/"
            navigated(page.main_frame)
            page.main_frame.url = "https://kns.cnki.net/verify/home?ident=abc"
            navigated(page.main_frame)
            self.assertFalse(verification._repeated_redirect)
            close_mock.assert_not_called()

            # Second leave -> second bounce back: now stop redirect loop
            page.main_frame.url = "https://kns.cnki.net/kns8s/"
            navigated(page.main_frame)
            page.main_frame.url = "https://kns.cnki.net/verify/home?ident=abc"
            navigated(page.main_frame)
            self.assertTrue(verification._repeated_redirect)
            # Clean up pending state
            verification._detach_listener()
            verification._pending_page = None
