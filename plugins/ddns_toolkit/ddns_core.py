"""DDNS Toolkit logic: endpoint validation, IP detection and provider adapters.

Only the Python standard library is used. Every provider has a fixed HTTPS base
URL in this module; request values never choose a URL or a command. Endpoints
store only a full hostname, an address and a TTL. The provider, its credentials
and the Cloudflare zone ID come from the plugin's env map (or the panel process
environment); ``${NAME}`` references are resolved there. Older per-endpoint
provider/credential data is migrated into the env map on load. State lives in
``runtime/plugin_data/ddns_toolkit/`` so a marketplace update does not erase
endpoints or secrets.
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
        "hint": "Use a token with Zone:DNS Edit permission.",
    },
    "duckdns": {
        "label": "DuckDNS",
        "credentials": ("token",),
        "hint": "Use the token from duckdns.org; the hostname must end in .duckdns.org.",
    },
    "noip": {
        "label": "No-IP",
        "credentials": ("username", "password"),
        "hint": "Use the No-IP account credentials.",
    },
}

# Provider and secret values are read from the plugin env map (or process env).
PROVIDER_ENV_KEY = "DDNS_PROVIDER"
ZONE_ENV_KEY = "CLOUDFLARE_ZONE_ID"
ZONE_ENV_ALIASES = ("CLOUDFLARE_ZONE_ID", "LIBDNS_CLOUDFLARE_ZONE_ID")
PROVIDER_ENV_NAMES: dict[str, dict[str, str]] = {
    "spaceship": {"api_key": "SPACESHIP_API_KEY", "api_secret": "SPACESHIP_API_SECRET"},
    "cloudflare": {"token": "CLOUDFLARE_TOKEN"},
    "duckdns": {"token": "DUCKDNS_TOKEN"},
    "noip": {"username": "NOIP_USERNAME", "password": "NOIP_PASSWORD"},
}
# Older installs used libdns-style names; accept them as aliases so an existing
# setup keeps syncing without renaming variables.
PROVIDER_ENV_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "spaceship": {
        "api_key": ("SPACESHIP_API_KEY", "LIBDNS_SPACESHIP_APIKEY"),
        "api_secret": ("SPACESHIP_API_SECRET", "LIBDNS_SPACESHIP_APISECRET"),
    },
    "cloudflare": {"token": ("CLOUDFLARE_TOKEN", "LIBDNS_CLOUDFLARE_TOKEN")},
    "duckdns": {"token": ("DUCKDNS_TOKEN", "LIBDNS_DUCKDNS_TOKEN")},
    "noip": {
        "username": ("NOIP_USERNAME", "LIBDNS_NOIP_USERNAME"),
        "password": ("NOIP_PASSWORD", "LIBDNS_NOIP_PASSWORD"),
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


def _legacy_full_name(endpoint: dict[str, Any]) -> str:
    record = str(endpoint.get("record") or "@")
    domain = str(endpoint.get("domain") or "")
    return domain if record == "@" else f"{record}.{domain}"


def _default_provider(data: dict[str, Any]) -> str:
    """Pick a configured provider for endpoints that have no explicit choice."""
    for name in PROVIDERS:
        if provider_configured(name, data):
            return name
    return next(iter(PROVIDERS))


def _migrate_endpoints(data: dict[str, Any]) -> None:
    """Fold old provider/credential fields into env and keep three endpoint fields.

    The simplified endpoint stores ``domain`` (full hostname), ``address``
    (IP or ``${ENV}``, blank = auto-detect), ``ttl`` and an explicit ``provider``.
    Old secrets move into the env map; endpoints without a choice get the first
    configured provider so the global DDNS_PROVIDER fallback is no longer needed.
    """
    env = data.setdefault("env", {})
    if not isinstance(env, dict):
        env = data["env"] = {}
    migrated: list[dict[str, Any]] = []
    for item in data.get("endpoints", []):
        if not isinstance(item, dict):
            continue
        if "address" in item:
            if not item.get("provider") or item.get("provider") not in PROVIDERS:
                item["provider"] = _default_provider(data)
            migrated.append(item)
            continue
        provider = str(item.get("provider") or "").strip().lower()
        credentials = item.get("credentials") or {}
        if isinstance(credentials, dict):
            for field, env_name in PROVIDER_ENV_NAMES.get(provider, {}).items():
                value = str(credentials.get(field) or "")
                if value and env_name not in env:
                    env[env_name] = value
        zone_id = str(item.get("zone_id") or "")
        if provider == "cloudflare" and zone_id and ZONE_ENV_KEY not in env:
            env[ZONE_ENV_KEY] = zone_id
        migrated.append({
            "id": str(item.get("id") or uuid.uuid4().hex[:12]),
            "provider": provider if provider in PROVIDERS else _default_provider(data),
            "domain": _legacy_full_name(item),
            "address": str(item.get("ip") or "")[:200],
            "ttl": item.get("ttl", 3600),
            "enabled": bool(item.get("enabled", True)),
            "last_ip": str(item.get("last_ip") or ""),
            "last_sync": str(item.get("last_sync") or ""),
            "last_result": str(item.get("last_result") or "n/a"),
        })
    data["endpoints"] = migrated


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
    _migrate_endpoints(data)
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


def _env_value(name: str, settings: dict[str, Any] | None = None) -> str:
    """Read one variable from the plugin env map, then the process env."""
    return resolve_secret("${" + name + "}", settings)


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


def address_type(address: Any, settings: dict[str, Any] | None = None) -> str:
    """Infer A/AAAA from an explicit address; a blank address means A auto mode."""
    resolved = resolve_secret(address, settings)
    if not resolved:
        return "A"
    try:
        version = ipaddress.ip_address(resolved).version
    except ValueError as exc:
        raise ValueError(
            "Address must be an IPv4/IPv6 address or a ${ENV_NAME} variable."
        ) from exc
    return "A" if version == 4 else "AAAA"


def resolve_provider(
    settings: dict[str, Any] | None = None,
    endpoint: dict[str, Any] | None = None,
) -> str:
    """Read the resolver chosen on the endpoint; there is no global fallback."""
    chosen = str((endpoint or {}).get("provider") or "").strip().lower()
    if not chosen:
        raise RuntimeError("Choose a DNS resolver on this endpoint.")
    if chosen not in PROVIDERS:
        raise RuntimeError(f"Unknown provider '{chosen}' on this endpoint.")
    return chosen


def provider_credentials(
    provider: str, settings: dict[str, Any] | None = None
) -> dict[str, str]:
    """Read credentials from conventional names or their legacy aliases."""
    return {
        field: next(
            (_env_value(alias, settings) for alias in aliases if _env_value(alias, settings)),
            "",
        )
        for field, aliases in PROVIDER_ENV_ALIASES[provider].items()
    }


def zone_id(settings: dict[str, Any] | None = None) -> str:
    return next(
        (_env_value(alias, settings) for alias in ZONE_ENV_ALIASES if _env_value(alias, settings)),
        "",
    )


def provider_configured(provider: str, settings: dict[str, Any] | None = None) -> bool:
    """True when all credentials (and Cloudflare's zone ID) are available."""
    if provider not in PROVIDERS:
        return False
    if not all(provider_credentials(provider, settings).values()):
        return False
    return provider != "cloudflare" or bool(zone_id(settings))


def test_provider(provider: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read-only credential check; never changes a DNS record.

    Spaceship and Cloudflare have list endpoints that authenticate the token.
    DuckDNS and No-IP expose no read-only auth endpoint, so those only confirm
    that the required variables are present.
    """
    if provider not in PROVIDERS:
        return {"ok": False, "message": "Unknown provider."}
    if not provider_configured(provider, settings):
        return {"ok": False, "message": "Required variables are not set."}
    credentials = provider_credentials(provider, settings)
    try:
        if provider == "spaceship":
            _request(
                "https://spaceship.dev/api/v1/dns/records/example.com?take=1&skip=0",
                headers={
                    "X-API-Key": credentials["api_key"],
                    "X-API-Secret": credentials["api_secret"],
                },
            )
        elif provider == "cloudflare":
            zone = urllib.parse.quote(zone_id(settings), safe="")
            raw = _request(
                f"https://api.cloudflare.com/client/v4/zones/{zone}/dns_records?per_page=1",
                headers={"Authorization": "Bearer " + credentials["token"]},
            )
            parsed = json.loads(raw)
            if not isinstance(parsed, dict) or not parsed.get("success"):
                return {"ok": False, "message": "Cloudflare rejected the request."}
        elif provider == "duckdns":
            return {
                "ok": True,
                "message": "Token is set (DuckDNS has no read-only test endpoint).",
            }
        else:
            return {
                "ok": True,
                "message": "Credentials are set (No-IP has no read-only test endpoint).",
            }
    except RuntimeError as exc:
        message = str(exc)
        if message.startswith(("HTTP 401", "HTTP 403")):
            return {"ok": False, "message": "Credentials were rejected."}
        if message.startswith("HTTP 404"):
            # Authenticated request for a domain the account does not own.
            return {"ok": True, "message": "Credentials accepted."}
        return {"ok": False, "message": message[:300]}
    except (ValueError, TypeError):
        return {"ok": False, "message": "Provider returned an unexpected response."}
    return {"ok": True, "message": f"{PROVIDERS[provider]['label']} credentials accepted."}


def split_hostname(host: Any, provider: str) -> tuple[str, str]:
    """Return ``(record, domain)`` for an adapter from a full hostname."""
    text = str(host or "").strip().rstrip(".").lower()
    if provider == "duckdns":
        return "@", text
    parts = text.split(".")
    if len(parts) < 2:
        raise ValueError("Domain must be a fully qualified hostname.")
    if len(parts) == 2:
        return "@", text
    return parts[0], ".".join(parts[1:])


def validate_endpoint(
    raw: dict[str, Any], existing: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Normalize and validate the three endpoint fields; raises on bad input."""
    provider = str(raw.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError("Choose a DNS resolver for this endpoint.")
    host = str(raw.get("domain") or "").strip().rstrip(".").lower()
    if not DOMAIN_RE.match(host):
        raise ValueError(
            "Domain must be a fully qualified hostname (e.g. home.example.com)."
        )
    address = str(raw.get("address") or "").strip()[:200]
    if address and not ENV_RE.match(address):
        try:
            ipaddress.ip_address(address)
        except ValueError as exc:
            raise ValueError(
                "Address must be an IPv4/IPv6 address or a ${ENV_NAME} variable."
            ) from exc
    ttl = str(raw.get("ttl") or "3600").strip()
    if ENV_RE.match(ttl):
        pass  # Resolved against the env map at sync time.
    else:
        try:
            ttl = int(ttl)
        except (TypeError, ValueError) as exc:
            raise ValueError("TTL must be a number or a ${ENV_NAME} variable.") from exc
        if not 60 <= ttl <= 86400:
            raise ValueError("TTL must be between 60 and 86400 seconds.")
    identifier = str((existing or {}).get("id") or "").strip()
    if identifier and not ID_RE.match(identifier):
        identifier = ""
    return {
        "id": identifier or uuid.uuid4().hex[:12],
        "provider": provider,
        "domain": host,
        "address": address,
        "ttl": ttl,
        "enabled": bool(raw.get("enabled", True)),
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
    """Full DNS name, including the record prefix."""
    if endpoint.get("full_host"):
        return str(endpoint["full_host"])
    if "address" in endpoint or "record" not in endpoint:
        return str(endpoint["domain"])
    return _legacy_full_name(endpoint)


# --- provider adapters -----------------------------------------------------------

def _spaceship(endpoint: dict[str, Any], ip: str, settings: dict[str, Any]) -> str:
    credentials = endpoint.get("credentials") or {}
    api_key = resolve_secret(credentials.get("api_key"), settings)
    api_secret = resolve_secret(credentials.get("api_secret"), settings)
    if not api_key or not api_secret:
        raise RuntimeError("Spaceship API key and secret are not set.")
    base = "https://spaceship.dev/api/v1/dns/records/" + urllib.parse.quote(str(endpoint["domain"]), safe="")
    headers = {"X-API-Key": api_key, "X-API-Secret": api_secret}
    name = str(endpoint["record"])
    record_type = str(endpoint["type"]).upper()
    try:
        listing = json.loads(_request(base + "?take=100&skip=0", headers=headers))
    except (RuntimeError, ValueError, TypeError):
        listing = {}  # a failed lookup must not block the upsert
    matched = [
        record for record in listing.get("items") or []
        if (str(record.get("name") or "").lower() == name.lower()
            and str(record.get("type") or "").upper() == record_type)
    ]
    # Spaceship's PUT appends when the same name and type already hold a
    # different address: the zone then answers with a live and a dead address,
    # and clients pick between them at random. Delete the stale copies first, so
    # a sync after an IP change replaces the record instead of adding a second.
    stale = [
        {"type": record_type, "name": name, "address": str(record.get("address") or "")}
        for record in matched
        if str(record.get("address") or "") != ip
    ]
    if stale:
        _request(base, method="DELETE", headers=headers, body=stale)
    if len(stale) < len(matched):
        return "updated" if stale else "unchanged"
    item = {
        "type": record_type,
        "name": name,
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
    """Sync one endpoint. Returns ``(outcome, ip)``; raises on failure.

    Provider, credentials and zone ID are resolved from the env map once per
    run; the endpoint itself only carries domain, address and TTL.
    """
    provider = resolve_provider(settings, endpoint)
    adapter = ADAPTERS[provider]
    record_type = address_type(endpoint.get("address"), settings)
    record, domain = split_hostname(endpoint.get("domain"), provider)
    effective = dict(endpoint)
    effective.update({
        "provider": provider,
        "full_host": str(endpoint.get("domain") or ""),
        "domain": domain,
        "record": record,
        "type": record_type,
        "ip": str(endpoint.get("address") or ""),
        "zone_id": zone_id(settings) if provider == "cloudflare" else "",
        "credentials": provider_credentials(provider, settings),
    })
    ip = current_ip(record_type, settings, effective)
    outcome = adapter(effective, ip, settings)
    return outcome, ip


def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sync_endpoints(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Sync every enabled endpoint and persist the results."""
    data = settings if settings is not None else load_settings()
    lines: list[str] = []
    updated = unchanged = failed = skipped = 0
    for endpoint in data.get("endpoints", []):
        name = str(endpoint.get("domain") or endpoint.get("id") or "endpoint")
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
    name = str(endpoint.get("domain") or endpoint.get("id") or "endpoint")
    try:
        outcome, ip = sync_endpoint(endpoint, settings)
        endpoint["last_ip"] = ip
        endpoint["last_sync"] = _stamp()
        endpoint["last_result"] = "success"
        save_settings(settings)
        return {
            "ok": True,
            "message": f"{name}: {outcome} {ip}",
            "lines": [f"{name}: {outcome} {ip}"],
        }
    except Exception as exc:
        endpoint["last_result"] = "failed"
        save_settings(settings)
        message = f"{name}: FAILED {type(exc).__name__}: {exc}"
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
