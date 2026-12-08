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
import time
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


class WebSocketArgTests(unittest.TestCase):
    def test_ws_handler_reads_full_connection_name(self) -> None:
        import asyncio
        import json

        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("ZBCP_DATA_DIR")
            os.environ["ZBCP_DATA_DIR"] = tmp
            try:
                spec = importlib.util.spec_from_file_location("zbc_ssh_pages_ws", PLUGIN / "pages.py")
                assert spec and spec.loader
                pages = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(pages)
                pages.api_ssh({
                    "action": ["save"], "name": ["bm_zerrtika_ee_cult"],
                    "host": ["100.100.10.3"], "port": ["22"], "username": ["root"],
                })
                # Stop before spawning ssh; a resolved connection reaches this
                # sentinel, an unresolved one reports "Select a saved connection first."
                pages.core.open_session = lambda sid, connection: (None, "REACHED")
                name = "bm_zerrtika_ee_cult"
                sid = "sabcdefgh123456"

                class Args:
                    def get(self, key: str, default: str = "") -> str:
                        return {"connection": name, "sid": sid}.get(key, default)

                class Request:
                    args = Args()

                class FakeWS:
                    def __init__(self) -> None:
                        self.messages: list[str] = []

                    async def send(self, text: str) -> None:
                        self.messages.append(text)

                ws = FakeWS()
                asyncio.run(pages.ws_handler(Request(), ws, "terminal"))
                first = json.loads(ws.messages[0])
                self.assertEqual(first["message"], "REACHED")
                self.assertNotEqual(first["message"], "Select a saved connection first.")
            finally:
                if old is None:
                    os.environ.pop("ZBCP_DATA_DIR", None)
                else:
                    os.environ["ZBCP_DATA_DIR"] = old
                sys.modules.pop("zbc_ssh_pages_ws", None)


class WebSocketRecvTests(unittest.TestCase):
    def test_recv_is_not_cancelled_each_poll(self) -> None:
        """Sanic closes the socket if recv() is cancelled and restarted."""
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("ZBCP_DATA_DIR")
            os.environ["ZBCP_DATA_DIR"] = tmp
            try:
                spec = importlib.util.spec_from_file_location("zbc_ssh_pages_recv", PLUGIN / "pages.py")
                assert spec and spec.loader
                pages = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(pages)
                pages.api_ssh({
                    "action": ["save"], "name": ["bm_zerrtika_ee_cult"],
                    "host": ["100.100.10.3"], "port": ["22"], "username": ["root"],
                })

                class Session:
                    password_sent = True

                    def snapshot(self, cursor):
                        return b"", True

                    def write(self, data):
                        pass

                    def resize(self, rows, cols):
                        pass

                pages.core.open_session = lambda sid, connection: (Session(), "")

                class Args:
                    def get(self, key, default=""):
                        return {
                            "connection": "bm_zerrtika_ee_cult",
                            "sid": "sabcdefgh123456",
                        }.get(key, default)

                class Request:
                    args = Args()

                class WS:
                    def __init__(self):
                        self.recv_cancelled = 0

                    async def send(self, text):
                        pass

                    async def recv(self):
                        try:
                            await asyncio.sleep(3600)
                        except asyncio.CancelledError:
                            self.recv_cancelled += 1
                            raise

                async def run():
                    ws = WS()
                    task = asyncio.ensure_future(pages.ws_handler(Request(), ws, "terminal"))
                    await asyncio.sleep(0.35)  # several 0.1s poll ticks
                    observed = ws.recv_cancelled
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    return observed

                self.assertEqual(asyncio.run(run()), 0)
            finally:
                if old is None:
                    os.environ.pop("ZBCP_DATA_DIR", None)
                else:
                    os.environ["ZBCP_DATA_DIR"] = old
                sys.modules.pop("zbc_ssh_pages_recv", None)


