"""Regression tests for the Bookmarks plugin's storage, index and metadata.

Covers the JSON bridge (create, edit, delete, search, tag filter), the compiled
index, the sidebar-free page rendering, and generic metadata parsing against a
local HTTP page. AI and Spider calls are stubbed so no key or network is needed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugins" / "bookmarks"
UNCATEGORIZED_FILTER = "__uncategorized__"

HTML = b"""<!doctype html><html><head>
<title>Example Article - Site</title>
<meta property="og:title" content="Example Article">
<meta name="description" content="A short description of the example article.">
<meta name="keywords" content="python, testing, bookmarks">
<link rel="icon" href="/static/icon.png">
</head><body><h1>Example Article</h1><p>Body text.</p></body></html>"""


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path.startswith("/favicon.ico") or self.path.startswith("/missing"):
            self.send_response(404)
            self.end_headers()
            return
        if self.path.startswith("/static/icon.png"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.end_headers()
            self.wfile.write(b"\x89PNG")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(HTML)

    def log_message(self, *args) -> None:
        pass


def _load_pages(name: str):
    spec = importlib.util.spec_from_file_location(name, PLUGIN / "pages.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    core = module.core
    # Keep the tests free of the core DB and of any provider network call.
    core.ai_ready = lambda: False
    core.load_settings = lambda: {
        "ai_provider": "openrouter", "ai_model": "", "use_spider": True,
    }
    core.spider_state = lambda: {
        "configured": False, "masked_key": "", "return_format": "markdown",
        "timeout": 30, "readability": True, "cache": True, "max_chars": 20000,
    }
    core.providers = lambda: [{"key": "openrouter", "label": "OpenRouter"}]
    core.ai_provider_state = lambda provider: {
        "provider": provider, "label": "OpenRouter", "base_url": "",
        "has_key": False, "masked_key": "", "pricing": True,
    }
    core.model_catalogue = lambda provider, force=False: {
        "ok": False, "error": "stubbed", "models": [],
    }
    return module


class BookmarksPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = os.environ.get("ZBCP_DATA_DIR")
        os.environ["ZBCP_DATA_DIR"] = self.tmp.name
        self.pages = _load_pages("zbc_bookmarks_pages_test")

    def tearDown(self) -> None:
        if self.old_data is None:
            os.environ.pop("ZBCP_DATA_DIR", None)
        else:
            os.environ["ZBCP_DATA_DIR"] = self.old_data
        self.tmp.cleanup()
        sys.modules.pop("zbc_bookmarks_pages_test", None)

    def test_create_edit_delete_search_and_tag_filter(self) -> None:
        saved = self.pages.api_bookmarks({
            "action": ["save"],
            "id": [""],
            "url": ["https://example.com/article"],
            "title": ["Example Article"],
            "description": ["A short description."],
            "tags": ["python, Testing, docs"],
            "icon_type": ["css"],
            "icon": ["fa-solid fa-bookmark"],
        })
        self.assertTrue(saved["ok"], saved)
        bookmark_id = saved["bookmark"]["id"]
        self.assertEqual(saved["bookmark"]["tags"], ["python", "Testing", "docs"])

        edited = self.pages.api_bookmarks({
            "action": ["save"],
            "id": [bookmark_id],
            "url": ["https://example.com/article"],
            "title": ["Renamed Article"],
            "description": ["New description."],
            "tags": ["python, docs"],
            "icon_type": ["none"],
            "icon": [""],
        })
        self.assertTrue(edited["ok"], edited)
        self.assertEqual(edited["bookmark"]["id"], bookmark_id)
        self.assertEqual(edited["bookmark"]["created_at"], saved["bookmark"]["created_at"])

        # The index is rebuilt on save, so a prefix search finds the bookmark.
        found = self.pages.api_bookmarks({"action": ["list"], "q": ["renam"]})
        self.assertEqual([item["id"] for item in found["bookmarks"]], [bookmark_id])

        filtered = self.pages.api_bookmarks({"action": ["list"], "tag": ["docs"]})
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(len(filtered["bookmarks"]), 1)
        missing = self.pages.api_bookmarks({"action": ["list"], "tag": ["absent"]})
        self.assertEqual(missing["bookmarks"], [])

        compiled = self.pages.api_bookmarks({"action": ["compile_index"]})
        self.assertTrue(compiled["ok"])
        self.assertEqual(compiled["count"], 1)
        self.assertGreater(compiled["terms"], 0)

        deleted = self.pages.api_bookmarks({"action": ["delete"], "id": [bookmark_id]})
        self.assertTrue(deleted["ok"])
        self.assertEqual(self.pages.api_bookmarks({"action": ["list"]})["bookmarks"], [])

    def test_categories_save_filter_and_ai_resolution(self) -> None:
        first = self.pages.api_bookmarks({
            "action": ["save"], "id": [""], "url": ["https://example.com/a"],
            "title": ["Alpha"], "description": [""], "tags": ["docs"],
            "category": ["Developer Tools"], "icon_type": ["none"], "icon": [""],
        })
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["bookmark"]["category"], "Developer Tools")
        second = self.pages.api_bookmarks({
            "action": ["save"], "id": [""], "url": ["https://example.com/b"],
            "title": ["Beta"], "description": [""], "tags": ["docs"],
            "category": ["developer tools"], "icon_type": ["none"], "icon": [""],
        })
        self.assertTrue(second["ok"], second)
        # An existing category is reused case-insensitively.
        self.assertEqual(second["bookmark"]["category"], "Developer Tools")
        plain = self.pages.api_bookmarks({
            "action": ["save"], "id": [""], "url": ["https://example.com/c"],
            "title": ["Gamma"], "description": [""], "tags": ["docs"],
            "icon_type": ["none"], "icon": [""],
        })
        self.assertTrue(plain["ok"], plain)
        self.assertEqual(plain["bookmark"]["category"], "")

        by_category = self.pages.api_bookmarks({
            "action": ["list"], "category": ["Developer Tools"],
        })
        self.assertEqual(
            sorted(item["title"] for item in by_category["bookmarks"]),
            ["Alpha", "Beta"],
        )
        uncategorized = self.pages.api_bookmarks({
            "action": ["list"], "category": [UNCATEGORIZED_FILTER],
        })
        self.assertEqual([item["title"] for item in uncategorized["bookmarks"]], ["Gamma"])

        page = self.pages.render_list({
            "q": [], "tag": [], "sort": ["updated"], "dir": ["desc"],
            "category": ["Developer Tools"],
        })["{{BOOKMARKS}}"]
        self.assertIn('id="bm-filter-category" name="category"', page)
        self.assertIn('id="bm-category" list="bm-category-list"', page)
        self.assertIn('Developer Tools (2)', page)
        self.assertIn('Uncategorized (1)', page)
        self.assertIn("2 of 3 bookmarks", page)
        self.assertNotIn("Gamma", page)
        uncat_page = self.pages.render_list({
            "q": [], "tag": [], "sort": ["updated"], "dir": ["desc"],
            "category": [UNCATEGORIZED_FILTER],
        })["{{BOOKMARKS}}"]
        self.assertIn("in Uncategorized", uncat_page)
        self.assertNotIn("Alpha", uncat_page)

        core = self.pages.core
        parsed = core._parse_ai_payload(
            '{"title": "Example", "description": "Summary.", '
            '"tags": ["a"], "category": "Hosting"}'
        )
        self.assertEqual(parsed["category"], "Hosting")
        entries = core.load_bookmarks()
        self.assertEqual(core.resolve_ai_category("developer tools", entries), ("Developer Tools", ""))
        self.assertEqual(core.resolve_ai_category("Hosting", entries), ("Hosting", ""))
        full = [{"category": f"Category {index}"} for index in range(core.MAX_CATEGORIES)]
        reused, warning = core.resolve_ai_category("category 3", full)
        self.assertEqual((reused, warning), ("Category 3", ""))
        capped, warning = core.resolve_ai_category("Brand New", full)
        self.assertEqual(capped, "")
        self.assertIn("limit", warning.lower())

    def test_manual_category_limit(self) -> None:
        core = self.pages.core
        for index in range(core.MAX_CATEGORIES):
            core.upsert({
                "url": f"https://example.com/{index}", "title": f"B{index}",
                "description": "", "tags": "", "category": f"Cat {index}",
                "icon_type": "none", "icon": "",
            })
        with self.assertRaises(ValueError):
            core.upsert({
                "url": "https://example.com/extra", "title": "Extra",
                "description": "", "tags": "", "category": "Cat new",
                "icon_type": "none", "icon": "",
            })
        # Existing categories still work, with canonical casing.
        entry = core.upsert({
            "url": "https://example.com/extra", "title": "Extra",
            "description": "", "tags": "", "category": "cat 1",
            "icon_type": "none", "icon": "",
        })
        self.assertEqual(entry["category"], "Cat 1")

    def test_ai_fetch_prompt_and_category_assignment(self) -> None:
        core = self.pages.core
        core.load_settings = lambda: {
            "ai_provider": "openrouter", "ai_model": "test-model", "use_spider": False,
        }
        core.ai_provider_state = lambda provider: {
            "provider": provider, "label": "OpenRouter", "base_url": "https://ai.example/v1",
            "has_key": True, "masked_key": "***", "pricing": True,
        }
        core.ai_key = lambda provider: "test-key"
        core._page_text_for_ai = lambda url, use_spider: ("page text", "direct", "")
        core._icon_for_url = lambda url: ("none", "")
        prompts = []

        def fake_chat(base_url, key, model, prompt):
            prompts.append(prompt)
            return {
                "title": "Example", "description": "A page.", "tags": ["docs"],
                "category": "Hosting",
            }, ""

        core._chat_completion = fake_chat
        first = core.ai_fetch("https://example.com/a")
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["data"]["category"], "Hosting")
        self.assertIn("Existing categories: (none yet)", prompts[0])
        # Saving the bookmark makes its new category available to the next fetch.
        data = dict(first["data"])
        core.upsert(data)
        second = core.ai_fetch("https://example.com/b")
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["data"]["category"], "Hosting")
        self.assertIn("Existing categories: Hosting", prompts[1])

    def test_rejects_bad_url_and_icon(self) -> None:
        bad_url = self.pages.api_bookmarks({
            "action": ["save"], "url": ["ftp://example.com"],
            "title": ["x"], "tags": [""], "icon_type": ["none"], "icon": [""],
        })
        self.assertFalse(bad_url["ok"])
        bad_icon = self.pages.api_bookmarks({
            "action": ["save"], "url": ["https://example.com"],
            "title": ["x"], "tags": [""], "icon_type": ["css"],
            "icon": ['"><script>alert(1)</script>'],
        })
        self.assertFalse(bad_icon["ok"])

    def test_render_list_and_settings(self) -> None:
        markup = self.pages.render_list({"q": [], "tag": [], "sort": ["updated"], "dir": ["desc"]})
        page = markup["{{BOOKMARKS}}"]
        for text in ("New bookmark", "Fetch data", "Fetch data via AI", "disabled", "Save bookmark"):
            self.assertIn(text, page)
        self.assertIn('id="bm-dialog" class="modal"', page)
        self.assertIn('id="bm-new"', page)
        self.assertIn("openDialog()", page)
        self.assertNotIn('id="bm-form-card"', page)
        settings = self.pages.render_settings({})["{{SETTINGS}}"]
        for text in ("Suggested models", "Compile search index", "Save AI settings"):
            self.assertIn(text, settings)

    def test_icon_skips_declared_404_and_uses_only_resolving_icon(self) -> None:
        core = self.pages.core
        core._http_client = None
        server = HTTPServer(("127.0.0.1", 0), _Page)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            # Declared link that returns 404 falls back to the working icon.
            html_bad = (
                '<html><head><link rel="icon" href="/missing.ico">'
                '<link rel="icon" href="/static/icon.png"></head>'
                "<body>Example</body></html>"
            )
            data = core._html_metadata(html_bad, base + "/page", "direct")
            self.assertEqual(data["icon_type"], "url")
            self.assertTrue(data["icon"].endswith("/static/icon.png"))
            # No declared icon and the default /favicon.ico is 404 -> none.
            data = core._html_metadata(
                "<html><head><title>X</title></head><body>Example</body></html>",
                base + "/page", "direct",
            )
            self.assertEqual(data["icon_type"], "none")
            self.assertEqual(data["icon"], "")
            # The AI path discovers the same working icon from page HTML.
            kind, value = core._icon_for_url(base + "/page", html_bad)
            self.assertEqual(kind, "url")
            self.assertTrue(value.endswith("/static/icon.png"))
        finally:
            server.shutdown()

    def test_generic_metadata_fetch(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _Page)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/article"
            result = self.pages.api_bookmarks({
                "action": ["fetch_metadata"], "url": [url],
            })
        finally:
            server.shutdown()
        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["title"], "Example Article")
        self.assertTrue(data["description"].startswith("A short description"))
        self.assertEqual(data["tags"], ["python", "testing", "bookmarks"])
        self.assertTrue(data["icon"].endswith("/static/icon.png"))

    def test_ai_fetch_stays_disabled_without_settings(self) -> None:
        result = self.pages.api_bookmarks({
            "action": ["fetch_ai"], "url": ["https://example.com"],
        })
        self.assertFalse(result["ok"])
        self.assertIn("model", result["error"].lower())

    def test_ai_metadata_accepts_alternate_json_keys(self) -> None:
        parsed = self.pages.core._parse_ai_payload(
            'Here is the metadata:\n'
            '{"Name": "Example", "Summary": "Short summary.", "Tags": "a, b"}\n'
        )
        self.assertEqual(parsed["title"], "Example")
        self.assertEqual(parsed["description"], "Short summary.")
        self.assertEqual(parsed["tags"], ["a", "b"])

    def test_reasoning_model_retries_with_larger_output_budget(self) -> None:
        class Response:
            status = 200

            def __init__(self, body):
                self.body = body

            def read(self, limit=-1):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class Opener:
            def __init__(self):
                self.calls = []

            def urlopen(self, request, timeout):
                body = json.loads(request.data.decode("utf-8"))
                self.calls.append(body)
                if len(self.calls) == 1:
                    # Thinking model used the whole budget on reasoning.
                    payload = {
                        "choices": [{
                            "message": {"content": None, "reasoning": "thinking"},
                            "finish_reason": "length",
                        }]
                    }
                else:
                    payload = {
                        "choices": [{
                            "message": {
                                "content": '{"title": "Licence manager", '
                                           '"description": "Sells desktop licences.", '
                                           '"tags": ["licensing"]}',
                            },
                            "finish_reason": "stop",
                        }]
                    }
                return Response(json.dumps(payload).encode("utf-8"))

        core = self.pages.core
        core._ai_manager = object()  # keep the fake transport below
        core._http_client = Opener()
        data, error = core._chat_completion(
            "https://ai.example/v1", "key", "meta/muse-ember-1.1:free", "page"
        )
        self.assertEqual(error, "")
        self.assertEqual(data["title"], "Licence manager")
        self.assertEqual(len(core._http_client.calls), 2)
        self.assertEqual(core._http_client.calls[0]["max_tokens"], 2000)
        self.assertEqual(core._http_client.calls[1]["max_tokens"], 4000)



if __name__ == "__main__":
    unittest.main()
