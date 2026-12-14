"""Shared state, validation and Compose generation for Reverse Proxy Toolkit.

Only Caddy and HAProxy are implemented; Nginx and Traefik are intentionally
absent and will be added separately. All Docker interaction uses fixed argv
lists through ``subprocess.run`` with ``shell=False``. Proxy keys come from the
``PROXIES`` registry, never from user input, and every other value is validated
before it reaches a command, a Compose file or a state file. Generated Compose
files carry a marker that keeps them out of Docker Toolkit's Compose page.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path, PurePosixPath
from typing import Any

HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = HERE.parent.parent  # zerrkit_plugins/ for an installed plugin
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else PLUGIN_ROOT / "runtime"
) / "plugin_data" / "reverse_proxy_toolkit"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
# State lives outside the plugin folder: marketplace updates delete and replace
# that folder, while runtime data must survive them.
STATE_FILE = DATA_DIR / "state.json"
PROJECTS = DATA_DIR / "projects"
MANAGED_MARKER = "zerrkit.managed_by: reverse_proxy_toolkit"
# ACME accounts, certificates and the reverse proxy's own config must not live
# inside the plugin folder: a marketplace update deletes and replaces it, which
# used to take the certificate store with it.
DEFAULT_DATA_ROOT = DATA_DIR / "proxy_data"


def _migrate_legacy_data() -> None:
    """Move state/projects written by older versions out of the plugin folder."""
    legacy_state = HERE / "state.json"
    if legacy_state.is_file() and not STATE_FILE.is_file():
        try:
            shutil.copy2(legacy_state, STATE_FILE)
            legacy_state.unlink()
        except OSError:
            pass
    legacy_projects = HERE / "projects"
    if legacy_projects.is_dir() and not PROJECTS.exists():
        try:
            shutil.move(str(legacy_projects), str(PROJECTS))
        except OSError:
            pass


def _merge_tree(source: Path, target: Path) -> None:
    """Copy files from source into target, never replacing existing ones."""
    for item in source.rglob("*"):
        if not item.is_file():
            continue
        destination = target / item.relative_to(source)
        if destination.exists():
            continue
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)
        except OSError:
            continue


def _migrate_data_root() -> None:
    """Move a ``data_root`` stored inside the plugin folder to the runtime dir.

    Older releases defaulted to ``<plugin>/data``. A marketplace update replaces
    that folder, so the ACME account, certificates and Caddy's stored config were
    lost on every update. Existing files are carried over once; anything already
    in the new location wins.
    """
    if not STATE_FILE.is_file():
        return
    try:
        stored = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    glob = stored.get("global") if isinstance(stored, dict) else None
    if not isinstance(glob, dict):
        return
    raw = str(glob.get("data_root") or "").strip()
    if not raw:
        return
    root = Path(raw).expanduser()
    if root == DEFAULT_DATA_ROOT:
        return
    try:
        root.resolve().relative_to(HERE.resolve())
    except (ValueError, OSError):
        return  # already outside the plugin folder: leave it alone
    if root.is_dir():
        _merge_tree(root, DEFAULT_DATA_ROOT)
    glob["data_root"] = str(DEFAULT_DATA_ROOT)
    try:
        STATE_FILE.write_text(
            json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    except OSError:
        pass


_migrate_legacy_data()
_migrate_data_root()


def legacy_files(proxy: str | None = None) -> list[dict[str, str]]:
    """Config/project files left in the plugin folder by an older version.

    With ``proxy`` set, only that proxy's project files plus the shared
    ``state.json`` are returned, so the HAProxy page shows HAProxy files and
    the Caddy page shows Caddy files.
    """
    candidates = [HERE / "state.json"]
    old_projects = HERE / "projects"
    if old_projects.is_dir():
        candidates.extend(
            path for path in sorted(old_projects.rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts
        )
    if proxy in PROXIES:
        prefix = f"projects/{proxy}/"
        candidates = [
            path for path in candidates
            if path.name == "state.json"
            or path.relative_to(HERE).as_posix().startswith(prefix)
        ]
    found: list[dict[str, str]] = []
    for path in candidates:
        if not path.is_file():
            continue
        try:
            modified = datetime.fromtimestamp(path.stat().st_mtime).strftime(
                "%Y-%m-%d %H:%M"
            )
        except OSError:
            modified = "—"
        found.append({
            "path": path.relative_to(HERE).as_posix(),
            "name": path.name,
            "size": str(path.stat().st_size),
            "modified": modified,
        })
    return found


def import_legacy_files(proxy: str | None = None) -> tuple[int, list[str]]:
    """Copy legacy config/project files into the persistent data root."""
    copied: list[str] = []
    for item in legacy_files(proxy):
        source = HERE / item["path"]
        target = DATA_DIR / item["path"]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied.append(item["path"])
        except OSError:
            continue
    return len(copied), copied


_LOCK = threading.RLock()

# Fixed registry of the two implemented proxies. Request values can only select
# one of these keys.
PROXIES: dict[str, dict[str, Any]] = {
    "caddy": {
        "name": "Caddy",
        "image": "caddy:2",
        "config_file": "Caddyfile",
        "container_path": "/etc/caddy/Caddyfile",
        "extra_path": "/etc/caddy/extra",
        "ports": ["80:80", "443:443"],
        "data_path": "/data",
    },
    "haproxy": {
        "name": "HAProxy",
        "image": "haproxy:3.0-alpine",
        "config_file": "haproxy.cfg",
        "container_path": "/usr/local/etc/haproxy/haproxy.cfg",
        "extra_path": "/usr/local/etc/haproxy/extra",
        "ports": ["80:80", "443:443"],
        "data_path": "",
    },
}

_NETWORK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}(?::[A-Za-z0-9._-]{1,64})?$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_VALUE_RE = re.compile(r"^[^\r\n]{0,500}$")
# Go module path, optionally pinned with @version, as accepted by xcaddy --with.
_PLUGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+~=-]{0,199}$")
_PORT_RE = re.compile(r"^(\d{1,5}):(\d{1,5})(?:/(tcp|udp))?$")
_REL_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_MAX_FILE_BYTES = 200_000


def _defaults() -> dict[str, Any]:
    proxies: dict[str, Any] = {}
    for key, meta in PROXIES.items():
        proxies[key] = {
            "enabled": False,
            "image": meta["image"],
            "bind_ip": "0.0.0.0",   # published port address: all interfaces
            "plugins": [],          # Caddy xcaddy --with module paths
            "env": {},
            "config": "",
            "ports": list(meta["ports"]),
            "files": {},            # extra project files: relative path -> text
        }
    return {
        "global": {
            "network": "proxy",
            "email": "",
            "data_root": str(DEFAULT_DATA_ROOT),
            "auto_deploy": False,
            "deploy_node": "local",
        },
        "proxies": proxies,
    }


# --- state ---------------------------------------------------------------------

def state() -> dict[str, Any]:
    with _LOCK:
        data = _defaults()
        try:
            if STATE_FILE.is_file():
                stored = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(stored, dict):
                    if isinstance(stored.get("global"), dict):
                        data["global"].update(stored["global"])
                    if isinstance(stored.get("proxies"), dict):
                        for key, value in stored["proxies"].items():
                            if key in data["proxies"] and isinstance(value, dict):
                                # Only copy fields the current schema still has;
                                # old endpoints/upstream/network values are ignored.
                                for field in data["proxies"][key]:
                                    if field in value:
                                        data["proxies"][key][field] = value[field]
        except (OSError, ValueError):
            pass
        data["global"]["data_root"] = str(
            Path(str(data["global"]["data_root"])).expanduser()
        )
        # Normalise older state files from previous schema versions.
        for config in data["proxies"].values():
            if isinstance(config.get("plugins"), str):
                config["plugins"] = config["plugins"].split()
            if not isinstance(config.get("plugins"), list):
                config["plugins"] = []
            if not isinstance(config.get("files"), dict):
                config["files"] = {}
        return data


def write_state(data: dict[str, Any]) -> None:
    with _LOCK:
        STATE_FILE.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def proxy_config(proxy: str) -> dict[str, Any]:
    return state()["proxies"][proxy]


# --- input helpers and validation ----------------------------------------------

def _value(payload: dict[str, list[str]], key: str, default: str = "") -> str:
    values = payload.get(key) or []
    return str(values[0]) if values else default


def _values(payload: dict[str, list[str]], key: str) -> list[str]:
    return [str(item) for item in (payload.get(key) or [])]


def _lines(value: Any, limit: int, pattern: re.Pattern[str], label: str) -> list[str]:
    result: list[str] = []
    for raw in str(value or "").splitlines():
        item = raw.strip()
        if not item:
            continue
        if len(result) >= limit or not pattern.match(item):
            raise ValueError(f"Invalid {label}: {item[:80]}")
        result.append(item)
    return result


def safe_relative(value: str, label: str = "file") -> Path:
    """Validate a relative path inside a proxy project."""
    text = str(value or "").strip().replace("\\", "/")
    if not text or len(text) > 200 or text.startswith("/") or not _REL_RE.match(text):
        raise ValueError(f"Invalid {label} name.")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Invalid {label} name.")
    return Path(*parts)


def _ports_from_form(payload: dict[str, list[str]], current: list[str]) -> list[str]:
    hosts = _values(payload, "port_host")
    containers = _values(payload, "port_container")
    protocols = _values(payload, "port_protocol")
    if not hosts and not containers:
        # Accept the older newline textarea during an update.
        return _lines(_value(payload, "ports", "\n".join(current)), 12, _PORT_RE, "port mapping")
    result: list[str] = []
    for index, host in enumerate(hosts):
        host, container = host.strip(), (
            containers[index].strip() if index < len(containers) else host.strip()
        )
        if not host and not container:
            continue
        if not host.isdigit() or not container.isdigit():
            raise ValueError("Port numbers must be numeric.")
        if not 1 <= int(host) <= 65535 or not 1 <= int(container) <= 65535:
            raise ValueError("Ports must be between 1 and 65535.")
        protocol = protocols[index].strip().lower() if index < len(protocols) else "tcp"
        if protocol not in {"tcp", "udp"}:
            raise ValueError("Invalid port protocol.")
        suffix = f"/{protocol}" if protocol == "udp" else ""
        result.append(f"{int(host)}:{int(container)}{suffix}")
    if not result:
        raise ValueError("Add at least one port mapping.")
    if len(result) > 12:
        raise ValueError("At most 12 port mappings are supported.")
    return result


def normalize_bind_ip(value: Any) -> str:
    """Validate the address the published ports bind to.

    An empty value means ``0.0.0.0`` (all interfaces), which is also what older
    state files without the field get. Only literal IP addresses are accepted:
    Docker publishes ports on an address, never on a hostname.
    """
    text = str(value or "").strip()
    if text.startswith("[") and text.endswith("]"):  # user pasted an IPv6 literal
        text = text[1:-1].strip()
    if not text:
        return "0.0.0.0"
    try:
        return str(ip_address(text))
    except ValueError as exc:
        raise ValueError(
            f"Invalid bind IP address: {text[:80]} — use 0.0.0.0 or a host IP such as 10.99.0.2."
        ) from exc


def _port_mapping(mapping: str, bind_ip: str) -> str:
    """Docker Compose short syntax: ``[ip:]host:container[/proto]``."""
    address = str(bind_ip or "").strip()
    if not address or address == "0.0.0.0":
        return mapping
    host = f"[{address}]" if ":" in address else address
    return f"{host}:{mapping}"


def port_mappings(changes: dict[str, Any]) -> list[str]:
    """Published port mappings including the bind IP, for Compose and display."""
    bind_ip = str(changes.get("bind_ip") or "0.0.0.0")
    return [_port_mapping(mapping, bind_ip) for mapping in changes["ports"]]


def validate_proxy_changes(proxy: str, payload: dict[str, list[str]]) -> dict[str, Any]:
    """Build a fully validated proxy config from form fields."""
    current = state()["proxies"][proxy]
    changes: dict[str, Any] = dict(current)

    image = _value(payload, "image", current["image"]).strip()
    if not _IMAGE_RE.match(image):
        raise ValueError("Invalid container image name.")
    changes["image"] = image

    changes["bind_ip"] = normalize_bind_ip(
        _value(payload, "bind_ip", current.get("bind_ip", "0.0.0.0"))
    )

    changes["ports"] = _ports_from_form(payload, current["ports"])

    if proxy == "caddy":
        plugins = [item.strip() for item in _values(payload, "plugin")]
        if not plugins and "plugin" not in payload:
            # No plugin fields were submitted (an empty repeatable input sends
            # nothing). Keep what was already saved, accepting the older string
            # format as well.
            stored = current["plugins"]
            plugins = list(stored) if isinstance(stored, list) else str(stored or "").split()
        plugins = [item for item in plugins if item]
        if len(plugins) > 10:
            raise ValueError("At most 10 Caddy plugins are supported.")
        for item in plugins:
            if not _PLUGIN_RE.match(item):
                raise ValueError(f"Invalid Caddy plugin module: {item[:80]}")
        changes["plugins"] = plugins
    else:
        changes["plugins"] = []

    env: dict[str, str] = {}
    keys = _values(payload, "env_key")
    values = _values(payload, "env_value")
    for index, key in enumerate(keys[:30]):
        key = key.strip()
        value = values[index] if index < len(values) else ""
        if not key:
            continue
        if not _ENV_KEY_RE.match(key) or not _ENV_VALUE_RE.match(value):
            raise ValueError(f"Invalid environment variable: {key[:80]}")
        env[key] = value
    changes["env"] = env

    config = _value(payload, "config", current["config"])
    if len(config.encode("utf-8")) > _MAX_FILE_BYTES:
        raise ValueError("Configuration file is too large (200 KB limit).")
    changes["config"] = config
    return changes


def validate_global_changes(payload: dict[str, list[str]]) -> dict[str, Any]:
    current = state()["global"]
    changes: dict[str, Any] = dict(current)
    network = _value(payload, "network", current["network"]).strip()
    if not _NETWORK_RE.match(network):
        raise ValueError("Invalid default Docker network name.")
    changes["network"] = network
    email = _value(payload, "email", current["email"]).strip()
    if email and (len(email) > 200 or "\n" in email or "@" not in email):
        raise ValueError("Invalid ACME email address.")
    changes["email"] = email
    root = _value(payload, "data_root", current["data_root"]).strip()
    if not root or len(root) > 500 or "\n" in root or "\x00" in root:
        raise ValueError("Invalid data path.")
    changes["data_root"] = str(Path(root).expanduser().resolve())
    try:
        Path(changes["data_root"]).relative_to(HERE.resolve())
    except ValueError:
        pass
    else:
        raise ValueError(
            "Use a data path outside the plugin folder: a marketplace update "
            "replaces that folder and would delete certificates with it."
        )
    changes["auto_deploy"] = _value(payload, "auto_deploy", "") in {"1", "true", "on", "yes"}
    node = _value(payload, "deploy_node", str(current.get("deploy_node", "local"))).strip().lower()
    if node and node != "local" and not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", node):
        raise ValueError("Invalid deployment node key.")
    changes["deploy_node"] = node or "local"
    return changes


# --- generated files -----------------------------------------------------------

def default_config(proxy: str, changes: dict[str, Any], glob: dict[str, Any]) -> str:
    """A minimal, valid starter config for the empty editor."""
    if proxy == "caddy":
        return (
            "{\n"
            f"    email {glob.get('email') or 'admin@example.com'}\n"
            "}\n\n"
            ":80 {\n"
            '    respond "Hello from Caddy"\n'
            "}\n"
        )

    container_port = changes["ports"][0].split(":")[-1].split("/")[0] if changes["ports"] else "80"
    return (
        "global\n"
        "    daemon\n\n"
        "defaults\n"
        "    mode http\n"
        "    timeout connect 5s\n"
        "    timeout client 30s\n"
        "    timeout server 30s\n\n"
        "frontend fe\n"
        f"    bind *:{container_port}\n"
        "    default_backend be\n\n"
        "backend be\n"
        "    server app 127.0.0.1:8080 check\n"
    )


def caddyfile_from_plugins(plugins: list[str]) -> str:
    """Example Dockerfile produced by the Caddy plugin builder form."""
    lines = ["FROM caddy:2-builder AS builder", "RUN xcaddy build \\"]
    for index, plugin in enumerate(plugins):
        suffix = " \\" if index < len(plugins) - 1 else ""
        lines.append(f"    --with {plugin}{suffix}")
    lines += ["", "FROM caddy:2", "COPY --from=builder /usr/bin/caddy /usr/bin/caddy"]
    return "\n".join(lines) + "\n"


def compose_text(
    proxy: str, changes: dict[str, Any], glob: dict[str, Any], *, relative: bool = False
) -> str:
    """Render the Compose file.

    ``relative=True`` is used for remote Docker nodes: bind sources are relative
    to the project folder sent to the worker instead of paths on this host.
    """
    meta = PROXIES[proxy]
    network = glob["network"]
    plugins = changes["plugins"] if proxy == "caddy" else []
    directory = PROJECTS / proxy  # fixed path: no request data reaches here
    def source(path: Path) -> str:
        return (
            "./" + path.relative_to(directory).as_posix()
            if relative else host_path(path)
        )
    lines = [
        f"# {MANAGED_MARKER}",
        f"# Generated by ZerrKit Reverse Proxy Toolkit for {meta['name']}.",
        "services:",
        f"  {proxy}:",
        f"    container_name: zbc-proxy-{proxy}",
        "    restart: unless-stopped",
    ]
    if plugins:
        lines += ["    build:", "      context: .", "      dockerfile: Dockerfile"]
    else:
        lines.append(f"    image: {changes['image']}")
    if changes["ports"]:
        lines.append("    ports:")
        for mapping in port_mappings(changes):
            lines.append(f'      - "{mapping}"')
    if changes["env"]:
        lines += ["    env_file:", "      - .env"]
    lines += [
        "    volumes:",
        f'      - {source(directory / meta["config_file"])}:{meta["container_path"]}:ro',
    ]
    if changes["files"]:
        lines.append(f'      - {source(directory / "extra")}:{meta["extra_path"]}:ro')
    if meta["data_path"]:
        data_dir = Path(glob["data_root"]) / proxy
        if not relative:
            data_dir.mkdir(parents=True, exist_ok=True)
        lines.append(
            f'      - {"./data" if relative else host_path(data_dir)}:{meta["data_path"]}'
        )
    lines += [
        "    labels:",
        "      - zerrkit.managed_by=reverse_proxy_toolkit",
        "    networks:",
        f"      - {network}",
        "",
        "networks:",
        f"  {network}:",
        "    external: true",
        "",
    ]
    return "\n".join(lines)


def env_text(changes: dict[str, Any]) -> str:
    lines = []
    for key, value in changes["env"].items():
        escaped = value.replace('"', '\\"')
        lines.append(f'{key}="{escaped}"' if " " in value else f"{key}={value}")
    return "\n".join(lines) + ("\n" if lines else "")


def write_project_files(
    proxy: str, changes: dict[str, Any], glob: dict[str, Any], *, generate: bool = False
) -> Path:
    """Write the Compose project for one proxy and return its directory."""
    directory = PROJECTS / proxy  # fixed path: no request data reaches here
    directory.mkdir(parents=True, exist_ok=True)
    meta = PROXIES[proxy]
    config_file = directory / meta["config_file"]
    if generate or not changes["config"].strip():
        config_file.write_text(default_config(proxy, changes, glob), encoding="utf-8")
    else:
        config_file.write_text(changes["config"], encoding="utf-8")

    extra = directory / "extra"
    extra.mkdir(exist_ok=True)
    for existing in extra.rglob("*"):
        if existing.is_file():
            relative = existing.relative_to(extra).as_posix()
            if relative not in changes["files"]:
                existing.unlink()
    for name, content in changes["files"].items():
        target = extra / safe_relative(name, "file")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    (directory / ".env").write_text(env_text(changes), encoding="utf-8")
    (directory / "compose.yaml").write_text(compose_text(proxy, changes, glob), encoding="utf-8")
    dockerfile = directory / "Dockerfile"
    if proxy == "caddy" and changes["plugins"]:
        dockerfile.write_text(caddyfile_from_plugins(changes["plugins"]), encoding="utf-8")
    else:
        dockerfile.unlink(missing_ok=True)
    return directory


def compose_file(proxy: str) -> Path:
    return PROJECTS / proxy / "compose.yaml"


# --- Docker helpers -------------------------------------------------------------

_STANDARD_BIN_DIRS = (
    "/usr/local/bin", "/usr/bin", "/bin",
    "/usr/local/sbin", "/usr/sbin", "/sbin", "/opt/bin",
)


def binary() -> str | None:
    found = shutil.which("docker") or shutil.which("docker.exe")
    if found:
        return found
    # Alpine/manual installs and GUI launches can have a minimal PATH: look in
    # the usual binary directories even when `docker` is not on PATH.
    if os.name != "nt":
        candidates = [Path(directory) / "docker" for directory in _STANDARD_BIN_DIRS]
        candidates += [
            Path("/opt/homebrew/bin/docker"),
            Path.home() / ".local/bin/docker",
            Path.home() / ".docker/bin/docker",
        ]
        for candidate in candidates:
            try:
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
            except OSError:
                continue
    return None


_COMPOSE_CACHE: dict[str, Any] = {"at": 0.0, "argv": []}


def compose_command() -> list[str]:
    """Compose invocation available on this host, plugin v2 first.

    Docker Desktop on macOS and current Debian/Ubuntu/Fedora packages ship
    ``docker compose``. Alpine's ``docker-compose`` package often provides only
    the standalone binary. Cached because live widgets poll every few seconds.
    """
    now = time.monotonic()
    cached = _COMPOSE_CACHE.get("argv") or []
    if cached and now - _COMPOSE_CACHE["at"] < 30:
        return list(cached)
    docker = binary()
    standalone = shutil.which("docker-compose")
    if docker:
        ok, _ = run([docker, "compose", "version"], 10)
        argv = [docker, "compose"] if ok else ([standalone] if standalone else [docker, "compose"])
    else:
        argv = [standalone] if standalone else []
    _COMPOSE_CACHE.update({"at": now, "argv": argv})
    return list(argv)


def _hidden_kwargs() -> dict[str, Any]:
    """Hide helper consoles when the panel is launched from pythonw.exe."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def run(argv: list[str], timeout: int = 60) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False,
            **_hidden_kwargs(),
        )
        output = (result.stdout or "").strip() or (result.stderr or "").strip()
        return result.returncode == 0, output
    except FileNotFoundError:
        return False, "Docker CLI not found on PATH."
    except subprocess.TimeoutExpired:
        return False, f"Docker command timed out after {timeout} seconds."
    except OSError as exc:
        return False, f"Could not run Docker: {exc}"


