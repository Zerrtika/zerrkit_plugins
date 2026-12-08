"""Saved SSH connections and browser-backed terminal sessions.

Connection definitions and the Credentials Toolkit's store live under
``runtime/plugin_data/`` so marketplace updates preserve them. Terminal
processes stay owned by the panel (never by a browser tab): a session id kept
in the browser reattaches to the same SSH process after a refresh or re-login.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = HERE.parent.parent
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else PLUGIN_ROOT / "runtime"
) / "plugin_data" / "ssh_toolkit"
CONNECTIONS = DATA_DIR / "connections.json"
SETTINGS = DATA_DIR / "settings.json"
KEY_DIR = DATA_DIR / "keys"
CREDENTIALS = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else PLUGIN_ROOT / "runtime"
) / "plugin_data" / "credentials_toolkit" / "credentials.json"

MAX_ENTRIES = 200
MAX_BUFFER = 256 * 1024
MAX_SESSIONS = 50
SESSION_TTL = 12 * 60 * 60
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,79}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,254}$")
USER_RE = re.compile(r"^[A-Za-z0-9_.\-@]{0,120}$")
SID_RE = re.compile(r"^[A-Za-z0-9_\-]{8,80}$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_./\-]{1,40}$")
FONT_FAMILIES = ("monospace", "ui-monospace, monospace", "Menlo, Consolas, monospace",
                 "Courier New, monospace", "DejaVu Sans Mono, monospace")
THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "background": "#000000", "foreground": "#f8f9fa", "cursor": "#d0d0d0",
        "colors": ["#555555", "#ff6b6b", "#69db7c", "#ffd43b", "#74c0fc", "#e599f7",
                   "#66d9e8", "#f8f9fa", "#868e96", "#ff8787", "#8ce99a", "#ffe066",
                   "#91a7ff", "#e599f7", "#66d9e8", "#ffffff"],
    },
    "light": {
        "background": "#ffffff", "foreground": "#212529", "cursor": "#343a40",
        "colors": ["#495057", "#c92a2a", "#2b8a3e", "#e67700", "#1c7ed6", "#862e9c",
                   "#0c8599", "#f8f9fa", "#868e96", "#fa5252", "#40c057", "#fcc419",
                   "#4dabf7", "#9775fa", "#22b8cf", "#ffffff"],
    },
    "nord": {
        "background": "#2e3440", "foreground": "#d8dee9", "cursor": "#88c0d0",
        "colors": ["#3b4252", "#bf616a", "#a3be8c", "#ebcb8b", "#81a1c1", "#b48ead",
                   "#88c0d0", "#e5e9f0", "#4c566a", "#bf616a", "#a3be8c", "#ebcb8b",
                   "#81a1c1", "#b48ead", "#8fbcbb", "#eceff4"],
    },
    "solarized": {
        "background": "#002b36", "foreground": "#93a1a1", "cursor": "#2aa198",
        "colors": ["#073642", "#dc322f", "#859900", "#b58900", "#268bd2", "#d33682",
                   "#2aa198", "#eee8d5", "#002b36", "#cb4b16", "#586e75", "#657b83",
                   "#839496", "#6c71c4", "#93a1a1", "#fdf6e3"],
    },
}
DEFAULT_SETTINGS: dict[str, Any] = {
    "theme": "dark", "font_family": FONT_FAMILIES[0],
    "font_size": 14, "background": "", "foreground": "", "cursor": "",
}
_LOCK = threading.RLock()
_SESSIONS: dict[str, "Session"] = {}

try:  # POSIX gives shells a real PTY; Windows uses ssh -tt over pipes.
    import fcntl
    import pty
    import termios
except ImportError:  # pragma: no cover - Windows
    fcntl = pty = termios = None  # type: ignore[assignment]

IS_POSIX = sys.platform != "win32"


def _clean(value: Any, limit: int = 200) -> str:
    return str(value or "").strip()[:limit]


def validate_settings(raw: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str]:
    """Return safe terminal settings, or an error message."""
    data = dict(DEFAULT_SETTINGS)
    if not raw:
        return data, ""
    theme = _clean(raw.get("theme"), 20) or data["theme"]
    if theme not in THEMES:
        return None, "Unknown colour theme."
    data["theme"] = theme
    font = _clean(raw.get("font_family"), 80) or data["font_family"]
    if font not in FONT_FAMILIES:
        return None, "Unsupported font family."
    data["font_family"] = font
    try:
        size = int(raw.get("font_size", 14))
    except (TypeError, ValueError):
        return None, "Font size must be a number."
    if not 10 <= size <= 24:
        return None, "Font size must be between 10 and 24."
    data["font_size"] = size
    for key in ("background", "foreground", "cursor"):
        value = _clean(raw.get(key), 7)
        if value and not HEX_COLOR_RE.fullmatch(value):
            return None, f"Invalid {key} colour; use #rrggbb."
        data[key] = value
    return data, ""


def load_settings() -> dict[str, Any]:
    try:
        raw = json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return dict(DEFAULT_SETTINGS)
    result, _ = validate_settings(raw)
    return result or dict(DEFAULT_SETTINGS)


def save_settings(raw: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str]:
    data, error = validate_settings(raw)
    if error or data is None:
        return None, error
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = SETTINGS.with_name(SETTINGS.name + ".tmp")
    with _LOCK:
        temp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temp.replace(SETTINGS)
    return data, ""


def validate_shell(value: Any) -> tuple[str, str]:
    """Validate a per-connection remote shell command; empty means login shell."""
    shell = _clean(value, 80)
    if not shell:
        return "", ""
    try:
        tokens = shlex.split(shell)
    except ValueError:
        return "", "Invalid shell command."
    if not tokens or len(tokens) > 4 or any(not TOKEN_RE.fullmatch(t) for t in tokens):
        return "", "Shell must be a simple command (letters, digits, '.', '-', '/')."
    return " ".join(tokens), ""


def load_connections() -> list[dict[str, Any]]:
    try:
        raw = json.loads(CONNECTIONS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw[:MAX_ENTRIES]:
        if not isinstance(item, dict):
            continue
        name = _clean(item.get("name"), 80)
        host = _clean(item.get("host"), 255)
        if not NAME_RE.fullmatch(name) or not HOST_RE.fullmatch(host):
            continue
        try:
            port = int(item.get("port", 22))
        except (TypeError, ValueError):
            port = 22
        result.append({
            "name": name,
            "host": host,
            "port": port if 1 <= port <= 65535 else 22,
            "username": _clean(item.get("username"), 120),
            "auth_source": _clean(item.get("auth_source"), 20) or "none",
            "credential": _clean(item.get("credential"), 80),
            "shell": validate_shell(item.get("shell"))[0],
            "password": str(item.get("password") or "")[:20000],
            "key": str(item.get("key") or "")[:20000],
        })
    return result


def save_connections(entries: list[dict[str, Any]]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = CONNECTIONS.with_name(CONNECTIONS.name + ".tmp")
    with _LOCK:
        temp.write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        try:
            temp.chmod(0o600)
        except OSError:
            pass
        temp.replace(CONNECTIONS)


def validate_connection(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    name = _clean(payload.get("name"), 80)
    host = _clean(payload.get("host"), 255)
    username = _clean(payload.get("username"), 120)
    if not NAME_RE.fullmatch(name):
        return None, "Name must be 1-80 characters: letters, digits, spaces, dot, dash or underscore."
    if not HOST_RE.fullmatch(host):
        return None, "Enter a valid hostname or IP address."
    if username and not USER_RE.fullmatch(username):
        return None, "Username contains unsupported characters."
    try:
        port = int(payload.get("port", 22))
    except (TypeError, ValueError):
        return None, "Port must be a number."
    if not 1 <= port <= 65535:
        return None, "Port must be between 1 and 65535."
    source = _clean(payload.get("auth_source"), 20) or "none"
    if source not in {"none", "password", "key", "credential"}:
        return None, "Unknown authentication source."
    credential = _clean(payload.get("credential"), 80)
    shell, shell_error = validate_shell(payload.get("shell"))
    if shell_error:
        return None, shell_error
    password = str(payload.get("password") or "")[:20000]
    key = str(payload.get("key") or "")[:20000]
    if source == "credential" and not credential:
        return None, "Select a saved credential."
    if source == "password" and not password:
        return None, "Enter a password for this connection (or use a credential)."
    if source == "key" and not key:
        return None, "Paste a private key (or use a credential)."
    return {
        "name": name, "host": host, "port": port, "username": username,
        "auth_source": source, "credential": credential, "shell": shell,
        "password": password if source == "password" else "",
        "key": key if source == "key" else "",
    }, ""


def credential_choices() -> list[dict[str, Any]]:
    """Metadata from Credentials Toolkit, for the auth-source dropdown."""
    try:
        raw = json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw[:200]:
        if not isinstance(item, dict):
            continue
        name = _clean(item.get("name"), 80)
        if not NAME_RE.fullmatch(name):
            continue
        result.append({
            "name": name,
            "username": _clean(item.get("username"), 120),
            "has_password": bool(item.get("password")),
            "key_type": _clean(item.get("key_type"), 20),
        })
    return result


def credential_by_name(name: str) -> dict[str, Any] | None:
    target = _clean(name, 80)
    try:
        raw = json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, list):
        return None
    for item in raw:
        if isinstance(item, dict) and _clean(item.get("name"), 80) == target:
            return item
    return None


class Session:
    """One SSH process shared by every tab that uses the same session id."""

    def __init__(self, sid: str, proc: subprocess.Popen, fd: int,
                 key_file: str | None, password: str) -> None:
        self.sid = sid
        self.proc = proc
        self.fd = fd
        self.key_file = key_file
        self.password = password
        self.output = bytearray(b"\x1b[32mConnecting...\x1b[0m\r\n")
        self.lock = threading.RLock()
        self.alive = True
        self.last_active = time.time()
        self.password_sent = False
        self._listeners: list[Any] = []
        self._reader = threading.Thread(
            target=self._read_loop, name=f"zbc-ssh-{sid[:8]}", daemon=True
        )
        self._reader.start()

    def _read_loop(self) -> None:
        while True:
            try:
                chunk = os.read(self.fd, 4096)
            except OSError:
                chunk = b""
            if not chunk:
                break
            with self.lock:
                self.output.extend(chunk)
                if len(self.output) > MAX_BUFFER:
                    del self.output[:-MAX_BUFFER]
                listeners = list(self._listeners)
            for callback in listeners:
                callback()
        with self.lock:
            if self.alive:
                self.output.extend(b"\r\n\x1b[33m[SSH session ended]\x1b[0m\r\n")
            self.alive = False
            listeners = list(self._listeners)
        for callback in listeners:
            callback()

    def add_listener(self, callback: Any) -> None:
        """Wake WebSocket handlers as soon as output arrives (no polling)."""
        with self.lock:
            self._listeners.append(callback)

    def remove_listener(self, callback: Any) -> None:
        with self.lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def snapshot(self, cursor: int) -> tuple[bytes, bool]:
        with self.lock:
            self.last_active = time.time()
            end = len(self.output)
            start = max(0, min(cursor, end))
            return bytes(self.output[start:end]), self.alive

    def write(self, data: bytes) -> None:
        if not self.alive or not data:
            return
        with self.lock:
            self.last_active = time.time()
        try:
            if IS_POSIX:
                os.write(self.fd, data)
            else:
                assert self.proc.stdin is not None
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def maybe_answer_prompt(self, text: str) -> None:
        """Answer ssh's password/passphrase prompt once, when it appears."""
        if self.password_sent or not self.password:
            return
        lowered = text.lower()
        if "password:" in lowered or "passphrase" in lowered:
            self.password_sent = True
            self.write((self.password + "\n").encode("utf-8", "replace"))

    def resize(self, rows: int, cols: int) -> None:
        if not IS_POSIX or fcntl is None or termios is None:
            return
        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", max(1, rows), max(1, cols), 0, 0))
        except OSError:
            pass

    def close(self) -> None:
        if not self.alive:
            return
        try:
            self.proc.terminate()
        except OSError:
            pass
        self.alive = False


