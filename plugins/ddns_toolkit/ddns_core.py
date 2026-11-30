"""DDNS Toolkit logic: endpoint validation, IP detection and provider adapters.

Only the Python standard library is used. Every provider has a fixed HTTPS base
URL in this module; request values never choose a URL or a command. Credentials
may be stored per endpoint or supplied through environment variables using the
``${NAME}`` syntax (the plugin's own env map plus the panel process environment).
State lives in ``runtime/plugin_data/ddns_toolkit/`` so a marketplace update does
not erase endpoints or secrets.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import shutil
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = HERE.parent.parent
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else PLUGIN_ROOT / "runtime"
) / "plugin_data" / "ddns_toolkit"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
SETTINGS_FILE = DATA_DIR / "settings.json"

_LOCK = threading.RLock()
TIMEOUT = 12

INTERVALS: tuple[int, ...] = (
    60, 180, 300, 600, 900, 1800, 3600, 10800, 21600, 43200, 86400
)
PROVIDERS: dict[str, dict[str, Any]] = {
    "spaceship": {
        "label": "Spaceship",
        "credentials": ("api_key", "api_secret"),
        "hint": "Create an API key with the dnsrecords:write scope in the Spaceship API manager.",
    },
    "cloudflare": {
        "label": "Cloudflare",
        "credentials": ("token",),
        "hint": "Use a token with Zone:DNS Edit permission; the zone ID goes in the endpoint.",
    },
    "duckdns": {
        "label": "DuckDNS",
        "credentials": ("token",),
        "hint": "Use the token from duckdns.org; the domain must end in .duckdns.org.",
    },
    "noip": {
        "label": "No-IP",
        "credentials": ("username", "password"),
        "hint": "Use the No-IP account credentials (or ${ENV} references).",
    },
}

def format_interval(seconds: int) -> str:
    """Human label for a sync interval."""
    if seconds < 3600:
        return f"Every {seconds // 60} minute(s)"
    return f"Every {seconds // 3600} hour(s)"


DEFAULT_SETTINGS: dict[str, Any] = {
    "sync_interval": 300,
    "ip_detection": "auto",
    "env": {},
    "endpoints": [],
    "last_sync": "",
    "last_result": "n/a",
    "last_message": "",
}

DOMAIN_RE = re.compile(
    r"^(?=.{4,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
RECORD_RE = re.compile(
    r"^(?:@|\*|[A-Za-z0-9_*][A-Za-z0-9_*-]{0,62}"
    r"(?:\.[A-Za-z0-9_*][A-Za-z0-9_*-]{0,62})*)$"
)
ENV_RE = re.compile(r"^\$\{([A-Z][A-Z0-9_]{0,63})\}$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
ZONE_RE = re.compile(r"^[A-Fa-f0-9]{16,64}$")
ID_RE = re.compile(r"^[a-f0-9]{8,16}$")
DUCKDNS_RE = re.compile(r"^([A-Za-z0-9-]{1,63})\.duckdns\.org$", re.IGNORECASE)


# --- settings --------------------------------------------------------------------

def _migrate_legacy() -> None:
    """Older versions kept settings.json inside the plugin folder."""
    legacy = HERE / "settings.json"
    if legacy.is_file() and not SETTINGS_FILE.is_file():
        try:
            shutil.copy2(legacy, SETTINGS_FILE)
        except OSError:
            pass


_migrate_legacy()


def load_settings() -> dict[str, Any]:
    data = json.loads(json.dumps(DEFAULT_SETTINGS))
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict):
        for key, default in DEFAULT_SETTINGS.items():
            value = raw.get(key, default)
            if key in ("env",) and not isinstance(value, dict):
                continue
            if key == "endpoints" and not isinstance(value, list):
                continue
            data[key] = value
    data["env"] = {
        str(k): str(v) for k, v in (data.get("env") or {}).items()
        if ENV_NAME_RE.match(str(k))
    }
    data["endpoints"] = [
        item for item in (data.get("endpoints") or []) if isinstance(item, dict)
    ]
    try:
        data["sync_interval"] = int(data.get("sync_interval") or 300)
    except (TypeError, ValueError):
        data["sync_interval"] = 300
    if data["sync_interval"] not in INTERVALS:
        data["sync_interval"] = 300
    return data


def save_settings(data: dict[str, Any]) -> None:
    clean = {key: data.get(key, default) for key, default in DEFAULT_SETTINGS.items()}
    temp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".tmp")
    with _LOCK:
        temp.write_text(json.dumps(clean, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temp.replace(SETTINGS_FILE)


def resolve_secret(value: Any, settings: dict[str, Any] | None = None) -> str:
    """Expand ``${NAME}`` from the plugin env map, then the process environment."""
    text = str(value or "").strip()
    match = ENV_RE.match(text)
    if not match:
        return text
    name = match.group(1)
    env = (settings or {}).get("env") or {}
    return str(env.get(name) or os.environ.get(name) or "")


def mask_secret(value: Any) -> str:
    text = resolve_secret(value)
    if not text:
        return ""
    return "********" + (text[-4:] if len(text) > 4 else "")


def resolve_ttl(endpoint: dict[str, Any], settings: dict[str, Any] | None = None) -> int:
    """Resolve an endpoint's TTL (number or ``${ENV_NAME}``) to a valid integer."""
    text = resolve_secret(endpoint.get("ttl", 3600), settings)
    try:
        ttl = int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"TTL variable {endpoint.get('ttl')!r} resolved to {text!r}, not a number."
        ) from exc
    if not 60 <= ttl <= 86400:
        raise ValueError(f"TTL {ttl} is outside 60-86400 seconds.")
    return ttl