# --- Host path translation ------------------------------------------------------
# When the control panel itself runs in a container with /var/run/docker.sock
# mounted, the Compose CLI resolves relative bind sources against the panel's
# filesystem (for example /app/runtime/...), but the Docker daemon resolves them
# on the HOST. Docker then silently creates an empty directory at that host path.
# Translate our project paths to the host side of the panel's bind mounts so the
# generated compose.yaml references files the daemon can actually see.

_HOST_MOUNTS_CACHE: dict[str, Any] = {"at": 0.0, "mounts": []}
_HOST_MOUNTS_LOCK = threading.Lock()


def _self_container(docker: str) -> str:
    """Find the panel container by hostname, then by cgroup id."""
    hostname = socket.gethostname().strip()
    if hostname:
        ok, _ = run([docker, "inspect", hostname], 5)
        if ok:
            return hostname
    try:
        cgroups = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r"(?:docker-|containerd://|crio-)([0-9a-f]{12,64})", cgroups)
    if not match:
        return ""
    cid = match.group(1)
    ok, _ = run([docker, "inspect", cid], 5)
    return cid if ok else ""


def _host_mounts() -> list[tuple[PurePosixPath, str]]:
    """(container path, host source) for this panel's bind mounts, cached."""
    now = time.monotonic()
    with _HOST_MOUNTS_LOCK:
        mounts = _HOST_MOUNTS_CACHE.get("mounts") or []
        if mounts and now - _HOST_MOUNTS_CACHE["at"] < 60:
            return list(mounts)
        docker = binary()
        result: list[tuple[PurePosixPath, str]] = []
        if docker and Path("/.dockerenv").exists():
            cid = _self_container(docker)
            if cid:
                ok, output = run(
                    [docker, "inspect", "--format", "{{json .Mounts}}", cid], 10
                )
                if ok:
                    try:
                        for item in json.loads(output or "[]"):
                            if item.get("Type") != "bind":
                                continue
                            destination, source = item.get("Destination"), item.get("Source")
                            if destination and source:
                                result.append((PurePosixPath(destination), source))
                    except (ValueError, TypeError):
                        result = []
        _HOST_MOUNTS_CACHE.update({"at": now, "mounts": result})
        return list(result)


