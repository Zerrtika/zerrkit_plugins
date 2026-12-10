"""Regression tests for Reverse Proxy Toolkit's certificate store location.

Run from the workspace root:

    python -m unittest discover -s zerrkit_plugins/tests -v

Before 0.1.3 the default ``data_root`` pointed at ``<plugin>/data``, the folder a
marketplace update deletes and replaces. Caddy's ACME account and certificates
lived there, so an update could take the certificate store with it. The default
now sits in the runtime data dir, stored state is migrated once, and a custom
path inside the plugin folder is rejected.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugins" / "reverse_proxy_toolkit"


def load_core():
    spec = importlib.util.spec_from_file_location(
        "zbc_reverse_proxy_core_test", PLUGIN / "proxy_core.py"
    )
    assert spec and spec.loader
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    return core


class DataRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("ZBCP_DATA_DIR")
        os.environ["ZBCP_DATA_DIR"] = self.tmp.name
        self.core = load_core()

    def tearDown(self) -> None:
        if self.old is None:
            os.environ.pop("ZBCP_DATA_DIR", None)
        else:
            os.environ["ZBCP_DATA_DIR"] = self.old
        self.tmp.cleanup()

    def test_default_data_root_is_outside_the_plugin_folder(self) -> None:
        root = Path(self.core._defaults()["global"]["data_root"]).resolve()
        with self.assertRaises(ValueError):
            root.relative_to(PLUGIN.resolve())
        self.assertEqual(root, self.core.DEFAULT_DATA_ROOT.resolve())

    def test_stored_plugin_data_root_is_migrated(self) -> None:
        plugin_dir = Path(self.tmp.name) / "plugins" / "reverse_proxy_toolkit"
        legacy = plugin_dir / "data"
        (legacy / "caddy" / "caddy").mkdir(parents=True)
        (legacy / "caddy" / "caddy" / "instance.uuid").write_text("keep-me")
        self.core.HERE = plugin_dir
        self.core.STATE_FILE.write_text(
            json.dumps({"global": {"data_root": str(legacy)}, "proxies": {}})
        )

        self.core._migrate_data_root()

        stored = json.loads(self.core.STATE_FILE.read_text())
        self.assertEqual(stored["global"]["data_root"], str(self.core.DEFAULT_DATA_ROOT))
        moved = self.core.DEFAULT_DATA_ROOT / "caddy" / "caddy" / "instance.uuid"
        self.assertEqual(moved.read_text(), "keep-me")

    def test_existing_files_in_new_root_win(self) -> None:
        plugin_dir = Path(self.tmp.name) / "plugins" / "reverse_proxy_toolkit"
        legacy = plugin_dir / "data" / "caddy"
        legacy.mkdir(parents=True)
        (legacy / "instance.uuid").write_text("stale")
        target = self.core.DEFAULT_DATA_ROOT / "caddy"
        target.mkdir(parents=True)
        (target / "instance.uuid").write_text("fresh")
        self.core.HERE = plugin_dir
        self.core.STATE_FILE.write_text(
            json.dumps({"global": {"data_root": str(plugin_dir / "data")}})
        )

        self.core._migrate_data_root()

        self.assertEqual((target / "instance.uuid").read_text(), "fresh")

    def test_custom_path_inside_plugin_folder_is_rejected(self) -> None:
        payload = {"data_root": [str(PLUGIN / "data")]}
        with self.assertRaises(ValueError):
            self.core.validate_global_changes(payload)

    def test_custom_path_outside_plugin_folder_is_accepted(self) -> None:
        outside = Path(self.tmp.name) / "certs"
        changes = self.core.validate_global_changes({"data_root": [str(outside)]})
        self.assertEqual(changes["data_root"], str(outside.resolve()))


if __name__ == "__main__":
    unittest.main()
