"""Static checks for the Riddle Manager browser UI. No browser, no node: read the files and assert the rules.

The route list is copied from docs/riddle-manager-contracts.md (REST table). If the API changes,
update ROUTES here and the UI together.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent.parent / "riddles" / "ui"
INDEX = UI_DIR / "index.html"
APP = UI_DIR / "app.js"
STYLE = UI_DIR / "style.css"

# REST routes from docs/riddle-manager-contracts.md. `{name}` is one path segment.
ROUTES = (
    "/api/v1/health",
    "/api/v1/me",
    "/api/v1/stats",
    "/api/v1/riddles",
    "/api/v1/riddles/next",
    "/api/v1/riddles/find-duplicates",
    "/api/v1/riddles/{ref}",
    "/api/v1/riddles/{ref}/undelete",
    "/api/v1/riddles/{ref}/versions",
    "/api/v1/riddles/{ref}/restore/{versionId}",
    "/api/v1/riddles/{ref}/checks",
    "/api/v1/riddles/{ref}/cast",
    "/api/v1/riddles/{ref}/export",
    "/api/v1/riddles/{ref}/episodes",
    "/api/v1/riddles/{ref}/episodes/{number}/posted",
    "/api/v1/riddles/{ref}/wrong-guesses",
    "/api/v1/leak-check",
    "/api/v1/changes",
    "/api/v1/changes/{id}/accept",
    "/api/v1/changes/{id}/reject",
    "/api/v1/ai/edit",
    "/api/v1/ai/translate",
    "/api/v1/ai/generate",
    "/api/v1/ai/rate",
    "/api/v1/ai/guesses",
    "/api/v1/ai/cast",
    "/api/v1/chat",
    "/api/v1/chat/sessions",
    "/api/v1/chat/sessions/{id}",
    "/api/v1/import",
    "/api/v1/export/answers-md",
    "/api/v1/export/cast-json",
    "/api/v1/backup",
)

API_LITERAL = re.compile(r"[\"'`](/api/v1[^\"'`\s?]*)[\"'`]")
PLACEHOLDER = re.compile(r"\{[A-Za-z]+\}")
SCRIPT_TAG = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
INLINE_HANDLER = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)
STYLE_ATTR = re.compile(r"\sstyle\s*=", re.IGNORECASE)
EXTERNAL_URL = re.compile(r"https?://", re.IGNORECASE)
FORBIDDEN_SINKS = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function")


def _split_keep(route: str) -> list[str]:
    """Split a route into literal text and {placeholder} tokens, keeping both."""
    out: list[str] = []
    last = 0
    for m in PLACEHOLDER.finditer(route):
        out.append(route[last:m.start()])
        out.append(m.group(0))
        last = m.end()
    out.append(route[last:])
    return [p for p in out if p]


def route_matches(path: str) -> bool:
    for route in ROUTES:
        pattern = "".join(
            "[^/]+" if PLACEHOLDER.fullmatch(part) else re.escape(part) for part in _split_keep(route)
        )
        if re.fullmatch(pattern, path):
            return True
    return False


class RiddleUiTests(unittest.TestCase):
    index: str
    app: str
    style: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.index = INDEX.read_text(encoding="utf-8")
        cls.app = APP.read_text(encoding="utf-8")
        cls.style = STYLE.read_text(encoding="utf-8")

    def test_app_js_has_no_markup_sinks_or_eval(self) -> None:
        for sink in FORBIDDEN_SINKS:
            with self.subTest(sink=sink):
                self.assertNotIn(sink, self.app)

    def test_index_has_no_inline_script_handlers_or_styles(self) -> None:
        for match in SCRIPT_TAG.finditer(self.index):
            with self.subTest(tag=match.group(0)):
                self.assertRegex(match.group(1), r"\bsrc\s*=", "every <script> must load a file with src")
        self.assertIsNone(INLINE_HANDLER.search(self.index), "no on... event attributes in index.html")
        self.assertIsNone(STYLE_ATTR.search(self.index), "no style= attributes in index.html")

    def test_no_external_urls_in_ui_files(self) -> None:
        for name, text in (("index.html", self.index), ("app.js", self.app), ("style.css", self.style)):
            with self.subTest(file=name):
                self.assertIsNone(EXTERNAL_URL.search(text), "no http:// or https:// URLs in the UI")

    def test_index_references_app_and_style_from_ui_path(self) -> None:
        self.assertIn('href="/ui/style.css"', self.index)
        self.assertIn('src="/ui/app.js"', self.index)

    def test_every_api_path_in_app_js_matches_a_contract_route(self) -> None:
        paths = API_LITERAL.findall(self.app)
        self.assertGreater(len(paths), 20, "expected the UI to call many API routes")
        unknown = sorted({p for p in paths if not route_matches(p)})
        self.assertEqual(unknown, [], "API paths not in the contract route list")

    def test_app_js_never_uses_local_storage(self) -> None:
        self.assertNotIn("localStorage", self.app)

    def test_token_is_read_from_fragment_and_fragment_removed(self) -> None:
        self.assertIn("window.location.hash", self.app)
        self.assertIn("history.replaceState", self.app)
        self.assertIn("sessionStorage", self.app)

    def test_index_has_the_sign_in_form(self) -> None:
        self.assertIn('<section id="auth"', self.index)
        self.assertIn('<form id="auth-form"', self.index)
        self.assertIn('<label for="auth-token">Access token</label>', self.index)
        self.assertRegex(self.index, r'<input id="auth-token"[^>]*type="password"')
        self.assertRegex(self.index, r'<button type="submit">Sign in</button>')
        self.assertIn('id="btn-signout"', self.index)

    def test_answer_is_masked_behind_reveal(self) -> None:
        self.assertIn("Reveal", self.app)

    def test_app_js_stays_under_1000_lines(self) -> None:
        self.assertLess(len(self.app.splitlines()), 1000)

    def test_index_has_skip_link_and_live_status_region(self) -> None:
        self.assertIn('id="status"', self.index)
        self.assertIn('aria-live="polite"', self.index)
        self.assertIn('href="#main"', self.index)

    def test_route_matcher_accepts_and_rejects(self) -> None:
        self.assertTrue(route_matches("/api/v1/riddles/T01/episodes/2/posted"))
        self.assertTrue(route_matches("/api/v1/chat/sessions/7"))
        self.assertFalse(route_matches("/api/v1/riddles/T01/answer"))
        self.assertFalse(route_matches("/api/v1/answers"))


if __name__ == "__main__":
    unittest.main()