def host_path(path: str | Path) -> str:
    """Return a bind source the Docker daemon can resolve, or the input unchanged.

    On a normal host installation the daemon and Compose share a filesystem, so
    no translation is needed. Inside a container we map the longest matching
    bind mount of the panel; paths outside any mount are returned unchanged.
    """
    text = str(path).replace("\\", "/")
    if not text.startswith("/"):  # native Windows paths need no translation
        return text
    mounts = _host_mounts()
    if not mounts:
        return text
    target = PurePosixPath(text)
    best: tuple[PurePosixPath, str] | None = None
    for destination, source in mounts:
        if target == destination or destination in target.parents:
            if best is None or len(destination.parts) > len(best[0].parts):
                best = (destination, source)
    if best is None:
        return text
    relative = target.relative_to(best[0]).as_posix()
    return f"{best[1].rstrip('/')}/{relative}" if relative else best[1]


def networks() -> list[str]:
    docker = binary()
    if not docker:
        return []
    ok, output = run(
        [docker, "network", "ls", "--format", "{{.Name}}"], 15
    )
    return [line.strip() for line in output.splitlines() if line.strip()] if ok else []


def compose_status(proxy: str) -> list[str]:
    argv = compose_command()
    file = compose_file(proxy)
    if not argv or not file.is_file():
        return []
    ok, output = run(
        [*argv, "-f", str(file), "ps", "--format", "{{.Name}}|{{.Service}}|{{.Status}}"],
        15,
    )
    return [line for line in output.splitlines() if line] if ok else []


