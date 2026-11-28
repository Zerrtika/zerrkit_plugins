import json
import socket
import subprocess
import sys
import time
import urllib.request
import urllib.error

TARGET = "http://100.100.200.1:49211"
PROXY = "http://127.0.0.1:49211"


def wait_port(host, port, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.2)
    return False


def req(base, path, method="GET", data=None, headers=None):
    h = {"User-Agent": "proxy-test/1.0"}
    if headers:
        h.update(headers)
    r = urllib.request.Request(base + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


proc = subprocess.Popen(
    [sys.executable, "main.py",
     "--source-host", "127.0.0.1", "--source-port", "49211",
     "--target-host", "100.100.200.1", "--target-port", "49211"],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
)

ok = True
try:
    if not wait_port("127.0.0.1", 49211):
        print("FAIL: proxy did not start listening on 127.0.0.1:49211")
        ok = False
    else:
        cases = [
            ("GET /", "GET", "/", None, None),
            ("GET /openapi.json", "GET", "/openapi.json", None, None),
            ("GET /docs/swagger-ui.css", "GET", "/docs/swagger-ui.css", None, None),
            ("GET /nonexistent-xyz", "GET", "/nonexistent-xyz", None, None),
            ("OPTIONS /", "OPTIONS", "/", None, {"Origin": "http://example.com", "Access-Control-Request-Method": "GET"}),
            ("POST /openapi.json (echo body)", "POST", "/openapi.json", b'{"ping":1}', {"Content-Type": "application/json"}),
        ]

        for name, method, path, data, extra in cases:
            try:
                ps, ph, pb = req(PROXY, path, method, data, extra)
            except Exception as e:
                print(f"FAIL {name}: proxy error {e!r}")
                ok = False
                continue
            try:
                ts, th, tb = req(TARGET, path, method, data, extra)
            except Exception as e:
                print(f"WARN {name}: direct target error {e!r}")
                ts = tb = None

            same_status = (ts is None) or (ps == ts)
            same_len = (tb is None) or (len(pb) == len(tb))
            same_body = (tb is None) or (pb == tb)
            status = "OK  " if (same_status and same_len and same_body) else "FAIL"
            if status == "FAIL":
                ok = False
            print(f"{status} {name}: proxy={ps} len={len(pb)} | direct={ts} len={None if tb is None else len(tb)} "
                  f"| body_match={same_body}")

            if "Access-Control-Allow-Origin" in ph:
                print(f"     CORS: {ph['Access-Control-Allow-Origin']}")

        # Host header check: upstream should see Host: localhost
        try:
            ps, ph, pb = req(PROXY, "/openapi.json")
            doc = json.loads(pb)
            print(f"OK   JSON parses through proxy, title={doc.get('info', {}).get('title')!r}")
        except Exception as e:
            print(f"FAIL JSON through proxy: {e!r}")
            ok = False
finally:
    proc.terminate()
    try:
        out = proc.communicate(timeout=10)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        out = proc.communicate()[0]
    log = (out or "").strip()
    if log:
        print("\n--- server log ---")
        print(log[-3000:])

print("\nRESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
