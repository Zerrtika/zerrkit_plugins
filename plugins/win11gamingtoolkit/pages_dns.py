"""Win11GamingToolkit DNS checker: DNS latency page contributed to the control panel.

Split out of Win11GamingTweaker so it can be installed, enabled or disabled on
its own. The core app calls ``render_dns`` (declared in plugin.json) with the
request query dict. Checks are real UDP DNS A-queries sent in parallel; changes
use fixed ``netsh`` argv lists built from constants. No request value is ever
passed to a shell, and the page refuses actions off Windows.
"""

from __future__ import annotations

import html
import ipaddress
import json
import os
import random
import shutil
import re
import socket
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
CONTROL_PANEL = ROOT / "control_panel"
if str(CONTROL_PANEL) not in sys.path:
    sys.path.insert(0, str(CONTROL_PANEL))
import host

HERE = Path(__file__).resolve().parent
# Runtime state lives outside the plugin folder so marketplace updates cannot
# delete it; old in-folder files are copied on first load.
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else ROOT / "runtime"
) / "plugin_data" / "win11gamingtoolkit"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
DNS_FILE = DATA_DIR / "dns_settings.json"
_LEGACY_DNS_FILE = HERE / "dns_settings.json"
if _LEGACY_DNS_FILE.is_file() and not DNS_FILE.is_file():
    try:
        shutil.copy2(_LEGACY_DNS_FILE, DNS_FILE)
    except OSError:
        pass
DNS_PATH = "/win11-gaming-dns"
DNS_TIMEOUT = 2.0
_CMD_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if host.IS_WINDOWS else 0

PROVIDERS: dict[str, dict[str, Any]] = {
    "cloudflare": {"name": "Cloudflare", "primary": "1.1.1.1", "secondary": "1.0.0.1",
                   "privacy": True, "security": True, "note": "No logs (audited); DNSSEC; fast global anycast."},
    "google": {"name": "Google", "primary": "8.8.8.8", "secondary": "8.8.4.4",
               "privacy": False, "security": True, "note": "Very reliable; retains some query data for abuse prevention."},
    "quad9": {"name": "Quad9", "primary": "9.9.9.9", "secondary": "149.112.112.112",
              "privacy": True, "security": True, "note": "No logs; blocks known malicious domains; DNSSEC."},
    "opendns": {"name": "OpenDNS", "primary": "208.67.222.222", "secondary": "208.67.220.220",
                "privacy": False, "security": True, "note": "Phishing blocking and customizable filtering."},
    "adguard": {"name": "AdGuard DNS", "primary": "94.140.14.14", "secondary": "94.140.15.15",
                "privacy": True, "security": True, "note": "No logs; blocks ads and trackers by default."},
    "cleanbrowsing": {"name": "CleanBrowsing", "primary": "185.228.168.9", "secondary": "185.228.169.9",
                      "privacy": True, "security": True, "note": "No logs; family-filter and security-focused resolvers."},
}


# --- helpers ---------------------------------------------------------------------

def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _q(query: dict[str, list[str]] | None, name: str, limit: int = 120) -> str:
    if not query:
        return ""
    values = query.get(name)
    return str(values[0]).strip()[:limit] if values else ""


def _run(argv: list[str], timeout: float = 12.0) -> tuple[int, str]:
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            timeout=timeout, check=False, creationflags=_CMD_FLAGS,
        )
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)


def _is_admin() -> bool:
    if not host.IS_WINDOWS:
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _notice(ok: bool, text: str) -> str:
    kind = "success" if ok else "warning"
    return f'<div role="status" class="alert alert-{kind} mb-4"><span>{_esc(text)}</span></div>'


def _badge(text: str, kind: str) -> str:
    return f'<span class="badge badge-soft badge-{kind} badge-sm">{_esc(text)}</span>'


def _link(label: str, *, action: str, key: str = "", iface: str = "", style: str = "btn-xs") -> str:
    params = [f"action={action}"]
    if key:
        params.append("key=" + quote(key, safe=""))
    if iface:
        params.append("iface=" + quote(iface, safe=""))
    return (
        f'<a class="btn {style}" href="{DNS_PATH}?{"&amp;".join(params)}">'
        f'{_esc(label)}</a>'
    )


