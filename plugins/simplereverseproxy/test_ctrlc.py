import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

CREATE_NEW_PROCESS_GROUP = 0x00000200
HERE = os.path.dirname(os.path.abspath(__file__))


def port_open(port):
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def owner(port):
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"(Get-NetTCPConnection -LocalPort {port} -State Listen -EA SilentlyContinue |"
         f" Select-Object -First 1).OwningProcess"],
        capture_output=True, text=True).stdout.strip()
    return int(out) if out.isdigit() else None


p = subprocess.Popen(
    [sys.executable, "-u", "main.py",
     "--source-host", "127.0.0.1", "--source-port", "49211",
     "--target-host", "100.100.200.1", "--target-port", "49211"],
    cwd=HERE, creationflags=CREATE_NEW_PROCESS_GROUP,
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

for _ in range(50):
    if port_open(49211):
        break
    time.sleep(0.2)
else:
    print("FAIL: never started")
    print(p.communicate()[0])
    sys.exit(1)

r = urllib.request.urlopen("http://127.0.0.1:49211/openapi.json", timeout=10)
print(f"serving: {r.status} len={len(r.read())}")

pid = owner(49211)
print(f"python pid holding port: {pid}")

print("sending CTRL_BREAK (equivalent of Ctrl+C) to the process group...")
os.kill(p.pid, signal.CTRL_BREAK_EVENT)

try:
    out = p.communicate(timeout=15)[0]
    print(f"proxy exited, returncode={p.returncode}")
except subprocess.TimeoutExpired:
    print("FAIL: proxy is still running after Ctrl+Break")
    p.kill()
    print(p.communicate()[0])
    sys.exit(1)

time.sleep(1)
alive = pid is not None and subprocess.run(
    ["powershell", "-NoProfile", "-Command", f"if (Get-Process -Id {pid} -EA SilentlyContinue) {{'yes'}}"],
    capture_output=True, text=True).stdout.strip() == "yes"

print(f"python still alive: {alive}")
print(f"port 49211 still open: {port_open(49211)}")
print("\n--- proxy output ---")
print((out or "").strip()[-1500:])

ok = (not alive) and (not port_open(49211)) and p.returncode in (0, 1, 3221225786, -1073741510)
print("\nRESULT:", "PASS" if ok else "FAIL")