def validate_endpoint(raw: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize and validate one endpoint; raises ValueError on bad input."""
    name = str(raw.get("name") or "").strip()
    if not 1 <= len(name) <= 60:
        raise ValueError("Endpoint name must be 1-60 characters.")
    provider = str(raw.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError("Choose a known DNS provider.")
    domain = str(raw.get("domain") or "").strip().rstrip(".").lower()
    if not DOMAIN_RE.match(domain):
        raise ValueError("Domain must be a valid fully qualified domain name.")
    record = str(raw.get("record") or "@").strip()
    if not RECORD_RE.match(record):
        raise ValueError("Record name may contain letters, digits, '-', '_' and '*'.")
    record_type = str(raw.get("type") or "A").strip().upper()
    if record_type not in ("A", "AAAA"):
        raise ValueError("Record type must be A or AAAA.")
    ttl = str(raw.get("ttl") or "3600").strip()
    if ENV_RE.match(ttl):
        pass  # Stored as a variable; resolved against the endpoint env map at sync.
    else:
        try:
            ttl = int(ttl)
        except (TypeError, ValueError) as exc:
            raise ValueError("TTL must be a number or a ${ENV_NAME} variable.") from exc
        if not 60 <= ttl <= 86400:
            raise ValueError("TTL must be between 60 and 86400 seconds.")
    zone_id = str(raw.get("zone_id") or "").strip()
    if provider == "cloudflare" and not ZONE_RE.match(zone_id):
        raise ValueError("Cloudflare needs a hexadecimal zone ID (16-64 characters).")
    if provider == "duckdns" and not DUCKDNS_RE.match(domain):
        raise ValueError("DuckDNS domains must end in .duckdns.org.")
    raw_credentials = raw.get("credentials")
    if not isinstance(raw_credentials, dict):
        raw_credentials = {}
    credentials: dict[str, str] = {}
    for field in PROVIDERS[provider]["credentials"]:
        credentials[field] = str(raw_credentials.get(field) or "").strip()[:512]
    ip = str(raw.get("ip") or "").strip()[:200]
    if ip:
        resolved = resolve_secret(ip)
        if resolved and not _valid_ip(resolved, record_type):
            raise ValueError("Fixed IP must be a valid address for the record type (or ${ENV}).")
    identifier = str(existing.get("id") or "").strip() if existing else ""
    if identifier and not ID_RE.match(identifier):
        identifier = ""
    return {
        "id": identifier or uuid.uuid4().hex[:12],
        "name": name,
        "provider": provider,
        "domain": domain,
        "record": record,
        "type": record_type,
        "ttl": ttl,
        "enabled": bool(raw.get("enabled", True)),
        "ip": ip,
        "zone_id": zone_id,
        "credentials": credentials,
        "last_ip": str((existing or {}).get("last_ip") or ""),
        "last_sync": str((existing or {}).get("last_sync") or ""),
        "last_result": str((existing or {}).get("last_result") or "n/a"),
    }


def find_endpoint(settings: dict[str, Any], identifier: str) -> dict[str, Any] | None:
    return next(
        (item for item in settings.get("endpoints", []) if item.get("id") == identifier),
        None,
    )


# --- IP detection and HTTP -------------------------------------------------------

def _valid_ip(text: str, record_type: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return (address.version == 4 if record_type == "A" else address.version == 6)


def _request(
    url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
    body: Any = None,
) -> str:
    data = None
    final_headers = {"Accept": "*/*", **(headers or {})}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        final_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=final_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.read(131072).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read(512).decode("utf-8", "replace").replace("\n", " ")[:200]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"Network error: {reason}") from exc


def current_ip(record_type: str, settings: dict[str, Any], endpoint: dict[str, Any]) -> str:
    """Explicit endpoint IP, env override, or a fixed public-IP service."""
    preferred = resolve_secret(endpoint.get("ip"), settings)
    if preferred:
        if _valid_ip(preferred, record_type):
            return preferred
        raise ValueError(f"Configured IP is not a valid IPv{'4' if record_type == 'A' else '6'} address.")
    env_key = "DDNS_IPV4" if record_type == "A" else "DDNS_IPV6"
    forced = resolve_secret("${" + env_key + "}", settings)
    if forced:
        if _valid_ip(forced, record_type):
            return forced
        raise ValueError(f"{env_key} is not a valid IPv{'4' if record_type == 'A' else '6'} address.")
    if settings.get("ip_detection") == "env":
        raise RuntimeError(
            f"{env_key} is not set (the configured IP source is environment variables)."
        )
    url = "https://api.ipify.org" if record_type == "A" else "https://api64.ipify.org"
    detected = _request(url).strip()
    if not _valid_ip(detected, record_type):
        raise RuntimeError(f"Public IP service returned an invalid address for {record_type}.")
    return detected


def full_name(endpoint: dict[str, Any]) -> str:
    record = str(endpoint.get("record") or "@")
    return str(endpoint["domain"]) if record == "@" else f"{record}.{endpoint['domain']}"


# --- provider adapters -----------------------------------------------------------

def _spaceship(endpoint: dict[str, Any], ip: str, settings: dict[str, Any]) -> str:
    credentials = endpoint.get("credentials") or {}
    api_key = resolve_secret(credentials.get("api_key"), settings)
    api_secret = resolve_secret(credentials.get("api_secret"), settings)
    if not api_key or not api_secret:
        raise RuntimeError("Spaceship API key and secret are not set.")
    base = "https://spaceship.dev/api/v1/dns/records/" + urllib.parse.quote(str(endpoint["domain"]), safe="")
    headers = {"X-API-Key": api_key, "X-API-Secret": api_secret}
    try:
        listing = json.loads(_request(base + "?take=100&skip=0", headers=headers))
        for record in listing.get("items") or []:
            if (str(record.get("name") or "").lower() == str(endpoint["record"]).lower()
                    and str(record.get("type") or "").upper() == endpoint["type"]
                    and str(record.get("address") or "") == ip):
                return "unchanged"
    except (RuntimeError, ValueError, TypeError):
        pass  # a failed lookup must not block the upsert
    item = {
        "type": endpoint["type"],
        "name": endpoint["record"],
        "address": ip,
        "ttl": resolve_ttl(endpoint, settings),
    }
    _request(base, method="PUT", headers=headers, body={"force": True, "items": [item]})
    return "updated"


def _cloudflare(endpoint: dict[str, Any], ip: str, settings: dict[str, Any]) -> str:
    token = resolve_secret((endpoint.get("credentials") or {}).get("token"), settings)
    if not token:
        raise RuntimeError("Cloudflare API token is not set.")
    zone = urllib.parse.quote(str(endpoint.get("zone_id") or ""), safe="")
    base = f"https://api.cloudflare.com/client/v4/zones/{zone}/dns_records"
    headers = {"Authorization": f"Bearer {token}"}
    name = full_name(endpoint)
    query = urllib.parse.urlencode({
        "name": name, "type": endpoint["type"], "per_page": "1"
    })
    try:
        listing = json.loads(_request(base + "?" + query, headers=headers))
        existing = listing.get("result") or []
    except (RuntimeError, ValueError, TypeError):
        existing = []
    payload = {
        "type": endpoint["type"],
        "name": name,
        "content": ip,
        "ttl": resolve_ttl(endpoint, settings),
        "proxied": False,
    }
    if existing:
        record_id = urllib.parse.quote(str(existing[0].get("id") or ""), safe="")
        if str(existing[0].get("content") or "") == ip:
            return "unchanged"
        _request(f"{base}/{record_id}", method="PUT", headers=headers, body=payload)
    else:
        _request(base, method="POST", headers=headers, body=payload)
    return "updated"


def _duckdns(endpoint: dict[str, Any], ip: str, settings: dict[str, Any]) -> str:
    token = resolve_secret((endpoint.get("credentials") or {}).get("token"), settings)
    if not token:
        raise RuntimeError("DuckDNS token is not set.")
    match = DUCKDNS_RE.match(str(endpoint["domain"]))
    if match is None:
        raise RuntimeError("Invalid DuckDNS domain.")
    query = urllib.parse.urlencode({
        "domains": match.group(1), "token": token, "ip": ip
    })
    response = _request("https://www.duckdns.org/update?" + query).strip().splitlines()
    if not response or response[0].strip().lower() != "ok":
        raise RuntimeError("DuckDNS rejected the update.")
    return "updated"


def _noip(endpoint: dict[str, Any], ip: str, settings: dict[str, Any]) -> str:
    credentials = endpoint.get("credentials") or {}
    username = resolve_secret(credentials.get("username"), settings)
    password = resolve_secret(credentials.get("password"), settings)
    if not username or not password:
        raise RuntimeError("No-IP username and password are not set.")
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    query = urllib.parse.urlencode({"hostname": full_name(endpoint), "myip": ip})
    response = _request(
        "https://dynupdate.no-ip.com/nic/update?" + query,
        headers={"Authorization": "Basic " + token, "User-Agent": "ZerrKit-DDNS-Toolkit/1.0"},
    ).strip().splitlines()
    first = response[0].strip().lower() if response else ""
    if first.startswith(("good", "nochg")):
        return "unchanged" if first.startswith("nochg") else "updated"
    raise RuntimeError(f"No-IP rejected the update ({first or 'empty response'}).")


ADAPTERS = {
    "spaceship": _spaceship,
    "cloudflare": _cloudflare,
    "duckdns": _duckdns,
    "noip": _noip,
}


# --- sync ------------------------------------------------------------------------

def sync_endpoint(
    endpoint: dict[str, Any], settings: dict[str, Any]
) -> tuple[str, str]:
    """Sync one endpoint. Returns ``(outcome, ip)``; raises on failure."""
    provider = str(endpoint.get("provider") or "")
    adapter = ADAPTERS.get(provider)
    if adapter is None:
        raise RuntimeError(f"Unknown provider '{provider}'.")
    ip = current_ip(str(endpoint.get("type") or "A"), settings, endpoint)
    outcome = adapter(endpoint, ip, settings)
    return outcome, ip


def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sync_endpoints(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Sync every enabled endpoint and persist the results."""
    data = settings if settings is not None else load_settings()
    lines: list[str] = []
    updated = unchanged = failed = skipped = 0
    for endpoint in data.get("endpoints", []):
        name = str(endpoint.get("name") or endpoint.get("id") or "endpoint")
        if not endpoint.get("enabled", True):
            lines.append(f"{name}: skipped (disabled)")
            skipped += 1
            continue
        try:
            outcome, ip = sync_endpoint(endpoint, data)
            if outcome == "unchanged":
                unchanged += 1
            else:
                updated += 1
            endpoint["last_ip"] = ip
            endpoint["last_sync"] = _stamp()
            endpoint["last_result"] = "success"
            lines.append(f"{name}: {outcome} {ip}")
        except Exception as exc:
            failed += 1
            endpoint["last_result"] = "failed"
            lines.append(f"{name}: FAILED {type(exc).__name__}: {exc}")
    message = (
        f"{updated} updated, {unchanged} unchanged, {failed} failed"
        + (f", {skipped} skipped" if skipped else "")
    )
    data["last_sync"] = _stamp()
    data["last_result"] = "failed" if failed else "success"
    data["last_message"] = message
    save_settings(data)
    return {
        "ok": failed == 0,
        "message": message,
        "lines": lines or ["No enabled endpoints configured."],
        "updated": updated,
        "unchanged": unchanged,
        "failed": failed,
    }


def sync_one(identifier: str) -> dict[str, Any]:
    """Test a single endpoint by ID."""
    settings = load_settings()
    endpoint = find_endpoint(settings, identifier)
    if endpoint is None:
        return {"ok": False, "message": "Endpoint not found.", "lines": []}
    try:
        outcome, ip = sync_endpoint(endpoint, settings)
        endpoint["last_ip"] = ip
        endpoint["last_sync"] = _stamp()
        endpoint["last_result"] = "success"
        save_settings(settings)
        return {
            "ok": True,
            "message": f"{endpoint['name']}: {outcome} {ip}",
            "lines": [f"{endpoint['name']}: {outcome} {ip}"],
        }
    except Exception as exc:
        endpoint["last_result"] = "failed"
        save_settings(settings)
        message = f"{endpoint['name']}: FAILED {type(exc).__name__}: {exc}"
        return {"ok": False, "message": message, "lines": [message]}


def status() -> dict[str, Any]:
    """Small snapshot used by the homepage widget and JSON status endpoint."""
    settings = load_settings()
    endpoints = settings.get("endpoints", [])
    return {
        "ok": True,
        "total": len(endpoints),
        "enabled": sum(1 for item in endpoints if item.get("enabled", True)),
        "last_sync": str(settings.get("last_sync") or ""),
        "last_result": str(settings.get("last_result") or "n/a"),
        "last_message": str(settings.get("last_message") or ""),
        "sync_interval": int(settings.get("sync_interval") or 300),
    }