def _reap() -> None:
    now = time.time()
    with _LOCK:
        stale = [sid for sid, session in _SESSIONS.items()
                 if not session.alive or now - session.last_active > SESSION_TTL]
        for sid in stale:
            session = _SESSIONS.pop(sid, None)
            if session is not None:
                session.close()
                if session.key_file:
                    try:
                        os.unlink(session.key_file)
                    except OSError:
                        pass


def get_session(sid: str) -> Session | None:
    if not SID_RE.fullmatch(sid or ""):
        return None
    _reap()
    with _LOCK:
        return _SESSIONS.get(sid)


def close_session(sid: str) -> bool:
    with _LOCK:
        session = _SESSIONS.pop(sid, None)
    if session is None:
        return False
    session.close()
    if session.key_file:
        try:
            os.unlink(session.key_file)
        except OSError:
            pass
    return True


def open_session(sid: str, connection: dict[str, Any]) -> tuple[Session | None, str]:
    """Reattach to a live session or start a new ssh process for the connection."""
    if not SID_RE.fullmatch(sid or ""):
        return None, "Invalid session id."
    existing = get_session(sid)
    if existing is not None and existing.alive:
        return existing, ""
    if existing is not None:
        close_session(sid)
    if shutil.which("ssh") is None:
        return None, "The ssh client is not on this host's PATH."
    with _LOCK:
        _reap()
        if len(_SESSIONS) >= MAX_SESSIONS:
            return None, f"Maximum active sessions reached ({MAX_SESSIONS})."
    password = ""
    key_file: str | None = None
    source = connection.get("auth_source", "none")
    username = _clean(connection.get("username"), 120)
    if source == "credential":
        cred = credential_by_name(str(connection.get("credential") or ""))
        if cred is None:
            return None, "The saved credential no longer exists."
        username = _clean(cred.get("username"), 120) or username
        password = str(cred.get("password") or "")
        if cred.get("key") and cred.get("key_type"):
            key_file = _write_key(str(cred.get("key")))
    elif source == "password":
        password = str(connection.get("password") or "")
    elif source == "key":
        key_file = _write_key(str(connection.get("key") or ""))
    target = f"{username}@{connection['host']}" if username else str(connection["host"])
    argv = ["ssh", "-tt", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ServerAliveInterval=30", "-p", str(connection["port"])]
    if key_file:
        argv.extend(["-i", key_file, "-o", "IdentitiesOnly=yes"])
    argv.append(target)
    # Per-connection shell is a fixed remote command, never shell input.
    shell = validate_shell(connection.get("shell"))[0]
    if shell:
        argv.extend(shlex.split(shell))
    env = os.environ.copy()
    env.setdefault("TERM", "xterm-256color")
    env.setdefault("COLORTERM", "truecolor")
    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT, "shell": False, "env": env,
    }
    if sys.platform.startswith("win"):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            kwargs["creationflags"] = flags
    fd = -1
    master = None
    try:
        if IS_POSIX and pty is not None:
            master, slave = pty.openpty()
            kwargs["stdin"] = slave
            kwargs["stdout"] = slave
            kwargs["stderr"] = slave
            fd = master
        proc = subprocess.Popen(argv, **kwargs)
        if IS_POSIX and master is not None and slave is not None:
            os.close(slave)
        elif proc.stdout is not None:
            fd = proc.stdout.fileno()
    except (OSError, ValueError) as exc:
        if master is not None:
            try:
                os.close(master)
            except OSError:
                pass
        if key_file:
            try:
                os.unlink(key_file)
            except OSError:
                pass
        return None, f"Could not start ssh: {exc}"
    session = Session(sid, proc, fd, key_file, password)
    with _LOCK:
        _SESSIONS[sid] = session
    return session, ""


def _write_key(content: str) -> str | None:
    text = str(content or "").strip() + "\n"
    if not text.strip():
        return None
    try:
        KEY_DIR.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=KEY_DIR, prefix="key-", delete=False
        )
        with handle:
            handle.write(text)
        path = Path(handle.name)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return str(path)
    except OSError:
        return None
