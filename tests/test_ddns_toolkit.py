"""Regression tests for DDNS Toolkit's Spaceship adapter.

Run from the workspace root:

    python -m unittest discover -s zerrkit_plugins/tests -v

Spaceship's ``PUT /dns/records/{zone}`` appends a record when the same name and
type already exist with a different address. Before 0.0.8 the adapter treated
that as an upsert, so every IP change left the zone with the old and the new
address and clients resolved to a live and a dead host at random. The adapter
now deletes the matching records that hold a different address first.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugins" / "ddns_toolkit"


def load_core():
    spec = importlib.util.spec_from_file_location("zbc_ddns_core", PLUGIN / "ddns_core.py")
    assert spec and spec.loader
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    return core


def endpoint(record: str = "@", record_type: str = "A") -> dict:
    return {
        "domain": "example.com",
        "record": record,
        "type": record_type,
        "address": "",
        "ttl": 60,
        "credentials": {"api_key": "key", "api_secret": "secret"},
    }


class SpaceshipAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("ZBCP_DATA_DIR")
        os.environ["ZBCP_DATA_DIR"] = self.tmp.name
        self.core = load_core()
        self.calls: list[tuple[str, str, object]] = []

    def tearDown(self) -> None:
        if self.old is None:
            os.environ.pop("ZBCP_DATA_DIR", None)
        else:
            os.environ["ZBCP_DATA_DIR"] = self.old
        self.tmp.cleanup()

    def fake_request(self, records: list[dict] | None, *, fail_listing: bool = False):
        def _request(url, *, method="GET", headers=None, body=None):
            self.calls.append((method, url, body))
            if method == "GET":
                if fail_listing:
                    raise RuntimeError("HTTP 500: boom")
                return json.dumps({"items": records or []})
            return ""
        return _request

    def test_duplicate_is_replaced_not_appended(self) -> None:
        self.core._request = self.fake_request(
            [{"name": "@", "type": "A", "address": "203.0.113.10"}]
        )
        outcome = self.core._spaceship(endpoint(), "198.51.100.7", {})
        self.assertEqual(outcome, "updated")
        methods = [call[0] for call in self.calls]
        self.assertEqual(methods, ["GET", "DELETE", "PUT"])
        delete_body = self.calls[1][2]
        self.assertEqual(
            delete_body, [{"type": "A", "name": "@", "address": "203.0.113.10"}]
        )

    def test_cleanup_without_put_when_current_address_exists(self) -> None:
        self.core._request = self.fake_request([
            {"name": "@", "type": "A", "address": "203.0.113.10"},
            {"name": "@", "type": "A", "address": "198.51.100.7"},
        ])
        outcome = self.core._spaceship(endpoint(), "198.51.100.7", {})
        self.assertEqual(outcome, "updated")
        self.assertEqual([call[0] for call in self.calls], ["GET", "DELETE"])

    def test_unchanged_makes_no_write(self) -> None:
        self.core._request = self.fake_request(
            [{"name": "@", "type": "A", "address": "198.51.100.7"}]
        )
        outcome = self.core._spaceship(endpoint(), "198.51.100.7", {})
        self.assertEqual(outcome, "unchanged")
        self.assertEqual([call[0] for call in self.calls], ["GET"])

    def test_missing_record_is_created(self) -> None:
        self.core._request = self.fake_request([])
        outcome = self.core._spaceship(endpoint(), "198.51.100.7", {})
        self.assertEqual(outcome, "updated")
        self.assertEqual([call[0] for call in self.calls], ["GET", "PUT"])
        self.assertEqual(self.calls[1][2]["items"][0]["address"], "198.51.100.7")

    def test_failed_listing_still_upserts(self) -> None:
        self.core._request = self.fake_request([], fail_listing=True)
        outcome = self.core._spaceship(endpoint(), "198.51.100.7", {})
        self.assertEqual(outcome, "updated")
        self.assertEqual([call[0] for call in self.calls], ["GET", "PUT"])

    def test_other_names_and_types_are_left_alone(self) -> None:
        self.core._request = self.fake_request([
            {"name": "www", "type": "A", "address": "203.0.113.10"},
            {"name": "@", "type": "AAAA", "address": "2001:db8::1"},
            {"name": "@", "type": "A", "address": "203.0.113.10"},
        ])
        self.core._spaceship(endpoint(), "198.51.100.7", {})
        delete_body = self.calls[1][2]
        self.assertEqual(len(delete_body), 1)
        self.assertEqual(delete_body[0]["name"], "@")
        self.assertEqual(delete_body[0]["type"], "A")


if __name__ == "__main__":
    unittest.main()