class WebSocketPushTests(unittest.TestCase):
    def test_output_is_pushed_without_polling_delay(self) -> None:
        import asyncio
        import json

        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("ZBCP_DATA_DIR")
            os.environ["ZBCP_DATA_DIR"] = tmp
            try:
                spec = importlib.util.spec_from_file_location("zbc_ssh_pages_push", PLUGIN / "pages.py")
                assert spec and spec.loader
                pages = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(pages)
                pages.api_ssh({
                    "action": ["save"], "name": ["bm_zerrtika_ee_cult"],
                    "host": ["100.100.10.3"], "port": ["22"], "username": ["root"],
                })

                class Session:
                    password_sent = True

                    def __init__(self):
                        self.output = bytearray()
                        self.listeners = []

                    def add_listener(self, cb):
                        self.listeners.append(cb)

                    def remove_listener(self, cb):
                        if cb in self.listeners:
                            self.listeners.remove(cb)

                    def emit(self):
                        for cb in list(self.listeners):
                            cb()

                    def snapshot(self, cursor):
                        return bytes(self.output[cursor:]), True

                    def write(self, data):
                        pass

                    def resize(self, rows, cols):
                        pass

                session = Session()
                pages.core.open_session = lambda sid, connection: (session, "")

                class Args:
                    def get(self, key, default=""):
                        return {
                            "connection": "bm_zerrtika_ee_cult",
                            "sid": "sabcdefgh123456",
                        }.get(key, default)

                class Request:
                    args = Args()

                class WS:
                    def __init__(self):
                        self.messages = []

                    async def send(self, text):
                        self.messages.append(text)

                    async def recv(self):
                        await asyncio.sleep(3600)

                async def run():
                    ws = WS()
                    task = asyncio.ensure_future(pages.ws_handler(Request(), ws, "terminal"))
                    await asyncio.sleep(0.05)
                    start = time.monotonic()
                    session.output.extend(b"PUSHED\n")
                    session.emit()
                    for _ in range(100):
                        if any("PUSHED" in m for m in ws.messages):
                            return time.monotonic() - start, task
                        await asyncio.sleep(0.005)
                    return None, task

                elapsed, task = asyncio.run(run())
                task.cancel()
                try:
                    asyncio.get_event_loop().run_until_complete(task)
                except (asyncio.CancelledError, RuntimeError):
                    pass
                self.assertIsNotNone(elapsed)
                self.assertLess(elapsed, 0.05)
            finally:
                if old is None:
                    os.environ.pop("ZBCP_DATA_DIR", None)
                else:
                    os.environ["ZBCP_DATA_DIR"] = old
                sys.modules.pop("zbc_ssh_pages_push", None)


class SettingsTests(unittest.TestCase):
    def test_settings_theme_and_per_connection_shell(self) -> None:
        import importlib.util

        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("ZBCP_DATA_DIR")
            os.environ["ZBCP_DATA_DIR"] = tmp
            try:
                spec = importlib.util.spec_from_file_location("zbc_ssh_core_settings", PLUGIN / "ssh_core.py")
                assert spec and spec.loader
                core = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(core)

                self.assertIsNone(core.validate_settings({"font_size": "99"})[0])
                self.assertIsNone(core.validate_settings({"theme": "unknown"})[0])
                self.assertIsNone(core.validate_settings({"background": "red"})[0])
                data, error = core.save_settings({
                    "theme": "nord", "font_size": "18",
                    "background": "#101010", "cursor": "#abcdef",
                })
                self.assertEqual(error, "")
                self.assertEqual(core.load_settings()["theme"], "nord")
                self.assertEqual(core.save_settings({})[0]["theme"], "dark")

                # Shell belongs to a connection, not to the theme settings.
                self.assertNotIn("shell", core.DEFAULT_SETTINGS)
                self.assertEqual(core.validate_shell("bash; rm -rf /")[0], "")
                self.assertEqual(core.validate_shell("bash -l")[0], "bash -l")
                conn, error = core.validate_connection({
                    "name": "host", "host": "example.com", "port": "22",
                    "username": "root", "shell": "fish",
                })
                self.assertEqual(error, "")
                self.assertEqual(conn["shell"], "fish")
                core.save_connections([conn])
                self.assertEqual(core.load_connections()[0]["shell"], "fish")
            finally:
                if old is None:
                    os.environ.pop("ZBCP_DATA_DIR", None)
                else:
                    os.environ["ZBCP_DATA_DIR"] = old
                sys.modules.pop("zbc_ssh_core_settings", None)


if __name__ == "__main__":
    unittest.main()
