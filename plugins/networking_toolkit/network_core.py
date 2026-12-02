"""Cross-platform socket inventory for the Networking Toolkit plugin.

The collectors use only the operating system's own tools: ``netstat`` and
PowerShell/CIM on Windows, ``/proc`` on Linux (Debian, Ubuntu, Alpine and
others), and ``lsof`` on macOS. Docker ownership is read from ``docker ps`` and
firewall-blocked ports from the host's firewall rules. Every command is a fixed
argv list run with ``shell=False``; no request value ever reaches a command.
"""

from __future__ import annotations

import csv
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import time
from collections import Counter
from typing import Any

try:  # host.py is the core's single source of OS detection when available.
    import host as _host

    HOST_OS = _host.HOST_OS
    HIDDEN = _host.hidden_process_kwargs()
except ImportError:  # standalone imports during development/tests
    _host = None
    HOST_OS = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(
        platform.system(), ""
    )
    HIDDEN = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if os.name == "nt"
        else {}
    )

CACHE_SECONDS = 3
_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_DOCKER_CACHE: dict[str, Any] = {"at": 0.0, "ports": {}}
_FIREWALL_CACHE: dict[str, Any] = {"at": 0.0, "ports": set()}
_PROCESS_CACHE: dict[str, Any] = {"at": 0.0, "names": {}}

_LINUX_STATES = {
    "01": "ESTABLISHED", "02": "SYN_SENT", "03": "SYN_RECV",
    "04": "FIN_WAIT1", "05": "FIN_WAIT2", "06": "TIME_WAIT",
    "07": "CLOSE", "08": "CLOSE_WAIT", "09": "LAST_ACK",
    "0A": "LISTEN", "0B": "CLOSING", "0C": "NEW_SYN_RECV",
}
_PORT_RE = re.compile(r":(\d{1,5})\s*->")
_NUM_RE = re.compile(r"\b(\d{1,5})(?:\s*-\s*(\d{1,5}))?\b")


def _run(argv: list[str], timeout: int = 10) -> tuple[bool, str]:
    """Run a fixed argv list without a shell and return (ok, combined output)."""
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            timeout=timeout, check=False, shell=False, **HIDDEN,
        )
        output = (result.stdout or "").strip() or (result.stderr or "").strip()
        return result.returncode == 0, output
    except FileNotFoundError:
        return False, ""
    except subprocess.TimeoutExpired:
        return False, ""
    except OSError:
        return False, ""


