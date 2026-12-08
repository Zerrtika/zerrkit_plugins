"""Regression tests for SSH Toolkit's JSON-page bridge payloads.

Run from the workspace root:

    python -m unittest discover -s zerrkit_plugins/tests -v

The core app's POST bridge passes form fields to plugin JSON handlers as a dict
of lists. ssh_core.validate_connection() expects plain strings, so pages.api_ssh
must flatten those fields before validating. Without that flattening, _clean()
stringifies ``['name']`` and the name regex rejects every saved connection.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugins" / "ssh_toolkit"


class BridgePayloadTests(unittest.TestCase):
    def test_save_accepts_bridge_dict_of_lists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("ZBCP_DATA_DIR")
            os.environ["ZBCP_DATA_DIR"] = tmp
            try:
                spec = importlib.util.spec_from_file_location("zbc_ssh_pages", PLUGIN / "pages.py")
                self.assertIsNotNone(spec and spec.loader)
                pages = importlib.util.module_from_spec(spec)
                assert spec and spec.loader
                spec.loader.exec_module(pages)

                payload: dict[str, list[str]] = {
                    "action": ["save"],
                    "name": ["bm_zerrtika_ee_cult"],
                    "host": ["100.100.10.3"],
                    "port": ["22"],
                    "username": ["root"],
                    "auth_source": ["none"],
                    "credential": [""],
                    "password": [""],
                    "key": [""],
                }
                result = pages.api_ssh(payload)
                self.assertTrue(result["ok"], result.get("message"))
                self.assertIn("bm_zerrtika_ee_cult", result["message"])

                listed = pages.api_ssh({"action": ["list"]})
                names = [item["name"] for item in listed["connections"]]
                self.assertIn("bm_zerrtika_ee_cult", names)
                self.assertNotIn("['bm_zerrtika_ee_cult']", names)
            finally:
                if old is None:
                    os.environ.pop("ZBCP_DATA_DIR", None)
                else:
                    os.environ["ZBCP_DATA_DIR"] = old
                # Drop the plugin module so a second run re-reads ZBCP_DATA_DIR.
                sys.modules.pop("zbc_ssh_pages", None)


if __name__ == "__main__":
    unittest.main()
