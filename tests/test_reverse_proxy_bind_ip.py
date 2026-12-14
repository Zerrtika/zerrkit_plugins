"""Regression tests for Reverse Proxy Toolkit's published bind IP.

Run from ``plugins/``:

    python -m unittest discover -s tests -v

The bind IP replaces an implicit ``0.0.0.0`` publish. An empty or missing value
must still mean all interfaces, a host IP must reach the generated Compose file
as ``ip:host:container``, and an invalid value must never be written.
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CORE = REPO / "plugins" / "reverse_proxy_toolkit" / "proxy_core.py"


def load_core():
    spec = importlib.util.spec_from_file_location("zbc_reverse_proxy_core_test", CORE)
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load proxy_core.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BindIpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("ZBCP_DATA_DIR")
        os.environ["ZBCP_DATA_DIR"] = self._tmp.name
        self.core = load_core()
        self.glob = {
            "network": "proxy",
            "email": "",
            "data_root": self._tmp.name,
            "auto_deploy": False,
            "deploy_node": "local",
        }

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("ZBCP_DATA_DIR", None)
        else:
            os.environ["ZBCP_DATA_DIR"] = self._old
        self._tmp.cleanup()

    def changes(self, bind_ip: str, ports: list[str] | None = None) -> dict:
        return {
            "enabled": True,
            "image": "caddy:2",
            "bind_ip": bind_ip,
            "plugins": [],
            "env": {},
            "config": "",
            "ports": ports or ["80:80", "443:443"],
            "files": {},
        }

    def test_default_bind_ip_is_all_interfaces(self) -> None:
        config = self.core.state()["proxies"]["caddy"]
        self.assertEqual(config["bind_ip"], "0.0.0.0")

    def test_empty_and_bracketed_values_normalise(self) -> None:
        self.assertEqual(self.core.normalize_bind_ip(""), "0.0.0.0")
        self.assertEqual(self.core.normalize_bind_ip("   "), "0.0.0.0")
        self.assertEqual(self.core.normalize_bind_ip("[fd00::5]"), "fd00::5")
        self.assertEqual(self.core.normalize_bind_ip("10.99.0.2"), "10.99.0.2")

    def test_invalid_bind_ip_is_rejected(self) -> None:
        for bad in ("not-an-ip", "10.99.0.999", "10.99.0.2:80", "http://10.99.0.2"):
            with self.assertRaises(ValueError):
                self.core.normalize_bind_ip(bad)

    def test_validate_keeps_host_ip_and_defaults_missing_field(self) -> None:
        saved = self.core.validate_proxy_changes("caddy", {"bind_ip": ["10.99.0.2"]})
        self.assertEqual(saved["bind_ip"], "10.99.0.2")
        # A client without the field (or with it cleared) publishes everywhere.
        cleared = self.core.validate_proxy_changes("caddy", {"bind_ip": [""]})
        self.assertEqual(cleared["bind_ip"], "0.0.0.0")

    def test_compose_publishes_on_host_ip(self) -> None:
        text = self.core.compose_text(
            "haproxy", self.changes("10.99.0.2", ["80:80", "8443:443"]), self.glob
        )
        self.assertIn('      - "10.99.0.2:80:80"', text)
        self.assertIn('      - "10.99.0.2:8443:443"', text)

    def test_compose_keeps_short_form_for_all_interfaces(self) -> None:
        text = self.core.compose_text(
            "haproxy", self.changes("0.0.0.0", ["80:80"]), self.glob
        )
        self.assertIn('      - "80:80"', text)
        self.assertNotIn("0.0.0.0", text)

    def test_compose_brackets_ipv6_and_keeps_protocol(self) -> None:
        text = self.core.compose_text(
            "haproxy", self.changes("fd00::5", ["53:53/udp"]), self.glob
        )
        self.assertIn('      - "[fd00::5]:53:53/udp"', text)

    def test_bind_ip_survives_a_state_round_trip(self) -> None:
        data = self.core.state()
        data["proxies"]["caddy"]["bind_ip"] = "10.99.0.2"
        self.core.write_state(data)
        self.assertEqual(self.core.state()["proxies"]["caddy"]["bind_ip"], "10.99.0.2")


if __name__ == "__main__":
    unittest.main()
