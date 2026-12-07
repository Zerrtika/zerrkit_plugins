"""Persistent credential store and generators for Credentials Toolkit.

Credentials live outside the plugin folder in
``runtime/plugin_data/credentials_toolkit/`` so marketplace updates preserve
them. Values are stored as plain JSON with owner-only permissions; the panel
is loopback/no-auth by default, so enable authentication before exposing it.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import string
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = HERE.parent.parent
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else PLUGIN_ROOT / "runtime"
) / "plugin_data" / "credentials_toolkit"
STORE = DATA_DIR / "credentials.json"
_LOCK = threading.RLock()

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,79}$")
USER_RE = re.compile(r"^[A-Za-z0-9_.\-@]{0,120}$")
KEY_TYPES = ("ed25519", "rsa", "ecdsa")
MAX_ENTRIES = 500
MAX_SECRET_BYTES = 20000


def _clean(value: Any, limit: int = 200) -> str:
    return str(value or "").strip()[:limit]


def load() -> list[dict[str, str]]:
    """Return the stored credentials, tolerating a missing or damaged file."""
    try:
        raw = json.loads(STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    result: list[dict[str, str]] = []
    for item in raw[:MAX_ENTRIES]:
        if not isinstance(item, dict):
            continue
        name = _clean(item.get("name"), 80)
        if not NAME_RE.fullmatch(name):
            continue
        result.append({
            "name": name,
            "username": _clean(item.get("username"), 120),
            "password": str(item.get("password") or "")[:MAX_SECRET_BYTES],
            "key_type": _clean(item.get("key_type"), 20),
            "key": str(item.get("key") or "")[:MAX_SECRET_BYTES],
        })
    return result


def save(entries: list[dict[str, str]]) -> None:
    """Atomically write the store with owner-only permissions where supported."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = STORE.with_name(STORE.name + ".tmp")
    with _LOCK:
        temp.write_text(
            json.dumps(entries, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        try:
            temp.chmod(0o600)
        except OSError:
            pass
        temp.replace(STORE)
        try:
            STORE.chmod(0o600)
        except OSError:
            pass


def listing() -> list[dict[str, Any]]:
    """Public metadata only — never include secrets in list responses."""
    return [
        {
            "name": entry["name"],
            "username": entry["username"],
            "has_password": bool(entry["password"]),
            "key_type": entry["key_type"],
            "has_key": bool(entry["key"]),
        }
        for entry in load()
        if NAME_RE.fullmatch(entry["name"])
    ]


def find(name: str) -> dict[str, str] | None:
    target = _clean(name, 80)
    for entry in load():
        if entry["name"] == target:
            return entry
    return None


def validate(payload: dict[str, Any], *, previous: str = "") -> tuple[dict[str, str] | None, str]:
    """Validate a form payload and return a normalized entry or an error."""
    name = _clean(payload.get("name"), 80)
    if not NAME_RE.fullmatch(name):
        return None, "Name must be 1-80 characters: letters, digits, spaces, dot, dash or underscore."
    username = _clean(payload.get("username"), 120)
    if username and not USER_RE.fullmatch(username):
        return None, "Username contains unsupported characters."
    key_type = _clean(payload.get("key_type"), 20)
    if key_type and key_type not in KEY_TYPES:
        return None, "Key type must be ed25519, rsa or ecdsa."
    password = str(payload.get("password") or "")[:MAX_SECRET_BYTES]
    key = str(payload.get("key") or "")[:MAX_SECRET_BYTES]
    if not password and not key:
        return None, "Provide at least a password or a key."
    if key_type and not key:
        return None, "A key type needs key content; use Generate key or leave it blank."
    if key and not key_type:
        return None, "Select the key type for the supplied key."
    entries = load()
    if any(e["name"] == name and e["name"] != previous for e in entries):
        return None, "A credential with that name already exists."
    if previous:
        entries = [e for e in entries if e["name"] != previous]
    elif len(entries) >= MAX_ENTRIES:
        return None, f"Credential limit reached ({MAX_ENTRIES})."
    entry = {
        "name": name,
        "username": username,
        "password": password,
        "key_type": key_type,
        "key": key,
    }
    entries.append(entry)
    entries.sort(key=lambda item: item["name"].lower())
    return entry, ""


def upsert(payload: dict[str, Any], *, previous: str = "") -> tuple[dict[str, str] | None, str]:
    entry, error = validate(payload, previous=previous)
    if error or entry is None:
        return None, error
    entries = [e for e in load() if e["name"] != previous and e["name"] != entry["name"]]
    entries.append(entry)
    entries.sort(key=lambda item: item["name"].lower())
    save(entries)
    return entry, ""


def delete(name: str) -> bool:
    target = _clean(name, 80)
    entries = load()
    kept = [e for e in entries if e["name"] != target]
    if len(kept) == len(entries):
        return False
    save(kept)
    return True


def generate_password(length: int = 24, symbols: bool = True) -> str:
    try:
        size = max(8, min(int(length), 128))
    except (TypeError, ValueError):
        size = 24
    alphabet = string.ascii_letters + string.digits + ("!@#$%^&*()-_=+[]{}:,.?" if symbols else "")
    # Guarantee a mix so generated values pass typical password policies.
    chosen = [
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.digits),
    ]
    if symbols and len(alphabet) > len(string.ascii_letters + string.digits):
        chosen.append(secrets.choice("!@#$%^&*()-_=+[]{}:,.?"))
    chosen.extend(secrets.choice(alphabet) for _ in range(size - len(chosen)))
    secrets.SystemRandom().shuffle(chosen)
    return "".join(chosen)


def generate_key(key_type: str, comment: str = "") -> tuple[str, str, str]:
    """Generate an SSH key pair with ssh-keygen; returns (private, public, error)."""
    kind = _clean(key_type, 20).lower()
    if kind not in KEY_TYPES:
        return "", "", "Unsupported key type."
    if shutil.which("ssh-keygen") is None:
        return "", "", "ssh-keygen is not on PATH; cannot generate a key here."
    label = re.sub(r"[^A-Za-z0-9 _.\-@]", "", _clean(comment, 80)) or "zerrkit"
    size = "4096" if kind == "rsa" else "256" if kind == "ecdsa" else ""
    with tempfile.TemporaryDirectory(prefix="zbc-key-") as folder:
        target = Path(folder) / "id_key"
        argv = ["ssh-keygen", "-q", "-t", kind, "-N", "", "-C", label, "-f", str(target)]
        if size:
            argv[3:3] = ["-b", size]
        try:
            done = subprocess.run(
                argv, capture_output=True, text=True, timeout=60, shell=False, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return "", "", f"Key generation failed: {exc}"
        if done.returncode != 0:
            return "", "", _clean(done.stderr or "ssh-keygen failed", 300)
        try:
            private = target.read_text(encoding="utf-8", errors="replace")
            public = target.with_suffix(".pub").read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            return "", "", f"Could not read generated key: {exc}"
    return private[:MAX_SECRET_BYTES], public[:MAX_SECRET_BYTES], ""
