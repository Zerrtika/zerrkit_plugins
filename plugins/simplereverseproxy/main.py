"""SimpleReverseProxy: a small local reverse proxy.

Source and target addresses come from ``.panel-config.json`` next to this file
(written by the control panel from the plugin's config). Command-line options
override the file so the proxy can also be run by hand or by tests. There are
no built-in addresses: every value must be configured before the proxy starts.
Standard library only.
"""

import argparse
import http.server
import json
import signal
import urllib.error
import urllib.request
from pathlib import Path

CONFIG_FILE = Path(__file__).with_name(".panel-config.json")

DEFAULTS = {
    "source_host": "",
    "source_port": "",
    "target_host": "",
    "target_port": "",
}


def load_config() -> dict:
    """Read panel settings; empty values mean the proxy is not configured."""
    config = dict(DEFAULTS)
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return config
    if not isinstance(data, dict):
        return config
    for key in ("source_host", "target_host"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            config[key] = value.strip()
    for key in ("source_port", "target_port"):
        value = data.get(key)
        if value in (None, ""):
            continue
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= port <= 65535:
            config[key] = port
    return config


class H(http.server.BaseHTTPRequestHandler):
    def do_all(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))) if "Content-Length" in self.headers else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "origin")}
        headers["Host"] = "localhost"
        req = urllib.request.Request(
            self.server.target + self.path,
            data=body,
            headers=headers,
            method=self.command,
        )
        try:
            with urllib.request.urlopen(req) as r:
                self.send_response(r.status)
                for k, v in r.headers.items():
                    if k.lower() != "transfer-encoding":
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(r.read())
        except urllib.error.HTTPError as e:
            self.send_response(e.code)
            self.end_headers()
            self.wfile.write(e.read())

    do_GET = do_POST = do_OPTIONS = do_all


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    config = load_config()
    parser = argparse.ArgumentParser(description="SimpleReverseProxy")
    parser.add_argument("--source-host", default=config["source_host"])
    parser.add_argument("--source-port", default=config["source_port"])
    parser.add_argument("--target-host", default=config["target_host"])
    parser.add_argument("--target-port", default=config["target_port"])
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # Ctrl+Break arrives as SIGBREAK on Windows; SIGBREAK does not exist on
    # macOS/Linux, where SIGINT (Ctrl+C) already raises KeyboardInterrupt.
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _interrupt)

    args = parse_args(argv)
    values = {
        "source_host": args.source_host,
        "source_port": args.source_port,
        "target_host": args.target_host,
        "target_port": args.target_port,
    }
    missing = [name for name, value in values.items() if value in (None, "")]
    if missing:
        print(
            "[SimpleReverseProxy] Not configured: missing "
            + ", ".join(missing)
            + ". Set source and target addresses on the Configure page.",
            flush=True,
        )
        return 2
    try:
        source_port = int(values["source_port"])
        target_port = int(values["target_port"])
    except (TypeError, ValueError):
        print("[SimpleReverseProxy] Ports must be numbers.", flush=True)
        return 2
    if not 1 <= source_port <= 65535 or not 1 <= target_port <= 65535:
        print("[SimpleReverseProxy] Ports must be between 1 and 65535.", flush=True)
        return 2

    target = f"http://{values['target_host']}:{target_port}".rstrip("/")
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    server = http.server.ThreadingHTTPServer(
        (values["source_host"], source_port), H
    )
    server.target = target
    server.daemon_threads = True
    print(f"[SimpleReverseProxy] Listening on http://{values['source_host']}:{source_port}", flush=True)
    print(f"[SimpleReverseProxy] Forwarding to {target}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
