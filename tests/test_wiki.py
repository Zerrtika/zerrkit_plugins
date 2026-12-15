"""Regression tests for the Wiki plugin's Markdown, storage, index and API.

The AI provider is stubbed, so no key or network is needed. S3 behaviour is
tested against a tiny local HTTP server that accepts PUT/GET/DELETE; SigV4
signing itself is not validated here.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugins" / "wiki"


class FakeAI:
    def __init__(self, has_key: bool = False) -> None:
        self.has_key = has_key

    def providers(self):
        return [{"key": "openrouter", "label": "OpenRouter"}]

    def get_provider(self, key):
        return {"key": "openrouter", "label": "OpenRouter"}

    def config(self, key):
        return {
            "base_url": "https://ai.example/v1", "has_key": self.has_key,
            "masked_key": "••••1234" if self.has_key else "", "pricing": True,
        }

    def fetch_models(self, key, force=False):
        return {"ok": False, "error": "stub", "models": []}


class FakeDB:
    def get_ai_key(self, key):
        return {"api_key": "sk-test" if False else ""}


class FakeS3(BaseHTTPRequestHandler):
    store: dict[str, bytes] = {}

    def do_PUT(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        FakeS3.store[self.path] = self.rfile.read(length)
        self.send_response(200)
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        data = FakeS3.store.get(self.path)
        if data is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"<Error><Message>NoSuchKey</Message></Error>")
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(data)

    def do_DELETE(self) -> None:  # noqa: N802
        FakeS3.store.pop(self.path, None)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


def _load_modules() -> tuple:
    core_spec = importlib.util.spec_from_file_location("zbc_wiki_core_test", PLUGIN / "wiki_core.py")
    assert core_spec and core_spec.loader
    core = importlib.util.module_from_spec(core_spec)
    core_spec.loader.exec_module(core)
    core._ai_manager = FakeAI()
    core._core_db = FakeDB()
    core._http_client = None
    pages_spec = importlib.util.spec_from_file_location("zbc_wiki_pages_test", PLUGIN / "pages.py")
    assert pages_spec and pages_spec.loader
    pages = importlib.util.module_from_spec(pages_spec)
    pages_spec.loader.exec_module(pages)
    pages.core = core
    return core, pages


class WikiPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = os.environ.get("ZBCP_DATA_DIR")
        os.environ["ZBCP_DATA_DIR"] = self.tmp.name
        FakeS3.store = {}
        self.core, self.pages = _load_modules()

    def tearDown(self) -> None:
        if self.old_data is None:
            os.environ.pop("ZBCP_DATA_DIR", None)
        else:
            os.environ["ZBCP_DATA_DIR"] = self.old_data
        self.tmp.cleanup()
        sys.modules.pop("zbc_wiki_core_test", None)
        sys.modules.pop("zbc_wiki_pages_test", None)

    def test_markdown_is_structured_and_safe(self) -> None:
        output = self.core.render_markdown(
            "# Title\n\n**bold** and *italic* and `code`.\n\n"
            "- one\n- two\n  - nested\n\n1. first\n2. second\n\n"
            "> quote\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n\n"
            "```python\nprint(1)\n```\n\n"
            "[bad](javascript:alert(1)) [good](https://example.com)\n"
            "<script>alert(1)</script>\n"
        )
        self.assertIn("<h1>Title</h1>", output)
        self.assertIn("<strong>bold</strong>", output)
        self.assertIn("<em>italic</em>", output)
        self.assertIn("<code>code</code>", output)
        self.assertIn("<ul>", output)
        self.assertIn("<ul><li>nested</li></ul>", output)
        self.assertIn("<ol>", output)
        self.assertIn("<blockquote", output)
        self.assertIn("<th>A</th>", output)
        self.assertIn("language-python", output)
        self.assertNotIn('href="javascript:', output)
        self.assertIn('href="https://example.com"', output)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", output)

    def test_local_pages_search_and_edit(self) -> None:
        page, warning = self.core.upsert_page({
            "title": "Install guide", "content": "# Install\n\nRun it.",
        })
        self.assertEqual(warning, "")
        second, _ = self.core.upsert_page({
            "title": "Backup notes", "content": "# Backup\n\nrestic every night.",
        })
        pages = self.core.load_pages()
        self.assertEqual(len(pages), 2)
        index = self.core.ensure_index()
        self.assertEqual(
            self.core.search("restic", pages, index), [second["id"]]
        )
        self.assertEqual(
            self.core.search("instal", pages, index), [page["id"]]
        )
        edited, _ = self.core.upsert_page({
            "title": "Install guide v2", "content": "# Install\n\nRun it now.",
        }, previous=page["id"])
        self.assertEqual(edited["id"], page["id"])
        self.assertEqual(edited["created_at"], page["created_at"])
        self.assertEqual(self.core.find_page(page["id"])["title"], "Install guide v2")

    def test_settings_require_complete_s3(self) -> None:
        state = self.core.save_settings({
            "ai_provider": "openrouter", "storage": "local",
            "default_prompt": "Custom prompt",
        })
        self.assertEqual(state["default_prompt"], "Custom prompt")
        with self.assertRaises(ValueError) as context:
            self.core.save_settings({"ai_provider": "openrouter", "storage": "s3"})
        self.assertIn("S3 storage needs", str(context.exception))

    def _s3_settings(self, endpoint: str, bucket: str, prefix: str) -> None:
        self.core.save_settings({
            "ai_provider": "openrouter", "storage": "s3", "default_prompt": "p",
            "s3_endpoint": endpoint, "s3_bucket": bucket,
            "s3_access_key": "AKIATEST", "s3_secret_key": "secret",
            "s3_prefix": prefix, "s3_path_style": True,
        })

    def test_s3_storage_and_migration(self) -> None:
        local, _ = self.core.upsert_page({"title": "Local only", "content": "# Local"})
        server = HTTPServer(("127.0.0.1", 0), FakeS3)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            self._s3_settings(endpoint, "wiki-bucket", "docs")
            ok, message = self.core.test_storage()
            self.assertTrue(ok, message)
            page, warning = self.core.upsert_page({
                "title": "S3 page", "content": "# S3\n\nstored",
            })
            self.assertEqual(warning, "")
            self.assertTrue(any(key.endswith("/docs/pages.json") for key in FakeS3.store))
            self.assertEqual(self.core.find_page(page["id"])["title"], "S3 page")

            # A fresh bucket starts empty; migration copies the local pages.
            self.core.save_settings({"ai_provider": "openrouter", "storage": "local"})
            self.core.upsert_page({"title": "Local only", "content": "# Local"})
            self._s3_settings(endpoint, "migrate-bucket", "wiki")
            ok, message = self.core.migrate_local_to_s3()
            self.assertTrue(ok, message)
            self.assertTrue(
                any(b"Local only" in value for value in FakeS3.store.values())
            )
        finally:
            server.shutdown()

    def test_rendering_and_api(self) -> None:
        page, _ = self.core.upsert_page({
            "title": "Home", "content": "# Welcome\n\nHello **wiki**.",
        })
        self.core.upsert_page({"title": "Runbook", "content": "# Runbook"})
        markup = self.pages.render_pages({"id": [page["id"]]})["{{WIKI}}"]
        for text in ("Search pages", "New page", "Welcome", "<h1>Welcome</h1>",
                     "data-wiki-delete"):
            self.assertIn(text, markup)
        editor = self.pages.render_pages({"mode": ["edit"], "id": [page["id"]]})["{{WIKI}}"]
        for text in ("Live preview", "Enhance with AI", "Prompt for this run",
                     "Save page", "disabled"):
            self.assertIn(text, editor)
        settings = self.pages.render_settings({})["{{WIKI}}"]
        for text in ("Page storage", "Default enhancement prompt",
                     "Compile search index", "Copy local pages to S3"):
            self.assertIn(text, settings)

        preview = self.pages.api_wiki({
            "action": ["preview"], "content": ["# Hi\n\n**bold**"],
        })
        self.assertTrue(preview["ok"])
        self.assertIn("<h1>Hi</h1>", preview["html"])
        saved = self.pages.api_wiki({
            "action": ["save"], "id": [""], "title": ["API page"],
            "content": ["# API"],
        })
        self.assertTrue(saved["ok"], saved)
        listed = self.pages.api_wiki({"action": ["list"], "q": ["runbook"]})
        self.assertEqual([item["title"] for item in listed["pages"]], ["Runbook"])
        deleted = self.pages.api_wiki({
            "action": ["delete"], "id": [saved["page"]["id"]],
        })
        self.assertTrue(deleted["ok"])

        enhance = self.pages.api_wiki({
            "action": ["enhance"], "content": ["# Page"],
        })
        self.assertFalse(enhance["ok"])
        self.assertIn("model", enhance["error"].lower())


if __name__ == "__main__":
    unittest.main()