# --- settings and provider logic -------------------------------------------------

def _load_dns() -> dict[str, Any]:
    data: dict[str, Any] = {}
    try:
        loaded = json.loads(DNS_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    for key, default in (("custom", {}), ("results", {}), ("iface", ""), ("checked_at", "")):
        if not isinstance(data.get(key), type(default)):
            data[key] = default
    return data


def _save_dns(data: dict[str, Any]) -> None:
    try:
        DNS_FILE.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def _providers(settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result = dict(PROVIDERS)
    for key, item in settings["custom"].items():
        if isinstance(item, dict) and item.get("primary"):
            result[key] = item
    return result


def _interfaces() -> list[str]:
    code, out = _run(["netsh", "interface", "ipv4", "show", "interfaces"])
    names: list[str] = []
    if code != 0:
        return names
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].isdigit():
            name = " ".join(parts[4:]).strip()
            if _valid_iface(name):
                names.append(name)
    return names[:20]


def _valid_iface(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,99}", name))


def _default_interface(interfaces: list[str]) -> str:
    """Prefer the adapter that owns the default route, not the loopback one."""
    if not host.IS_WINDOWS:
        return ""
    script = (
        "Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway -ne $null } | "
        "Select-Object -First 1 -ExpandProperty InterfaceAlias"
    )
    code, out = _run(["powershell", "-NoProfile", "-Command", script], timeout=10)
    if code == 0:
        name = out.strip().splitlines()[0].strip() if out.strip() else ""
        if _valid_iface(name) and name in interfaces:
            return name
    # Fallback: first connected adapter that is not a loopback/pseudo interface.
    code, out = _run(["netsh", "interface", "ipv4", "show", "interfaces"])
    if code == 0:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 5 or not parts[0].isdigit():
                continue
            name = " ".join(parts[4:]).strip()
            if parts[3].lower() != "connected" or "loopback" in name.lower():
                continue
            if _valid_iface(name) and name in interfaces:
                return name
    return interfaces[0] if interfaces else ""


def _dns_query(server: str, domain: str = "example.com") -> tuple[float | None, str]:
    try:
        ipaddress.ip_address(server)
        transaction = random.randint(0, 65535)
        packet = struct.pack(">HHHHHH", transaction, 0x0100, 1, 0, 0, 0)
        for label in domain.split("."):
            packet += bytes((len(label),)) + label.encode("ascii")
        packet += b"\x00" + struct.pack(">HH", 1, 1)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(DNS_TIMEOUT)
        started = time.perf_counter()
        sock.sendto(packet, (server, 53))
        reply, _ = sock.recvfrom(512)
        elapsed = (time.perf_counter() - started) * 1000
        sock.close()
        if len(reply) < 12 or struct.unpack(">H", reply[:2])[0] != transaction:
            return None, "Unexpected response"
        if struct.unpack(">H", reply[6:8])[0] == 0:
            return None, "No A record"
        return round(elapsed, 1), ""
    except socket.timeout:
        return None, "Timed out"
    except (OSError, ValueError, struct.error) as exc:
        return None, str(exc)[:80]


def _check_dns(settings: dict[str, Any]) -> tuple[bool, str]:
    providers = _providers(settings)
    targets = [(key, item["primary"]) for key, item in providers.items() if item.get("primary")]

    def run(item: tuple[str, str]) -> tuple[str, dict[str, Any]]:
        key, server = item
        ms, error = _dns_query(server)
        return key, {"ms": ms, "ok": ms is not None, "error": error}

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = dict(pool.map(run, targets))
    settings["results"] = results
    settings["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _save_dns(settings)
    good = sum(1 for item in results.values() if item["ok"])
    return good > 0, f"Checked {len(targets)} servers; {good} answered within {DNS_TIMEOUT:.0f}s."


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9 ._-]", "", value).strip()[:40]


def _add_dns(settings: dict[str, Any], name: str, primary: str, secondary: str) -> tuple[bool, str]:
    name = _safe_name(name)
    if not name:
        return False, "Enter a name using letters, numbers, spaces, dots, dashes or underscores."
    try:
        primary = str(ipaddress.IPv4Address(primary.strip()))
        secondary = str(ipaddress.IPv4Address(secondary.strip())) if secondary.strip() else ""
    except ValueError:
        return False, "Enter valid IPv4 addresses for the DNS servers."
    base = "custom_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:24]
    key, index = base, 2
    providers = _providers(settings)
    while key in providers:
        key, index = f"{base}_{index}", index + 1
    settings["custom"][key] = {
        "name": name, "primary": primary, "secondary": secondary,
        "privacy": False, "security": False, "note": "Custom server you added.",
    }
    _save_dns(settings)
    return True, f"Added {name} ({primary}). Run a latency check to include it."


def _set_dns(settings: dict[str, Any], key: str, iface: str = "") -> tuple[bool, str]:
    provider = _providers(settings).get(key)
    if provider is None or not provider.get("primary"):
        return False, "Unknown DNS provider."
    iface = iface or settings.get("iface") or ""
    if not _valid_iface(iface) or iface not in _interfaces():
        return False, "Choose a valid network interface first."
    code, out = _run(["netsh", "interface", "ipv4", "set", "dnsservers",
                      f"name={iface}", "static", provider["primary"], "primary"], timeout=20)
    if code == 0 and provider.get("secondary"):
        code2, out2 = _run(["netsh", "interface", "ipv4", "add", "dnsservers",
                            f"name={iface}", provider["secondary"], "index=2"], timeout=20)
        if code2 != 0:
            out, code = out2, code2
    detail = out.strip().splitlines()
    return code == 0, f"{provider['name']} on {iface}: {'applied' if code == 0 else 'failed'} — {(detail[0] if detail else '')[:160]}"


def _restore_dns(settings: dict[str, Any], iface: str = "") -> tuple[bool, str]:
    iface = iface or settings.get("iface") or ""
    if not _valid_iface(iface) or iface not in _interfaces():
        return False, "Choose a valid network interface first."
    code, out = _run(["netsh", "interface", "ipv4", "set", "dnsservers",
                      f"name={iface}", "source=dhcp"], timeout=20)
    detail = out.strip().splitlines()
    return code == 0, f"Automatic DNS on {iface}: {'restored' if code == 0 else 'failed'} — {(detail[0] if detail else '')[:160]}"


def _current_dns(iface: str) -> str:
    """Report the DNS servers currently configured on an interface."""
    if not host.IS_WINDOWS or not _valid_iface(iface):
        return "Unavailable"
    code, out = _run(
        ["netsh", "interface", "ipv4", "show", "dnsservers", f"name={iface}"],
        timeout=10,
    )
    if code != 0:
        return "Unavailable"
    servers: list[str] = []
    mode = ""
    for line in out.splitlines():
        if "Statically Configured DNS Servers:" in line:
            mode = "Static"
            tail = line.split(":", 1)[1].strip()
            if tail:
                servers.append(tail)
        elif "configured through DHCP" in line:
            mode = "Automatic (DHCP)"
            tail = line.split(":", 1)[1].strip()
            if tail:
                servers.append(tail)
        elif servers and re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", line.strip()):
            servers.append(line.strip())
    if not servers:
        return "Automatic (DHCP) — no servers reported" if "DHCP enabled" in out else "None"
    return f"{mode or 'Configured'}: {', '.join(servers)}"


def _best(providers: dict[str, dict[str, Any]], results: dict[str, Any], flag: str | None) -> str:
    candidates = [
        (item["ms"], key) for key, item in results.items()
        if item.get("ok") and isinstance(item.get("ms"), (int, float))
        and key in providers and (flag is None or providers[key].get(flag))
    ]
    return min(candidates)[1] if candidates else ""


# --- page handler ----------------------------------------------------------------

def render_dns(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    action = _q(query, "action")
    settings = _load_dns()
    interfaces = _interfaces() if host.IS_WINDOWS else []
    chosen = settings.get("iface") or ""
    if "loopback" in chosen.lower():
        chosen = ""  # an earlier version could save the loopback adapter
    if chosen and chosen not in interfaces:
        interfaces.insert(0, chosen)
    if not chosen:
        chosen = _default_interface(interfaces)
        if chosen:
            settings["iface"] = chosen
            _save_dns(settings)
    notice = ""
    if action:
        if not host.IS_WINDOWS:
            notice = _notice(False, "Windows-only plugin: no changes were made on this host.")
        elif action == "check":
            notice = _notice(*_check_dns(settings))
        elif action == "add":
            notice = _notice(*_add_dns(
                settings, _q(query, "name"), _q(query, "primary"), _q(query, "secondary")
            ))
        elif action == "remove":
            key = _q(query, "key")
            if key.startswith("custom_") and key in settings["custom"]:
                del settings["custom"][key]
                settings["results"].pop(key, None)
                _save_dns(settings)
                notice = _notice(True, f"Removed custom provider {key}.")
            else:
                notice = _notice(False, "That custom provider does not exist.")
        elif action == "set":
            notice = _notice(*_set_dns(
                settings, _q(query, "key"), _q(query, "iface") or chosen
            ))
        elif action == "restore":
            notice = _notice(*_restore_dns(settings, _q(query, "iface") or chosen))
        elif action == "iface":
            iface = _q(query, "iface")
            if _valid_iface(iface) and iface in interfaces:
                settings["iface"] = iface
                chosen = iface
                _save_dns(settings)
                notice = _notice(True, f"Network interface set to {iface}.")
            else:
                notice = _notice(False, "Invalid interface name.")
        else:
            notice = _notice(False, "Unknown action.")

    providers = _providers(settings)
    results = settings.get("results") or {}
    current_dns = _current_dns(chosen) if chosen else "No interface selected"
    options = "".join(
        f'<option value="{_esc(name)}"{" selected" if name == chosen else ""}>{_esc(name)}</option>'
        for name in interfaces
    ) or '<option value="">No interface detected</option>'

    gaming = _best(providers, results, None)
    privacy = _best(providers, results, "privacy")
    security = _best(providers, results, "security")

    def label(key: str) -> str:
        return _esc(providers.get(key, {}).get("name", key)) if key else "—"

    cards: list[str] = []
    for key, provider in providers.items():
        result = results.get(key) or {}
        ms = result.get("ms")
        latency = f"{ms} ms" if isinstance(ms, (int, float)) else str(result.get("error") or "Not checked")
        state = _badge("Best for gaming", "success") if key == gaming and gaming else ""
        state += _badge("Best for privacy", "info") if key == privacy and privacy else ""
        state += _badge("Best for security", "warning") if key == security and security else ""
        tags = []
        if provider.get("privacy"):
            tags.append("no logs")
        if provider.get("security"):
            tags.append("malware/DNSSEC")
        tags.append("privacy" if provider.get("privacy") else "provider logging")
        actions = _link("Use", action="set", key=key, iface=chosen)
        if key.startswith("custom_"):
            actions += " " + _link("Remove", action="remove", key=key)
        cards.append(f"""    <div class="rounded-box border border-base-300 bg-base-100 p-3">
      <div class="flex flex-wrap items-center gap-2 mb-3">
        <strong class="text-sm grow">{_esc(provider['name'])}</strong>
        {state}
        {_badge('Latency ' + latency, 'ghost')}
      </div>
      <p class="text-xs text-base-content/60">{_esc(provider.get('note', ''))}</p>
      <div class="mt-1 flex flex-wrap items-center gap-2">
        <code class="text-xs">{_esc(provider['primary'])} / {_esc(provider.get('secondary') or '—')}</code>
        <span class="text-xs text-base-content/50">{_esc(', '.join(tags))}</span>
        {actions}
      </div>
    </div>""")
    provider_cards = "\n".join(cards) or (
        '<div class="rounded-box border border-base-300 bg-base-100 p-3">'
        'No providers configured.</div>'
    )

    platform_note = (
        "" if host.IS_WINDOWS else
        _notice(False, f"This plugin is Windows-only. The current host is {host.display_name()}; checks and DNS changes are disabled.")
    )
    admin_note = (
        "" if _is_admin() or not host.IS_WINDOWS else
        '<div class="alert alert-info mb-4"><span>Run as Administrator to change DNS servers with netsh.</span></div>'
    )
    interface_form = f"""      <form method="get" action="{DNS_PATH}" class="flex flex-wrap items-end gap-2">
        <input type="hidden" name="action" value="iface">
        <label class="form-control w-full max-w-xs">
          <span class="label-text text-xs">Network interface</span>
          <select name="iface" class="select select-sm select-bordered" onchange="this.form.submit()">{options}</select>
        </label>
        <button class="btn btn-sm" type="submit">Save interface</button>
      </form>"""
    add_form = f"""      <form method="get" action="{DNS_PATH}" class="flex flex-wrap items-end gap-2">
        <input type="hidden" name="action" value="add">
        <label class="form-control w-full max-w-xs"><span class="label-text text-xs">Name</span>
          <input class="input input-sm input-bordered" name="name" maxlength="40" placeholder="My DNS"></label>
        <label class="form-control w-full max-w-xs"><span class="label-text text-xs">Primary IPv4</span>
          <input class="input input-sm input-bordered" name="primary" placeholder="1.2.3.4"></label>
        <label class="form-control w-full max-w-xs"><span class="label-text text-xs">Secondary IPv4 (optional)</span>
          <input class="input input-sm input-bordered" name="secondary" placeholder="1.2.3.5"></label>
        <button class="btn btn-sm btn-primary" type="submit">Add server</button>
      </form>"""

    content = f"""    {notice}
    {platform_note}
    {admin_note}
    <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-xl font-semibold">Win11GamingToolkit · DNS Checker</h2>
        <p class="text-sm text-base-content/60">Measures real DNS lookup latency (UDP port 53) for each server and lets you apply the winner.</p>
      </div>
      <a class="btn btn-sm btn-primary" href="{DNS_PATH}?action=check">Run latency check</a>
    </div>

    <section class="card card-border bg-base-100">
      <div class="card-body gap-3">
        <h3 class="card-title text-base">Recommendations</h3>
        <div class="grid gap-2 sm:grid-cols-3">
          <div class="rounded-box bg-base-200 p-3"><span class="text-xs text-base-content/60">Best for gaming (lowest latency)</span><br>{label(gaming)}</div>
          <div class="rounded-box bg-base-200 p-3"><span class="text-xs text-base-content/60">Best for privacy (no logs)</span><br>{label(privacy)}</div>
          <div class="rounded-box bg-base-200 p-3"><span class="text-xs text-base-content/60">Best for security (filtering)</span><br>{label(security)}</div>
        </div>
        <p class="text-xs text-base-content/60">Last check: {_esc(settings.get('checked_at') or 'never')}. Run a check to populate recommendations.</p>
      </div>
    </section>

    <h3 class="mt-6 mb-2 text-lg font-semibold">DNS servers</h3>
    <div class="grid gap-2">
{provider_cards}
    </div>

    <section class="card card-border bg-base-100 mt-4">
      <div class="card-body gap-3">
        <h3 class="card-title text-base">Apply or restore</h3>
        <div class="rounded-box border border-base-300 bg-base-200/50 p-3 text-sm">
          <span class="text-xs text-base-content/60">Current DNS on <strong>{_esc(chosen or '—')}</strong></span><br>
          <code>{_esc(current_dns)}</code>
        </div>
        {interface_form}
        <div class="flex flex-wrap gap-2">
          {_link('Use best for gaming', action='set', key=gaming or 'cloudflare', iface=chosen, style='btn-sm btn-primary')}
          {_link('Use best for privacy', action='set', key=privacy or 'cloudflare', iface=chosen, style='btn-sm')}
          {_link('Use best for security', action='set', key=security or 'cloudflare', iface=chosen, style='btn-sm')}
          {_link('Restore default (automatic DNS)', action='restore', iface=chosen, style='btn-sm')}
        </div>
        <p class="text-xs text-base-content/60">Saving the interface stores it for the plugin. Changes are applied with netsh to that adapter only.</p>
      </div>
    </section>

    <section class="card card-border bg-base-100 mt-4">
      <div class="card-body gap-3">
        <h3 class="card-title text-base">Add a custom server</h3>
        {add_form}
        <p class="text-xs text-base-content/60">Custom servers are saved in dns_settings.json next to pages.py and included in later latency checks.</p>
      </div>
    </section>"""
    return {"{{DNS}}": content}