def compose_container_ids(proxy: str) -> set[str]:
    """Container IDs currently owned by this proxy's Compose project."""
    argv = compose_command()
    file = compose_file(proxy)
    if not argv or not file.is_file():
        return set()
    # -a matters: a stopped container still belongs to the current project and
    # must not be mistaken for a leftover from an older install. Use {{.ID}}
    # rather than -q: compose -q prints full 64-character IDs while `docker ps`
    # (used by proxy_containers) reports 12-character short IDs, so the two
    # sets would never match and every current proxy looked like a leftover.
    ok, output = run(
        [*argv, "-f", str(file), "ps", "-a", "--format", "{{.ID}}"], 15
    )
    return {word for word in output.split() if word} if ok else set()


def proxy_containers() -> list[dict[str, str]]:
    """All Docker containers tagged or named as one of our proxy containers.

    An update may leave a container running while the current Compose project
    no longer owns it. Detecting them by labels/name (rather than only through
    ``docker compose ps``) lets the plugin adopt, stop or replace them.
    """
    docker = binary()
    if not docker:
        return []
    fmt = (
        '{{.ID}}|{{.Names}}|{{.Image}}|{{.Status}}|{{.Ports}}|'
        '{{.Label "zerrkit.managed_by"}}|{{.Label "com.docker.compose.project"}}'
    )
    ok, output = run([docker, "ps", "-a", "--format", fmt], 15)
    rows: list[dict[str, str]] = []
    if not ok:
        return rows
    for line in output.splitlines():
        parts = line.split("|", 6)
        if len(parts) < 5:
            continue
        parts += [""] * (7 - len(parts))
        identifier, name, image, status, ports, managed_by, project = parts[:7]
        by_name = name.startswith("zbc-proxy-")
        candidate = project.strip()
        if candidate not in PROXIES and by_name:
            candidate = name[len("zbc-proxy-"):]
        owned = (
            managed_by.strip() == "reverse_proxy_toolkit" or by_name
            or project.strip() in PROXIES
        )
        rows.append({
            "id": identifier,
            "name": name,
            "image": image,
            "status": status,
            "ports": ports,
            "proxy": candidate if owned and candidate in PROXIES else "",
        })
    return rows