def _binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    # Minimal PATH on Alpine and frozen GUI launches still find common tools.
    for folder in ("/usr/bin", "/bin", "/usr/sbin", "/sbin", "/usr/local/bin",
                   "/opt/bin", os.path.expanduser("~/.local/bin")):
        candidate = os.path.join(folder, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _addr_port(text: str) -> tuple[str, int]:
    """Split ``[::1]:443`` / ``0.0.0.0:80`` / ``*:22`` into address and port."""
    raw = str(text or "").strip()
    if raw.startswith("["):
        end = raw.find("]")
        if end >= 0:
            address = raw[1:end]
            try:
                return address or "*", int(raw[end + 2:])
            except (ValueError, IndexError):
                return address or "*", 0
    if "." in raw or ":" in raw:
        address, sep, tail = raw.rpartition(":")
        if sep and tail.isdigit():
            return address or "*", int(tail)
    return raw or "*", 0


def _row(proto: str, address: str, port: int, state: str,
         pid: str = "", process: str = "") -> dict[str, Any]:
    return {
        "proto": proto.upper(), "address": address or "*", "port": int(port),
        "state": state or ("UDP" if proto.upper() == "UDP" else "UNKNOWN"),
        "pid": str(pid or ""), "process": process or "",
    }


# --- Windows ---------------------------------------------------------------------

def _windows_ports() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    netstat = _binary("netstat.exe") or _binary("netstat")
    if not netstat:
        return rows
    for proto in ("TCP", "UDP"):
        ok, output = _run([netstat, "-ano", "-p", proto], 15)
        if not ok:
            continue
        for line in output.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            address, port = _addr_port(parts[1])
            if not port:
                continue
            if proto == "TCP" and len(parts) >= 5:
                state, pid = parts[3], parts[4]
            else:
                state = "UDP"
                pid = parts[3] if parts[3].isdigit() else (parts[4] if len(parts) >= 5 else "")
            rows.append(_row(proto, address, port, state, pid))
    return rows


def _windows_process_names() -> dict[str, str]:
    now = time.monotonic()
    cached = _PROCESS_CACHE["names"]
    if cached and now - _PROCESS_CACHE["at"] < CACHE_SECONDS:
        return dict(cached)
    names: dict[str, str] = {}
    tasklist = _binary("tasklist.exe") or _binary("tasklist")
    if tasklist:
        ok, output = _run([tasklist, "/FO", "CSV", "/NH"], 15)
        if ok:
            for fields in csv.reader(output.splitlines()):
                if len(fields) >= 2 and fields[1].strip().isdigit():
                    names[fields[1].strip()] = fields[0].strip().strip('"')
    _PROCESS_CACHE.update({"at": now, "names": names})
    return dict(names)


# --- Linux ------------------------------------------------------------------------

def _hex_ip(raw: str, ipv6: bool) -> str:
    try:
        if ipv6:
            packed = b"".join(
                struct.pack("<I", int(raw[i:i + 8], 16))
                for i in range(0, 32, 8)
            )
            return socket.inet_ntop(socket.AF_INET6, packed)
        return socket.inet_ntoa(struct.pack("<I", int(raw, 16)))
    except (ValueError, OSError, struct.error):
        return "*"


def _linux_inodes() -> dict[str, tuple[str, str]]:
    """Map socket inode -> (pid, process name) from /proc."""
    now = time.monotonic()
    cached = _PROCESS_CACHE["names"]
    if cached and now - _PROCESS_CACHE["at"] < CACHE_SECONDS:
        return dict(cached)
    result: dict[str, tuple[str, str]] = {}
    try:
        pids = [name for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        pids = []
    for pid in pids:
        try:
            name = (os.path.join("/proc", pid, "comm").read_text(
                encoding="utf-8", errors="replace").strip() or pid)
        except OSError:
            name = pid
        try:
            fds = os.listdir(os.path.join("/proc", pid, "fd"))
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join("/proc", pid, "fd", fd))
            except OSError:
                continue
            match = re.fullmatch(r"socket:\[(\d+)\]", target)
            if match:
                result.setdefault(match.group(1), (pid, name))
    _PROCESS_CACHE.update({"at": now, "names": result})
    return dict(result)


def _linux_ports() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    files = (
        ("tcp", False, "TCP"), ("tcp6", True, "TCP"),
        ("udp", False, "UDP"), ("udp6", True, "UDP"),
    )
    inodes: dict[str, tuple[str, str]] | None = None
    for filename, ipv6, proto in files:
        path = os.path.join("/proc", "net", filename)
        try:
            lines = open(path, encoding="utf-8", errors="replace").read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10:
                continue
            # /proc addresses are hex encoded: HEXIP:HEXPORT.
            hex_ip, _, hex_port = fields[1].rpartition(":")
            address = _hex_ip(hex_ip, ipv6)
            try:
                port = int(hex_port, 16)
            except ValueError:
                continue
            inode = fields[9]
            if inode not in ("0", ""):
                if inodes is None:
                    inodes = _linux_inodes()
                pid, name = inodes.get(inode, ("", ""))
            else:
                pid, name = "", ""
            rows.append(_row(
                proto, address, port,
                _LINUX_STATES.get(fields[3].upper(), fields[3].upper() or "UDP"),
                pid, name,
            ))
    return rows


# --- macOS -----------------------------------------------------------------------

def _macos_ports() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    lsof = _binary("lsof")
    if not lsof:
        return rows
    ok, output = _run([lsof, "-nP", "-iTCP", "-iUDP"], 15)
    if not ok:
        return rows
    for line in output.splitlines()[1:]:
        fields = line.split(None, 9)
        if len(fields) < 10:
            continue
        proto = fields[4].upper()
        if proto not in ("TCP", "UDP"):
            continue
        name = fields[9]
        state_match = re.search(r"\(([A-Z_]+)\)\s*$", name)
        state = state_match.group(1) if state_match else ("UDP" if proto == "UDP" else "ACTIVE")
        address_text = name[:state_match.start()].strip() if state_match else name.strip()
        address, port = _addr_port(address_text.split()[0] if address_text else "")
        if not port:
            continue
        rows.append(_row(proto, address, port, state, fields[1], fields[0]))
    return rows


# --- Docker and firewall attribution ----------------------------------------------

def _docker_ports() -> dict[tuple[int, str], str]:
    now = time.monotonic()
    cached = _DOCKER_CACHE["ports"]
    if cached and now - _DOCKER_CACHE["at"] < CACHE_SECONDS:
        return dict(cached)
    ports: dict[tuple[int, str], str] = {}
    docker = _binary("docker")
    if docker:
        ok, output = _run(
            [docker, "ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Ports}}"], 10
        )
        if ok:
            for line in output.splitlines():
                fields = line.split("\t")
                if len(fields) < 3:
                    continue
                name = fields[1].strip()
                for part in fields[2].split(","):
                    match = _PORT_RE.search(part)
                    if match:
                        proto = "udp" if "/udp" in part.lower() else "tcp"
                        ports[(int(match.group(1)), proto)] = name
    _DOCKER_CACHE.update({"at": now, "ports": ports})
    return dict(ports)


def _expand_ports(text: str) -> set[int]:
    result: set[int] = set()
    for start, end in _NUM_RE.findall(str(text or "")):
        try:
            low = int(start)
            high = int(end) if end else low
            if 1 <= low <= 65535 and low <= high <= 65535 and high - low <= 4096:
                result.update(range(low, high + 1))
        except ValueError:
            continue
    return result


def _blocked_ports() -> set[int]:
    now = time.monotonic()
    cached = _FIREWALL_CACHE["ports"]
    if cached and now - _FIREWALL_CACHE["at"] < 15:
        return set(cached)
    ports: set[int] = set()
    if HOST_OS == "windows":
        powershell = _binary("powershell.exe") or _binary("powershell")
        if powershell:
            command = (
                "Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True | "
                "Get-NetFirewallPortFilter | Select-Object -ExpandProperty LocalPort"
            )
            ok, output = _run([powershell, "-NoProfile", "-NonInteractive",
                               "-Command", command], 20)
            if ok:
                ports |= _expand_ports(output)
        if not ports:
            netsh = _binary("netsh.exe") or _binary("netsh")
            if netsh:
                ok, output = _run(
                    [netsh, "advfirewall", "firewall", "show", "rule",
                     "name=all", "dir=in", "action=block"], 20
                )
                if ok:
                    for line in output.splitlines():
                        if "LocalPort:" in line:
                            ports |= _expand_ports(line.split("LocalPort:", 1)[1])
    elif HOST_OS == "linux":
        for binary in ("iptables", "ip6tables"):
            executable = _binary(binary)
            if not executable:
                continue
            ok, output = _run([executable, "-S", "INPUT"], 10)
            if not ok:
                continue
            for line in output.splitlines():
                if re.search(r"-j\s+(DROP|REJECT)", line):
                    ports |= _expand_ports(" ".join(
                        match.group(0) for match in re.finditer(
                            r"--dports?\s+[\d:\-,]+", line
                        )
                    ))
        nft = _binary("nft")
        if nft:
            ok, output = _run([nft, "list", "ruleset"], 10)
            if ok:
                for line in output.splitlines():
                    if re.search(r"\b(drop|reject)\b", line):
                        ports |= _expand_ports(" ".join(
                            match.group(0) for match in re.finditer(
                                r"dport\s+[\d:\-,]+", line
                            )
                        ))
    elif HOST_OS == "macos":
        pfctl = _binary("pfctl")
        if pfctl:
            ok, output = _run([pfctl, "-sr"], 10)
            if ok:
                for line in output.splitlines():
                    if line.strip().startswith("block"):
                        ports |= _expand_ports(" ".join(
                            match.group(0) for match in re.finditer(
                                r"port\s+[\d:\-,]+", line
                            )
                        ))
    _FIREWALL_CACHE.update({"at": now, "ports": ports})
    return set(ports)


# --- public API -------------------------------------------------------------------

def snapshot(*, force: bool = False) -> dict[str, Any]:
    """Return a cached JSON-ready inventory of active ports."""
    now = time.monotonic()
    cached = _CACHE["data"]
    if cached is not None and not force and now - _CACHE["at"] < CACHE_SECONDS:
        return dict(cached)

    if HOST_OS == "windows":
        rows = _windows_ports()
        names = _windows_process_names()
        for row in rows:
            row["process"] = names.get(row["pid"], "")
    elif HOST_OS == "linux":
        rows = _linux_ports()
    elif HOST_OS == "macos":
        rows = _macos_ports()
    else:
        rows = []

    docker = _docker_ports()
    blocked = _blocked_ports()
    seen: set[tuple[str, int, str]] = set()
    ports: list[dict[str, Any]] = []
    for row in rows:
        key = (row["proto"], row["port"], row["address"])
        if key in seen:
            continue
        seen.add(key)
        proto = row["proto"].lower()
        container = docker.get((row["port"], proto)) or docker.get(
            (row["port"], "tcp" if proto == "udp" else "udp")
        ) or ""
        is_blocked = row["port"] in blocked
        if is_blocked:
            kind = "firewall"
        elif container:
            kind = "docker"
        elif row["pid"] and row["pid"] != "0":
            kind = "process"
        else:
            kind = "other"
        ports.append({
            **row,
            "container": container,
            "blocked": is_blocked,
            "kind": kind,
        })
    ports.sort(key=lambda item: (item["port"], item["proto"], item["address"]))
    counts = Counter(item["kind"] for item in ports)
    data = {
        "ok": True,
        "os": HOST_OS or "unknown",
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ports": ports,
        "total": len(ports),
        "counts": {
            "docker": counts.get("docker", 0),
            "firewall": counts.get("firewall", 0),
            "process": counts.get("process", 0),
            "other": counts.get("other", 0),
        },
    }
    _CACHE.update({"at": now, "data": data})
    return dict(data)
