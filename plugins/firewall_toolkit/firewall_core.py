"""Linux firewall engine handling for the Firewall Toolkit plugin.

iptables, UFW and nftables are managed through their own fixed command-line
tools with ``shell=False``. Request values only select an engine or a rule from
the live listing, or are validated (addresses, ports, chain names) before being
placed in a fixed argv list. The plugin's "enabled" flag means the toolkit may
manage that engine; it does not start or stop the host firewall service.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

try:  # host.py is the core's single source of OS detection when available.
    import host as _host

    HOST_OS = _host.HOST_OS
    HIDDEN = _host.hidden_process_kwargs()
except ImportError:  # standalone imports during development/tests
    _host = None
    HOST_OS = "linux" if os.name == "posix" else ""
    HIDDEN = {}

HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = HERE.parent.parent
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else PLUGIN_ROOT / "runtime"
) / "plugin_data" / "firewall_toolkit"
SETTINGS_FILE = DATA_DIR / "settings.json"

ENGINES: dict[str, dict[str, Any]] = {
    "iptables": {
        "label": "iptables", "binaries": ["iptables", "ip6tables"],
        "version_arg": "--version", "packages": {"apt": "iptables", "apk": "iptables"},
    },
    "ufw": {
        "label": "UFW", "binaries": ["ufw"],
        "version_arg": "--version", "packages": {"apt": "ufw", "apk": "ufw"},
    },
    "nftables": {
        "label": "nftables", "binaries": ["nft"],
        "version_arg": "--version", "packages": {"apt": "nftables", "apk": "nftables"},
    },
}
_CHAIN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,30}$")
_UFW_ACTION_RE = re.compile(r"^(allow|deny|reject|limit)$")
_TARGET_RE = re.compile(r"^(ACCEPT|DROP|REJECT)$")
_PROTO_RE = re.compile(r"^(tcp|udp|icmp|all)$")
_PORT_RE = re.compile(r"^(\d{1,5})(?::(\d{1,5}))?$")
_LOCK = threading.RLock()
_SNAPSHOT_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_BINARY_CACHE: dict[str, Any] = {"at": 0.0, "values": {}}


# --- persistence ------------------------------------------------------------------

def _defaults() -> dict[str, Any]:
    return {
        "engines": {key: {"enabled": False} for key in ENGINES},
        "disabled_rules": {key: [] for key in ENGINES},
    }


def load_settings() -> dict[str, Any]:
    result = _defaults()
    legacy = HERE / "settings.json"
    if legacy.is_file() and not SETTINGS_FILE.is_file():
        try:
            shutil.copy2(legacy, SETTINGS_FILE)
        except OSError:
            pass
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        engines = raw.get("engines")
        if isinstance(engines, dict):
            for key in ENGINES:
                if isinstance(engines.get(key), dict):
                    result["engines"][key].update(engines[key])
        disabled = raw.get("disabled_rules")
        if isinstance(disabled, dict):
            for key in ENGINES:
                if isinstance(disabled.get(key), list):
                    result["disabled_rules"][key] = disabled[key]
    return result


def save_settings(settings: dict[str, Any]) -> None:
    with _LOCK:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            temp = SETTINGS_FILE.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(settings, indent=2, sort_keys=True, ensure_ascii=False),
                encoding="utf-8",
            )
            temp.replace(SETTINGS_FILE)
        except OSError:
            pass


def _engine(key: Any) -> str:
    name = str(key or "").strip().lower()
    if name not in ENGINES:
        raise ValueError("Choose iptables, UFW or nftables.")
    return name


# --- command helpers ---------------------------------------------------------------

def _run(argv: list[str], timeout: int = 20) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            timeout=timeout, check=False, shell=False, **HIDDEN,
        )
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        return result.returncode == 0, output
    except FileNotFoundError:
        return False, "Command not found."
    except subprocess.TimeoutExpired:
        return False, f"Command timed out after {timeout} seconds."
    except OSError as exc:
        return False, str(exc)


def binary(name: str) -> str | None:
    now = time.monotonic()
    values = _BINARY_CACHE["values"]
    if values and now - _BINARY_CACHE["at"] < 20:
        return values.get(name)
    found: dict[str, str | None] = {}
    for tool in {item for engine in ENGINES.values() for item in engine["binaries"]} | {
        "apt-get", "apk", "sudo"
    }:
        path = shutil.which(tool)
        if not path:
            for folder in ("/usr/sbin", "/sbin", "/usr/bin", "/bin", "/usr/local/bin",
                           "/usr/local/sbin", "/opt/bin"):
                candidate = os.path.join(folder, tool)
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    path = candidate
                    break
        found[tool] = path
    _BINARY_CACHE.update({"at": now, "values": found})
    return found.get(name)


def distro() -> dict[str, str]:
    name, pretty = "", "Linux"
    try:
        for line in Path("/etc/os-release").read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            if line.startswith("ID="):
                name = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("PRETTY_NAME="):
                pretty = line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    manager = "apk" if binary("apk") else ("apt" if binary("apt-get") else "")
    return {"id": name, "pretty": pretty, "manager": manager}


def availability(engine: str) -> dict[str, Any]:
    engine = _engine(engine)
    found = {name: binary(name) for name in ENGINES[engine]["binaries"]}
    available = bool(found.get(ENGINES[engine]["binaries"][0]))
    version = ""
    if available:
        ok, output = _run(
            [found[ENGINES[engine]["binaries"][0]], ENGINES[engine]["version_arg"]], 10
        )
        version = output.splitlines()[0][:120] if ok and output else ""
    return {"available": available, "binaries": found, "version": version}


def install_command(engine: str) -> tuple[list[str], str]:
    """Fixed install argv for this engine; never derived from request data."""
    engine = _engine(engine)
    info = distro()
    manager = info["manager"]
    if not manager:
        return [], "No apt-get or apk found. Install the package with your distribution's package manager."
    package = ENGINES[engine]["packages"].get(manager) or engine
    if manager == "apk":
        argv = ["apk", "add", package]
        if os.geteuid() != 0:
            argv = ["sudo", "-n", *argv]
    else:
        argv = ["sudo", "-n", "apt-get", "install", "-y", package]
    return argv, " ".join(argv)


def install_engine(engine: str) -> tuple[bool, str]:
    engine = _engine(engine)
    if availability(engine)["available"]:
        return True, f"{ENGINES[engine]['label']} is already installed."
    argv, text = install_command(engine)
    if not argv:
        return False, text
    if os.geteuid() != 0 and not binary("sudo"):
        return False, f"Run the panel as root or install manually: {text}"
    ok, output = _run(argv, 300)
    if not ok and "sudo" in argv and "password" in output.lower():
        return False, f"Passwordless sudo is unavailable; run as root or use: {text}"
    if not ok:
        return False, (output[:400] or f"Install failed: {text}")
    _BINARY_CACHE.update({"at": 0.0, "values": {}})
    now = availability(engine)
    return (True, f"Installed {ENGINES[engine]['label']}." if now["available"] else
            f"Install command finished but the tool is still missing: {text}")


# --- rule snapshots ----------------------------------------------------------------

def _iptables_snapshot() -> dict[str, Any]:
    zones: list[dict[str, str]] = []
    rules: list[dict[str, Any]] = []
    for family, tool in (("ipv4", "iptables"), ("ipv6", "ip6tables")):
        path = binary(tool)
        if not path:
            continue
        ok, output = _run([path, "-S"], 15)
        if not ok:
            continue
        for line in output.splitlines():
            fields = line.split()
            if len(fields) >= 3 and fields[0] == "-P":
                zones.append({"family": family, "name": fields[1],
                              "policy": fields[2], "table": "filter"})
            elif len(fields) >= 2 and fields[0] == "-A":
                spec = " ".join(fields[2:])
                rules.append({
                    "id": f"{family}:{len(rules)}", "family": family,
                    "chain": fields[1], "spec": spec, "text": line.strip()[:300],
                    "target": fields[-1] if len(fields) > 2 else "",
                })
    return {"zones": zones, "rules": rules}


def _ufw_snapshot() -> dict[str, Any]:
    path = binary("ufw")
    zones: list[dict[str, str]] = []
    rules: list[dict[str, Any]] = []
    if not path:
        return {"zones": zones, "rules": rules}
    ok, output = _run([path, "status", "verbose"], 15)
    if not ok and "status" not in output.lower():
        return {"zones": zones, "rules": rules}
    for line in output.splitlines():
        text = line.strip()
        if text.startswith("Default:"):
            for part in text.split(":", 1)[1].split(","):
                match = re.match(r"(\w+)\s+\(([^)]+)\)", part.strip())
                if match:
                    zones.append({"name": match.group(1),
                                  "policy": match.group(2), "family": "all"})
        match = re.match(r"^\[\s*(\d+)\s*\]\s+(.*)$", text)
        if match:
            number, content = match.group(1), match.group(2).strip()
        elif re.match(r"^\S.*\s{2,}(ALLOW|DENY|REJECT|LIMIT)\b", text):
            number, content = str(len(rules) + 1), text
        else:
            continue
        parts = re.split(r"\s{2,}", content)
        if len(parts) < 2:
            continue
        action_match = re.match(r"(ALLOW|DENY|REJECT|LIMIT)(?:\s+(IN|OUT|FWD))?", parts[1])
        if not action_match:
            continue
        action = action_match.group(1).lower()
        rule = parts[0]
        proto = "tcp"
        if "/" in rule:
            rule, proto = rule.split("/", 1)
        if rule.endswith(("tcp", "udp")):
            rule, proto = rule.rsplit("/", 1)
        spec = f"{action} {rule}/{proto}"
        rules.append({
            "id": f"ufw:{number}", "number": int(number), "spec": spec,
            "text": content[:300], "action": action, "family": "all",
            "chain": action_match.group(2) or "in",
        })
    return {"zones": zones, "rules": rules}


def _nft_snapshot() -> dict[str, Any]:
    path = binary("nft")
    zones: list[dict[str, str]] = []
    rules: list[dict[str, Any]] = []
    if not path:
        return {"zones": zones, "rules": rules}
    ok, output = _run([path, "-a", "list", "ruleset"], 15)
    if not ok:
        return {"zones": zones, "rules": rules}
    family = table = chain = ""
    depth = 0
    for raw in output.splitlines():
        line = raw.strip()
        header = re.match(r"^table\s+([\w-]+)\s+([\w-]+)\s*\{", line)
        if header:
            family, table, depth = header.group(1), header.group(2), 1
            continue
        header = re.match(r"^chain\s+([\w-]+)\s*\{", line)
        if header:
            chain = header.group(1)
            depth = 2
            policy_match = re.search(r"policy\s+(\w+)", line)
            zones.append({"family": family, "table": table, "name": chain,
                          "policy": policy_match.group(1) if policy_match else ""})
            continue
        if line == "}":
            if depth == 2:
                chain = ""
            depth = max(0, depth - 1)
            continue
        match = re.match(r"^(.*?)\s*#\s*handle\s+(\d+)\s*$", line)
        if match and family and table and chain:
            spec = match.group(1).strip()
            rules.append({
                "id": f"nft:{family}:{table}:{chain}:{match.group(2)}",
                "family": family, "table": table, "chain": chain,
                "handle": int(match.group(2)), "spec": spec,
                "text": line[:300],
            })
    return {"zones": zones, "rules": rules}


_SNAPSHOTS = {
    "iptables": _iptables_snapshot,
    "ufw": _ufw_snapshot,
    "nftables": _nft_snapshot,
}


def snapshot(engine: str, *, force: bool = False) -> dict[str, Any]:
    engine = _engine(engine)
    now = time.monotonic()
    cached = _SNAPSHOT_CACHE["data"] or {}
    if not force and cached and now - _SNAPSHOT_CACHE["at"] < 3:
        return dict(cached.get(engine, {"zones": [], "rules": []}))
    data: dict[str, Any] = {}
    for key, collector in _SNAPSHOTS.items():
        if key == engine:
            try:
                data[key] = collector()
            except Exception as exc:
                data[key] = {"zones": [], "rules": [], "error": str(exc)[:200]}
        else:
            data[key] = cached.get(key, {"zones": [], "rules": []})
    _SNAPSHOT_CACHE.update({"at": now, "data": data})
    return dict(data[engine])


def status() -> dict[str, Any]:
    settings = load_settings()
    engines: list[dict[str, Any]] = []
    total = 0
    for key, info in ENGINES.items():
        available = availability(key)
        enabled = bool(settings["engines"][key].get("enabled"))
        rules: list[Any] = []
        zones: list[Any] = []
        if enabled and available["available"]:
            data = snapshot(key)
            rules, zones = data.get("rules", []), data.get("zones", [])
        total += len(rules)
        engines.append({
            "key": key, "label": info["label"], "enabled": enabled,
            "available": available["available"], "version": available["version"],
            "rule_count": len(rules), "zone_count": len(zones),
            "disabled": len(settings["disabled_rules"][key]),
        })
    return {"ok": True, "distro": distro()["pretty"], "engines": engines,
            "total_rules": total}


# --- validation and rule actions ---------------------------------------------------

def _address(value: str) -> str:
    text = str(value or "").strip()
    if not text or text.lower() in ("any", "all"):
        return "any"
    try:
        ipaddress.ip_network(text, strict=False)
    except ValueError as exc:
        raise ValueError(f"Invalid address or CIDR: {text}") from exc
    return text


def _port(value: str) -> str:
    text = str(value or "").strip()
    match = _PORT_RE.match(text)
    if not match:
        raise ValueError("Port must be 1-65535 or a range like 8000:8080.")
    values = [int(part) for part in match.groups() if part is not None]
    if any(number < 1 or number > 65535 for number in values):
        raise ValueError("Ports must be between 1 and 65535.")
    if len(values) == 2 and values[0] > values[1]:
        raise ValueError("The port range is reversed.")
    return text


def _find_rule(engine: str, identifier: str) -> dict[str, Any]:
    for rule in snapshot(engine).get("rules", []):
        if str(rule.get("id")) == identifier:
            return rule
    raise ValueError("Rule not found. Refresh the page and try again.")


def _delete_argv(engine: str, rule: dict[str, Any]) -> list[str]:
    if engine == "iptables":
        tool = "ip6tables" if rule.get("family") == "ipv6" else "iptables"
        path = binary(tool)
        if not path:
            raise ValueError(f"{tool} is not available.")
        return [path, "-t", "filter", "-D", rule["chain"], *shlex.split(rule["spec"])]
    if engine == "ufw":
        path = binary("ufw")
        if not path:
            raise ValueError("ufw is not available.")
        return [path, "delete", str(rule["number"])]
    path = binary("nft")
    if not path:
        raise ValueError("nft is not available.")
    return [path, "delete", "rule", rule["family"], rule["table"], rule["chain"],
            "handle", str(rule["handle"])]


def _restore_argv(engine: str, saved: dict[str, Any]) -> list[str]:
    if engine == "iptables":
        tool = "ip6tables" if saved.get("family") == "ipv6" else "iptables"
        path = binary(tool)
        if not path:
            raise ValueError(f"{tool} is not available.")
        return [path, "-A", saved["chain"], *shlex.split(saved["spec"])]
    if engine == "ufw":
        path = binary("ufw")
        if not path:
            raise ValueError("ufw is not available.")
        return [path, *shlex.split(saved["spec"])]
    path = binary("nft")
    if not path:
        raise ValueError("nft is not available.")
    return [path, "add", "rule", saved["family"], saved["table"], saved["chain"],
            *shlex.split(saved["spec"])]


def add_rule(engine: str, fields: dict[str, list[str]]) -> tuple[bool, str]:
    engine = _engine(engine)
    if not availability(engine)["available"]:
        return False, f"{ENGINES[engine]['label']} is not installed on this host."
    get = lambda name: str((fields.get(name) or [""])[0]).strip()

    if engine == "iptables":
        chain = get("chain") or "INPUT"
        if not _CHAIN_RE.match(chain):
            return False, "Choose a valid chain."
        target = get("target").upper()
        if not _TARGET_RE.match(target):
            return False, "Choose ACCEPT, DROP or REJECT."
        proto = get("proto").lower() or "all"
        if not _PROTO_RE.match(proto):
            return False, "Choose tcp, udp, icmp or all."
        argv = [binary("iptables") or "iptables", "-A", chain]
        if proto != "all":
            argv += ["-p", proto]
        source = _address(get("source"))
        destination = _address(get("destination"))
        if source != "any":
            argv += ["-s", source]
        if destination != "any":
            argv += ["-d", destination]
        port = get("port")
        if port:
            if proto not in ("tcp", "udp"):
                return False, "Ports require the tcp or udp protocol."
            argv += ["--dport", _port(port)]
        argv += ["-j", target]
        ok, output = _run(argv, 25)
        return ok, (output or f"Added iptables rule on {chain}.")[:400]

    if engine == "ufw":
        action = get("action").lower()
        if not _UFW_ACTION_RE.match(action):
            return False, "Choose allow, deny, reject or limit."
        port = get("port")
        proto = get("proto").lower() or "tcp"
        if not _PROTO_RE.match(proto) or proto == "all":
            return False, "Choose tcp or udp."
        part = f"{_port(port)}/{proto}" if port else proto
        argv = [binary("ufw") or "ufw", action]
        direction = get("direction")
        if direction in ("in", "out"):
            argv.append(direction)
        source = _address(get("source"))
        destination = _address(get("destination"))
        if source != "any":
            argv += ["from", source]
        if destination != "any":
            argv += ["to", destination]
        argv += [part]
        ok, output = _run(argv, 25)
        return ok, (output or "Added UFW rule.")[:400]

    family = get("family")
    table = get("table")
    chain = get("chain")
    target_chain = get("target_chain")
    if target_chain.count("|") == 2 and not (family and table and chain):
        family, table, chain = target_chain.split("|", 2)
    zones = snapshot("nftables").get("zones", [])
    known = {(z["family"], z["table"], z["name"]) for z in zones}
    if (family, table, chain) not in known:
        return False, "Choose a table and chain that currently exist."
    target = get("target").lower()
    if target not in ("accept", "drop", "reject"):
        return False, "Choose accept, drop or reject."
    argv = [binary("nft") or "nft", "add", "rule", family, table, chain]
    source = _address(get("source"))
    if source != "any":
        argv += [f"{family}saddr" if family == "ip6" else "ip saddr", source]
    port = get("port")
    proto = get("proto").lower() or "tcp"
    if port:
        if proto not in ("tcp", "udp"):
            return False, "Ports require tcp or udp."
        argv += [f"{proto} dport", _port(port)]
    argv.append(target)
    ok, output = _run(argv, 25)
    return ok, (output or "Added nftables rule.")[:400]


def change_rule(engine: str, fields: dict[str, list[str]], *, disable: bool) -> tuple[bool, str]:
    engine = _engine(engine)
    identifier = str((fields.get("id") or [""])[0])
    settings = load_settings()
    rule = _find_rule(engine, identifier)
    ok, output = _run(_delete_argv(engine, rule), 25)
    if not ok:
        return False, (output or "Could not change the rule.")[:400]
    if disable:
        saved = dict(rule)
        saved["sid"] = f"{int(time.time() * 1000):x}"
        settings["disabled_rules"][engine].insert(0, saved)
        settings["disabled_rules"][engine] = settings["disabled_rules"][engine][:200]
        save_settings(settings)
        return True, "Rule disabled; it can be restored from the disabled list."
    return True, "Rule removed."


def remove_disabled(engine: str, sid: str) -> tuple[bool, str]:
    engine = _engine(engine)
    settings = load_settings()
    before = len(settings["disabled_rules"][engine])
    settings["disabled_rules"][engine] = [
        item for item in settings["disabled_rules"][engine] if item.get("sid") != sid
    ]
    if len(settings["disabled_rules"][engine]) == before:
        return False, "Saved rule not found."
    save_settings(settings)
    return True, "Removed the disabled rule from the saved list."


def restore_rule(engine: str, sid: str) -> tuple[bool, str]:
    engine = _engine(engine)
    settings = load_settings()
    saved = next((item for item in settings["disabled_rules"][engine]
                  if item.get("sid") == sid), None)
    if saved is None:
        return False, "Saved rule not found."
    ok, output = _run(_restore_argv(engine, saved), 25)
    if not ok:
        return False, (output or "Could not restore the rule.")[:400]
    settings["disabled_rules"][engine] = [
        item for item in settings["disabled_rules"][engine] if item.get("sid") != sid
    ]
    save_settings(settings)
    return True, "Rule restored."
