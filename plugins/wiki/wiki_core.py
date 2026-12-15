"""Storage, Markdown, search and AI helpers for the Wiki plugin.

Pages, settings and the search index live in
``runtime/plugin_data/wiki/`` at the app root (``ZBCP_DATA_DIR`` overrides it)
or in an S3-compatible bucket chosen on the settings page. Settings, including
the S3 secret and the AI provider choice, always stay local; only pages and the
index move to S3.

The plugin never stores an AI key. It reads the endpoint and key from the core
AI Manager. S3 requests use a fixed SigV4 implementation in the standard
library, with no third-party client and no request text reaching a shell.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request

HERE = Path(__file__).resolve().parent
_APP_ROOT = HERE.parent.parent
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else _APP_ROOT / "runtime"
) / "plugin_data" / "wiki"
SETTINGS_FILE = DATA_DIR / "settings.json"
PAGES_FILE = DATA_DIR / "pages.json"
INDEX_FILE = DATA_DIR / "index.json"

_LOCK = threading.RLock()

MAX_PAGES = 5000
MAX_TITLE = 200
MAX_CONTENT = 300_000
MAX_PROMPT = 4000
MAX_INDEX_CHARS = 200_000
MAX_AI_CONTENT = 80_000
MAX_S3_BYTES = 30_000_000
AI_TIMEOUT = 120
AI_INPUT_TOKEN_ESTIMATE = 700
AI_OUTPUT_TOKEN_ESTIMATE = 900

ID_RE = re.compile(r"^[a-f0-9]{16}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,139}$")
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
REGION_RE = re.compile(r"^[A-Za-z0-9-]{1,40}$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9._/-]{0,120}$")
ACCESS_KEY_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{2,200}$")

DEFAULT_PROMPT = (
    "Edit the Markdown wiki page below. Keep every fact, link and code block. "
    "Improve the structure with short headings and lists where they help, remove "
    "repetition and filler, and return only the finished Markdown."
)

DEFAULT_SETTINGS: dict[str, Any] = {
    "ai_provider": "openrouter",
    "ai_model": "",
    "default_prompt": DEFAULT_PROMPT,
    "storage": "local",
    "s3_endpoint": "",
    "s3_region": "us-east-1",
    "s3_bucket": "",
    "s3_access_key": "",
    "s3_secret_key": "",
    "s3_prefix": "wiki",
    "s3_path_style": True,
}

_NON_CHAT_HINTS = (
    "embed", "moderation", "whisper", "tts", "dall-e", "stable-diffusion",
    "flux", "sdxl", "rerank", "guard", "clip", "upscale", "vision-ocr",
)

CURATED_SUGGESTIONS = (
    ("budget", "Budget", "google/gemini-2.0-flash-001",
     "Cheapest capable models; enough for grammar and structure cleanups."),
    ("general", "General", "openai/gpt-4o-mini",
     "Balanced quality and price; the recommended default for wiki edits."),
    ("accurate", "Most accurate", "anthropic/claude-sonnet-4",
     "Top-tier reasoning for long pages and careful fact preservation."),
)


class StorageError(Exception):
    """A user-facing storage problem (local or S3)."""


# --- core module imports --------------------------------------------------------


_ai_manager: Any = None
_core_db: Any = None
_http_client: Any = None


def _load_core_modules() -> None:
    global _ai_manager, _core_db, _http_client
    if _ai_manager is not None:
        return
    try:
        import ai as ai_module  # type: ignore
        import db as db_module  # type: ignore
        import http_client as http_module  # type: ignore
    except ImportError:
        candidate = None
        for parent in HERE.parents:
            for option in (parent / "control_panel", parent / "core" / "control_panel"):
                if (option / "ai.py").is_file() and (option / "db.py").is_file():
                    candidate = option
                    break
            if candidate is not None:
                break
        if candidate is not None and str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        try:
            import ai as ai_module  # type: ignore
            import db as db_module  # type: ignore
            import http_client as http_module  # type: ignore
        except ImportError:
            return
    _ai_manager, _core_db, _http_client = ai_module, db_module, http_module


def core_available() -> bool:
    _load_core_modules()
    return _ai_manager is not None and _core_db is not None


def _open(request: Request, timeout: float):
    """Open a request with the core's CA-aware helper, or stdlib as a fallback."""
    _load_core_modules()
    if _http_client is not None:
        return _http_client.urlopen(request, timeout)
    from urllib.request import urlopen  # pragma: no cover - core normally loads
    return urlopen(request, timeout=timeout)


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _clean(value: Any, limit: int = 500) -> str:
    return str(value or "").strip()[:limit]


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with _LOCK:
        temp.write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        try:
            temp.chmod(0o600)
        except OSError:
            pass
        temp.replace(path)


# --- settings -------------------------------------------------------------------


def _normalize_prefix(value: Any) -> str:
    prefix = _clean(value, 120).strip("/")
    if prefix and (not PREFIX_RE.match(prefix) or ".." in prefix.split("/")):
        raise ValueError("S3 prefix may use letters, digits, dot, dash, underscore and slash.")
    return prefix


def _validate_s3_values(values: dict[str, Any]) -> dict[str, Any]:
    endpoint = _clean(values.get("s3_endpoint"), 300).rstrip("/")
    if endpoint:
        if any(char.isspace() for char in endpoint):
            raise ValueError("S3 endpoint cannot contain spaces.")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("S3 endpoint must start with http:// or https://.")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("S3 endpoint cannot contain credentials, a query or a fragment.")
        endpoint = f"{parsed.scheme.lower()}://{parsed.netloc}{parsed.path}"
    region = _clean(values.get("s3_region"), 40) or "us-east-1"
    if not REGION_RE.match(region):
        raise ValueError("S3 region may use letters, digits and dash.")
    bucket = _clean(values.get("s3_bucket"), 63)
    if bucket and not BUCKET_RE.match(bucket):
        raise ValueError("S3 bucket must be 3-63 lowercase letters, digits, dots or dashes.")
    access = _clean(values.get("s3_access_key"), 200)
    if access and not ACCESS_KEY_RE.match(access):
        raise ValueError("S3 access key contains unsupported characters.")
    secret = str(values.get("s3_secret_key") or "")[:400]
    if "\n" in secret or "\r" in secret:
        raise ValueError("S3 secret key cannot contain a line break.")
    prefix = _normalize_prefix(values.get("s3_prefix"))
    return {
        "s3_endpoint": endpoint,
        "s3_region": region,
        "s3_bucket": bucket,
        "s3_access_key": access,
        "s3_secret_key": secret,
        "s3_prefix": prefix,
        "s3_path_style": _truthy(values.get("s3_path_style"), True),
    }


def settings() -> dict[str, Any]:
    raw = _read_json(SETTINGS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    provider = _clean(raw.get("ai_provider"), 32) or str(DEFAULT_SETTINGS["ai_provider"])
    model = _clean(raw.get("ai_model"), 140)
    prompt = str(raw.get("default_prompt") or DEFAULT_PROMPT)[:MAX_PROMPT]
    if not prompt.strip():
        prompt = DEFAULT_PROMPT
    storage = _clean(raw.get("storage"), 10).lower()
    if storage not in {"local", "s3"}:
        storage = "local"
    try:
        s3_values = _validate_s3_values({
            "s3_endpoint": raw.get("s3_endpoint"),
            "s3_region": raw.get("s3_region"),
            "s3_bucket": raw.get("s3_bucket"),
            "s3_access_key": raw.get("s3_access_key"),
            "s3_secret_key": raw.get("s3_secret_key"),
            "s3_prefix": raw.get("s3_prefix", DEFAULT_SETTINGS["s3_prefix"]),
            "s3_path_style": raw.get("s3_path_style", True),
        })
    except ValueError:
        s3_values = _validate_s3_values({})
    return {
        "ai_provider": provider,
        "ai_model": model,
        "default_prompt": prompt,
        "storage": storage,
        **s3_values,
    }


def _mask(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 4:
        return "\u2022" * len(secret)
    return "\u2022" * min(len(secret) - 4, 12) + secret[-4:]


def public_settings() -> dict[str, Any]:
    state = settings()
    return {
        **state,
        "s3_secret_key": "",
        "has_s3_secret": bool(state["s3_secret_key"]),
        "s3_secret_masked": _mask(state["s3_secret_key"]),
        "s3_configured": bool(
            state["s3_endpoint"] and state["s3_bucket"]
            and state["s3_access_key"] and state["s3_secret_key"]
        ),
        "storage_label": storage_label(state),
    }


def storage_label(state: dict[str, Any] | None = None) -> str:
    current = state or settings()
    if current["storage"] == "s3":
        return (
            f"S3 · {current['s3_endpoint']} / {current['s3_bucket']}"
            f" / {current['s3_prefix'] or '(root)'}"
        )
    return f"Local · {DATA_DIR}"


def save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    _load_core_modules()
    previous = settings()
    provider = _clean(payload.get("ai_provider"), 32) or previous["ai_provider"]
    allowed = (
        {str(item["key"]) for item in _ai_manager.providers()}
        if _ai_manager is not None else {"openrouter", "openai_compatible"}
    )
    if provider not in allowed:
        raise ValueError("Choose a provider configured in the AI Manager.")
    model = _clean(payload.get("ai_model"), 140)
    if model and not MODEL_RE.match(model):
        raise ValueError("The model id may use letters, digits, dot, dash, underscore, slash, colon, at and plus.")
    prompt = str(payload.get("default_prompt") or "")[:MAX_PROMPT].strip()
    if not prompt:
        prompt = DEFAULT_PROMPT
    storage = _clean(payload.get("storage"), 10).lower() or previous["storage"]
    if storage not in {"local", "s3"}:
        raise ValueError("Storage must be local or s3.")
    values = _validate_s3_values({
        "s3_endpoint": payload.get("s3_endpoint", previous["s3_endpoint"]),
        "s3_region": payload.get("s3_region", previous["s3_region"]),
        "s3_bucket": payload.get("s3_bucket", previous["s3_bucket"]),
        "s3_access_key": payload.get("s3_access_key", previous["s3_access_key"]),
        "s3_secret_key": payload.get("s3_secret_key", "") or previous["s3_secret_key"],
        "s3_prefix": payload.get("s3_prefix", previous["s3_prefix"]),
        "s3_path_style": payload.get("s3_path_style", previous["s3_path_style"]),
    })
    if storage == "s3":
        missing = [
            label for label, value in (
                ("endpoint", values["s3_endpoint"]),
                ("bucket", values["s3_bucket"]),
                ("access key", values["s3_access_key"]),
                ("secret key", values["s3_secret_key"]),
            ) if not value
        ]
        if missing:
            raise ValueError("S3 storage needs: " + ", ".join(missing) + ".")
    new_state = {
        "ai_provider": provider,
        "ai_model": model,
        "default_prompt": prompt,
        "storage": storage,
        **values,
    }
    _write_json(SETTINGS_FILE, new_state)
    return new_state


# --- S3 (SigV4, standard library) -----------------------------------------------


def _s3_config(state: dict[str, Any] | None = None) -> dict[str, Any]:
    current = state or settings()
    values = {
        "endpoint": current["s3_endpoint"],
        "region": current["s3_region"] or "us-east-1",
        "bucket": current["s3_bucket"],
        "access_key": current["s3_access_key"],
        "secret_key": current["s3_secret_key"],
        "prefix": current["s3_prefix"],
        "path_style": bool(current["s3_path_style"]),
    }
    missing = [
        label for label, value in (
            ("endpoint", values["endpoint"]),
            ("bucket", values["bucket"]),
            ("access key", values["access_key"]),
            ("secret key", values["secret_key"]),
        ) if not value
    ]
    if missing:
        raise StorageError("S3 storage is not configured: " + ", ".join(missing) + ".")
    return values


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _s3_target(cfg: dict[str, Any], key: str) -> tuple[str, str]:
    parsed = urlparse(cfg["endpoint"])
    base_path = parsed.path.rstrip("/")
    quoted_key = quote(key, safe="/-_.~")
    if cfg["path_style"]:
        host = parsed.netloc
        path = f"{base_path}/{quote(cfg['bucket'], safe='')}/{quoted_key}"
    else:
        hostname = parsed.hostname or parsed.netloc
        port = f":{parsed.port}" if parsed.port else ""
        host = f"{cfg['bucket']}.{hostname}{port}"
        path = f"{base_path}/{quoted_key}"
    if not path.startswith("/"):
        path = "/" + path
    return host, path


def _s3_object_key(cfg: dict[str, Any], name: str) -> str:
    return f"{cfg['prefix']}/{name}" if cfg["prefix"] else name


def _s3_error(body: bytes, code: int) -> str:
    text = body.decode("utf-8", errors="replace")[:2000]
    match = re.search(r"<Message>(.*?)</Message>", text, re.DOTALL)
    detail = html.unescape(match.group(1)).strip() if match else ""
    if not detail:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                detail = str(parsed.get("message") or parsed.get("Message") or "")
        except ValueError:
            pass
    suffix = f": {_clean(detail, 180)}" if detail else "."
    return f"S3 returned HTTP {code}{suffix}"


def _s3_request(
    cfg: dict[str, Any], method: str, key: str, body: bytes | None = None
) -> bytes | None:
    _load_core_modules()
    host, path = _s3_target(cfg, key)
    payload = body if body is not None else b""
    payload_hash = _sha256_hex(payload)
    stamp = datetime.now(timezone.utc)
    amz_date = stamp.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = stamp.strftime("%Y%m%d")
    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if body is not None:
        headers["content-type"] = "application/json; charset=utf-8"
    signed_names = sorted(headers)
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in signed_names)
    signed_headers = ";".join(signed_names)
    canonical_request = "\n".join((
        method,
        path,
        "",
        canonical_headers,
        signed_headers,
        payload_hash,
    ))
    scope = f"{date_stamp}/{cfg['region']}/s3/aws4_request"
    string_to_sign = "\n".join((
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        _sha256_hex(canonical_request.encode("utf-8")),
    ))
    signing_key = _hmac(
        _hmac(
            _hmac(
                _hmac(("AWS4" + cfg["secret_key"]).encode("utf-8"), date_stamp),
                cfg["region"],
            ),
            "s3",
        ),
        "aws4_request",
    )
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    authorization = (
        f"AWS4-HMAC-SHA256 Credential={cfg['access_key']}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    send_headers = {
        "Host": host,
        "X-Amz-Content-Sha256": payload_hash,
        "X-Amz-Date": amz_date,
        "Authorization": authorization,
    }
    if body is not None:
        send_headers["Content-Type"] = "application/json; charset=utf-8"
    request = Request(
        f"https://{host}{path}" if cfg["endpoint"].startswith("https://")
        else f"http://{host}{path}",
        data=body,
        headers=send_headers,
        method=method,
    )
    try:
        with _open(request, 30) as response:
            return response.read(MAX_S3_BYTES)
    except HTTPError as exc:
        payload_err = exc.read(20_000)
        if exc.code == 404:
            return None
        raise StorageError(_s3_error(payload_err, exc.code)) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise StorageError(f"Could not reach S3 ({type(exc).__name__}).") from exc


def _storage_read(name: str) -> bytes | None:
    state = settings()
    if state["storage"] == "s3":
        cfg = _s3_config(state)
        return _s3_request(cfg, "GET", _s3_object_key(cfg, name))
    path = DATA_DIR / name
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StorageError(f"Could not read {path.name}: {exc}") from exc


def _storage_write(name: str, payload: bytes) -> None:
    state = settings()
    if state["storage"] == "s3":
        cfg = _s3_config(state)
        _s3_request(cfg, "PUT", _s3_object_key(cfg, name), payload)
        return
    path = DATA_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with _LOCK:
        temp.write_bytes(payload)
        try:
            temp.chmod(0o600)
        except OSError:
            pass
        temp.replace(path)


def _load_storage_json(name: str, default: Any) -> Any:
    raw = _storage_read(name)
    if raw is None:
        return default
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise StorageError(f"{name} is not valid JSON.") from exc


def _save_storage_json(name: str, payload: Any) -> None:
    _storage_write(
        name,
        (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"),
    )


def test_storage(payload: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Write, read and delete a probe object with the supplied settings."""
    current = settings()
    values = {
        "s3_endpoint": (payload or {}).get("s3_endpoint", current["s3_endpoint"]),
        "s3_region": (payload or {}).get("s3_region", current["s3_region"]),
        "s3_bucket": (payload or {}).get("s3_bucket", current["s3_bucket"]),
        "s3_access_key": (payload or {}).get("s3_access_key", current["s3_access_key"]),
        "s3_secret_key": (payload or {}).get("s3_secret_key", "") or current["s3_secret_key"],
        "s3_prefix": (payload or {}).get("s3_prefix", current["s3_prefix"]),
        "s3_path_style": (payload or {}).get("s3_path_style", current["s3_path_style"]),
    }
    try:
        validated = _validate_s3_values(values)
        cfg = _s3_config({**current, **validated})
    except ValueError as exc:
        return False, str(exc)
    probe = f"{cfg['prefix']}/.zerrkit-wiki-test" if cfg["prefix"] else ".zerrkit-wiki-test"
    marker = b"zerrkit wiki storage test"
    try:
        _s3_request(cfg, "PUT", probe, marker)
        data = _s3_request(cfg, "GET", probe)
        _s3_request(cfg, "DELETE", probe)
    except StorageError as exc:
        return False, str(exc)
    if data != marker:
        return False, "S3 write succeeded but the probe read back different data."
    return True, f"S3 storage OK: {cfg['endpoint']} / {cfg['bucket']}."


def migrate_local_to_s3() -> tuple[bool, str]:
    """Copy local pages/index into the configured bucket when it is empty."""
    state = settings()
    if state["storage"] != "s3":
        return False, "Switch storage to S3 first."
    cfg = _s3_config(state)
    pages_key = _s3_object_key(cfg, "pages.json")
    index_key = _s3_object_key(cfg, "index.json")
    existing = _s3_request(cfg, "GET", pages_key)
    if existing is not None:
        return False, "The bucket already has wiki pages; nothing was copied."
    pages = _read_json(PAGES_FILE, {"pages": []})
    index = _read_json(INDEX_FILE, {})
    _s3_request(cfg, "PUT", pages_key, json.dumps(pages, indent=2).encode("utf-8"))
    if index:
        _s3_request(cfg, "PUT", index_key, json.dumps(index, indent=2).encode("utf-8"))
    return True, "Copied local wiki pages to S3."


# --- pages ----------------------------------------------------------------------


def _normalize_page(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    page_id = _clean(raw.get("id"), 32)
    if not ID_RE.match(page_id):
        return None
    title = _clean(raw.get("title"), MAX_TITLE) or "Untitled"
    content = str(raw.get("content") or "")[:MAX_CONTENT]
    created = _clean(raw.get("created_at"), 40) or now()
    updated = _clean(raw.get("updated_at"), 40) or created
    return {
        "id": page_id,
        "title": title,
        "content": content,
        "created_at": created,
        "updated_at": updated,
    }


def load_pages() -> list[dict[str, Any]]:
    raw = _load_storage_json("pages.json", {"pages": []})
    items = raw.get("pages") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    pages: list[dict[str, Any]] = []
    for item in items[:MAX_PAGES]:
        page = _normalize_page(item)
        if page is not None:
            pages.append(page)
    return pages


def save_pages(pages: list[dict[str, Any]]) -> None:
    _save_storage_json("pages.json", {"version": 1, "pages": pages})


def find_page(page_id: str) -> dict[str, Any] | None:
    target = _clean(page_id, 32)
    for page in load_pages():
        if page["id"] == target:
            return page
    return None


def validate_page(payload: dict[str, Any], *, previous: str = "") -> dict[str, Any]:
    title = _clean(payload.get("title"), MAX_TITLE)
    if not title:
        raise ValueError("Enter a page title.")
    content = str(payload.get("content") or "")
    if len(content) > MAX_CONTENT:
        raise ValueError(f"Page content is limited to {MAX_CONTENT:,} characters.")
    pages = load_pages()
    existing = None
    if previous:
        existing = next((page for page in pages if page["id"] == previous), None)
        if existing is None:
            raise ValueError("That page no longer exists.")
    return {
        "id": existing["id"] if existing else secrets.token_hex(8),
        "title": title,
        "content": content,
        "created_at": str(existing["created_at"]) if existing else now(),
        "updated_at": now(),
    }


def upsert_page(payload: dict[str, Any], *, previous: str = "") -> tuple[dict[str, Any], str]:
    pages = load_pages()
    if not previous and len(pages) >= MAX_PAGES:
        raise ValueError(f"Page limit reached ({MAX_PAGES}).")
    page = validate_page(payload, previous=previous)
    kept = [item for item in pages if item["id"] != page["id"]]
    kept.append(page)
    kept.sort(key=lambda item: (str(item["updated_at"]), item["title"].casefold()), reverse=True)
    save_pages(kept)
    warning = ""
    try:
        compile_index(kept)
    except StorageError as exc:
        warning = f"Page saved, but the search index could not be rebuilt: {exc}"
    return page, warning


def delete_page(page_id: str) -> bool:
    target = _clean(page_id, 32)
    pages = load_pages()
    kept = [page for page in pages if page["id"] != target]
    if len(kept) == len(pages):
        return False
    save_pages(kept)
    try:
        compile_index(kept)
    except StorageError:
        pass
    return True


def sort_pages(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        pages,
        key=lambda page: (str(page["updated_at"]), page["title"].casefold()),
        reverse=True,
    )


# --- search index ---------------------------------------------------------------


def _tokens(text: Any) -> list[str]:
    return [token[:40] for token in re.findall(r"[^\W_]{2,}", str(text or "").casefold())]


def _page_scores(page: dict[str, Any]) -> dict[str, int]:
    scores: dict[str, int] = {}

    def add(text: Any, weight: int) -> None:
        for token in _tokens(text):
            scores[token] = scores.get(token, 0) + weight

    add(page["title"], 5)
    headings = "\n".join(
        line.lstrip("#").strip()
        for line in str(page["content"]).splitlines()
        if line.lstrip().startswith("#")
    )
    add(headings, 3)
    add(str(page["content"])[:MAX_INDEX_CHARS], 1)
    return scores


def build_index(pages: list[dict[str, Any]]) -> dict[str, Any]:
    terms: dict[str, dict[str, int]] = {}
    docs: dict[str, dict[str, Any]] = {}
    for page in pages:
        docs[page["id"]] = {
            "title": page["title"],
            "updated_at": page["updated_at"],
        }
        for token, score in _page_scores(page).items():
            terms.setdefault(token, {})[page["id"]] = score
    return {
        "version": 1,
        "built_at": now(),
        "count": len(pages),
        "ids": sorted(docs),
        "terms": terms,
        "docs": docs,
    }


def load_index() -> dict[str, Any]:
    raw = _load_storage_json("index.json", {})
    return raw if isinstance(raw, dict) else {}


def compile_index(pages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    items = load_pages() if pages is None else pages
    index = build_index(items)
    _save_storage_json("index.json", index)
    size = len(json.dumps(index, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return {
        "ok": True,
        "built_at": index["built_at"],
        "count": index["count"],
        "terms": len(index["terms"]),
        "bytes": size,
        "storage": storage_label(),
    }


def ensure_index(pages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    items = load_pages() if pages is None else pages
    index = load_index()
    if sorted(index.get("ids") or []) != sorted(page["id"] for page in items):
        compile_index(items)
        index = load_index()
    return index


def search(query: str, pages: list[dict[str, Any]], index: dict[str, Any]) -> list[str]:
    tokens = _tokens(query)
    if not tokens:
        return []
    terms = index.get("terms") if isinstance(index.get("terms"), dict) else {}
    scores: dict[str, float] = {}
    for token in tokens[:12]:
        seen = 0
        for term, docs in terms.items():
            if term == token:
                factor = 1.0
            elif term.startswith(token):
                factor = 0.5
            else:
                continue
            seen += 1
            if not isinstance(docs, dict):
                continue
            for page_id, score in docs.items():
                try:
                    value = float(score) * factor
                except (TypeError, ValueError):
                    continue
                scores[page_id] = scores.get(page_id, 0.0) + value
        if seen > 2000:
            break
    known = {page["id"] for page in pages}
    ranked = [(score, page_id) for page_id, score in scores.items() if page_id in known]
    ranked.sort(key=lambda pair: (-pair[0], pair[1]))
    return [page_id for _, page_id in ranked]


# --- Markdown -------------------------------------------------------------------


def _safe_url(value: str, *, image: bool = False) -> str:
    url = value.strip()
    if not url:
        return ""
    lowered = url.lower()
    if lowered.startswith(("http://", "https://", "mailto:")):
        return url
    if image and lowered.startswith("data:image/"):
        return url
    if url.startswith(("/", "./", "../", "#")):
        return url
    return ""


def _inline(text: str) -> str:
    escaped = html.escape(str(text or "").replace("\x00", ""), quote=True)
    stash: dict[str, str] = {}

    def keep(fragment: str) -> str:
        key = f"\x00{len(stash)}\x00"
        stash[key] = fragment
        return key

    escaped = re.sub(
        r"`([^`]+)`", lambda match: keep(f"<code>{match.group(1)}</code>"), escaped
    )
    escaped = re.sub(
        r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+&quot;([^&]*)&quot;)?\)",
        lambda match: _inline_image(match, keep),
        escaped,
    )
    escaped = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;([^&]*)&quot;)?\)",
        lambda match: _inline_link(match, keep),
        escaped,
    )
    escaped = re.sub(
        r"\*\*(.+?)\*\*", lambda match: keep(f"<strong>{match.group(1)}</strong>"), escaped
    )
    escaped = re.sub(
        r"__(.+?)__", lambda match: keep(f"<strong>{match.group(1)}</strong>"), escaped
    )
    escaped = re.sub(
        r"~~(.+?)~~", lambda match: keep(f"<del>{match.group(1)}</del>"), escaped
    )
    escaped = re.sub(
        r"(?<!\*)\*([^*\n]+)\*(?!\*)",
        lambda match: keep(f"<em>{match.group(1)}</em>"),
        escaped,
    )
    escaped = re.sub(
        r"(?<!\w)_([^_\n]+)_(?!\w)",
        lambda match: keep(f"<em>{match.group(1)}</em>"),
        escaped,
    )
    for _ in range(3):
        for key, fragment in stash.items():
            if key in escaped:
                escaped = escaped.replace(key, fragment)
    return escaped


def _inline_link(match: re.Match, keep) -> str:
    label = match.group(1)
    url = _safe_url(html.unescape(match.group(2)))
    title = match.group(3)
    if not url:
        return f"[{label}]({match.group(2)})"
    title_attr = f' title="{title}"' if title else ""
    return keep(
        f'<a href="{html.escape(url, quote=True)}"{title_attr} rel="noopener noreferrer"'
        f' target="_blank">{label}</a>'
    )


def _inline_image(match: re.Match, keep) -> str:
    alt = match.group(1)
    url = _safe_url(html.unescape(match.group(2)), image=True)
    title = match.group(3)
    if not url:
        return f"![{alt}]({match.group(2)})"
    title_attr = f' title="{title}"' if title else ""
    return keep(
        f'<img src="{html.escape(url, quote=True)}" alt="{alt}"{title_attr}'
        ' class="max-w-full rounded border border-base-300" loading="lazy">'
    )


_LIST_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_FENCE_RE = re.compile(r"^\s*```([A-Za-z0-9_+-]{0,20})\s*$")
_HR_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


def render_markdown(text: str) -> str:
    """Render safe HTML from Markdown; raw HTML is always escaped."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return _render_blocks(lines)


def _render_blocks(lines: list[str]) -> str:
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        fence = _FENCE_RE.match(line)
        if fence:
            code: list[str] = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith("```"):
                code.append(lines[index])
                index += 1
            index += 1
            language = f' class="language-{fence.group(1)}"' if fence.group(1) else ""
            out.append(
                f'<pre class="overflow-x-auto rounded-box bg-base-300 p-3 text-xs">'
                f"<code{language}>{html.escape(chr(10).join(code))}</code></pre>"
            )
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            level = min(len(heading.group(1)), 6)
            out.append(f"<h{level}>{_inline(heading.group(2).strip())}</h{level}>")
            index += 1
            continue
        if _HR_RE.match(line):
            out.append('<hr class="my-4 border-base-300">')
            index += 1
            continue
        if line.lstrip().startswith(">"):
            quoted: list[str] = []
            while index < len(lines) and lines[index].lstrip().startswith(">"):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[index]))
                index += 1
            out.append(
                '<blockquote class="my-3 border-l-4 border-base-300 pl-3 opacity-90">'
                + _render_blocks(quoted)
                + "</blockquote>"
            )
            continue
        if (
            "|" in line and index + 1 < len(lines)
            and _TABLE_SEP_RE.match(lines[index + 1])
        ):
            table, index = _render_table(lines, index)
            out.append(table)
            continue
        if _LIST_RE.match(line):
            items: list[tuple[int, bool, str]] = []
            while index < len(lines):
                item = _LIST_RE.match(lines[index])
                if item:
                    items.append((
                        len(item.group(1).replace("\t", "    ")),
                        item.group(2)[0].isdigit(),
                        item.group(3).strip(),
                    ))
                    index += 1
                elif lines[index].startswith(("  ", "\t")) and items:
                    previous_indent, ordered, previous = items[-1]
                    items[-1] = (previous_indent, ordered, previous + " " + lines[index].strip())
                    index += 1
                else:
                    break
            out.append(_render_list(items))
            continue
        paragraph: list[str] = [line.strip()]
        index += 1
        while index < len(lines):
            candidate = lines[index]
            if not candidate.strip() or _starts_block(candidate, lines, index):
                break
            paragraph.append(candidate.strip())
            index += 1
        out.append(f"<p>{_inline(' '.join(paragraph))}</p>")
    return "\n".join(out)


def _starts_block(line: str, lines: list[str], index: int) -> bool:
    if _FENCE_RE.match(line) or _HEADING_RE.match(line) or _HR_RE.match(line):
        return True
    if line.lstrip().startswith(">") or _LIST_RE.match(line):
        return True
    if "|" in line and index + 1 < len(lines) and _TABLE_SEP_RE.match(lines[index + 1]):
        return True
    return False


def _render_table(lines: list[str], index: int) -> tuple[str, int]:
    def cells(row: str) -> list[str]:
        row = row.strip().strip("|")
        return [cell.strip() for cell in row.split("|")]

    header = cells(lines[index])
    index += 2
    rows: list[list[str]] = []
    while index < len(lines) and "|" in lines[index] and lines[index].strip():
        rows.append(cells(lines[index]))
        index += 1
    head = "".join(f"<th>{_inline(cell)}</th>" for cell in header)
    body = "".join(
        "<tr>" + "".join(f"<td>{_inline(cell)}</td>" for cell in row) + "</tr>"
        for row in rows
    )
    table = (
        '<div class="overflow-x-auto"><table class="table table-sm w-full">'
        f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"
    )
    return table, index


def _render_list(items: list[tuple[int, bool, str]]) -> str:
    if not items:
        return ""

    def build(group: list[tuple[int, bool, str]], start: int = 0) -> tuple[str, int]:
        base = group[start][0]
        tag = "ol" if group[start][1] else "ul"
        parts = [f"<{tag}>"]
        position = start
        while position < len(group):
            indent, _ordered, text = group[position]
            if indent < base:
                break
            nested: list[tuple[int, bool, str]] = []
            scan = position + 1
            while scan < len(group) and group[scan][0] > base:
                nested.append(group[scan])
                scan += 1
            item = f"<li>{_inline(text)}"
            if nested:
                inner, _ = build(nested, 0)
                item += inner
            item += "</li>"
            parts.append(item)
            position = scan
        parts.append(f"</{tag}>")
        return "".join(parts), position

    rendered, _ = build(items)
    return rendered


# --- AI -------------------------------------------------------------------------


def _ai_provider_state(provider: str) -> dict[str, Any]:
    _load_core_modules()
    fallback = {
        "provider": provider, "label": provider, "base_url": "",
        "has_key": False, "masked_key": "", "pricing": False,
    }
    if _ai_manager is None:
        return fallback
    try:
        info = _ai_manager.get_provider(provider) or _ai_manager.providers()[0]
        config = _ai_manager.config(str(info["key"]))
    except Exception:
        return fallback
    return {
        "provider": str(info["key"]),
        "label": str(info["label"]),
        "base_url": str(config.get("base_url") or ""),
        "has_key": bool(config.get("has_key")),
        "masked_key": str(config.get("masked_key") or ""),
        "pricing": bool(config.get("pricing")),
    }


def ai_provider_state(provider: str) -> dict[str, Any]:
    return _ai_provider_state(provider)


def _ai_key(provider: str) -> str:
    _load_core_modules()
    if _core_db is None:
        return ""
    try:
        row = _core_db.get_ai_key(provider) or {}
    except Exception:
        return ""
    return str(row.get("api_key") or "")


def ai_ready() -> bool:
    state = settings()
    if not state["ai_model"]:
        return False
    return bool(_ai_provider_state(state["ai_provider"])["has_key"])


def providers() -> list[dict[str, str]]:
    _load_core_modules()
    if _ai_manager is None:
        return [
            {"key": "openrouter", "label": "OpenRouter"},
            {"key": "openai_compatible", "label": "OpenAI-compatible"},
        ]
    try:
        return [
            {"key": str(item["key"]), "label": str(item["label"])}
            for item in _ai_manager.providers()
        ]
    except Exception:
        return [{"key": "openrouter", "label": "OpenRouter"}]


def model_catalogue(provider: str, *, force: bool = False) -> dict[str, Any]:
    _load_core_modules()
    if _ai_manager is None:
        return {"ok": False, "error": "AI Manager unavailable.", "models": []}
    try:
        return _ai_manager.fetch_models(provider, force=force)
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Could not load models ({type(exc).__name__}).",
            "models": [],
        }


def enhance(content: str, run_prompt: str = "") -> dict[str, Any]:
    """Rewrite Markdown with the configured AI model; returns the new text."""
    text = str(content or "")
    if not text.strip():
        return {"ok": False, "error": "Write some Markdown first."}
    if len(text) > MAX_CONTENT:
        return {"ok": False, "error": "The page is too long to send in one request."}
    if len(text) > MAX_AI_CONTENT:
        return {
            "ok": False,
            "error": f"AI edits are limited to {MAX_AI_CONTENT:,} characters; split this page into smaller pages.",
        }
    state = settings()
    if not state["ai_model"]:
        return {"ok": False, "error": "Choose an AI model in Wiki settings first."}
    provider = state["ai_provider"]
    provider_state = _ai_provider_state(provider)
    key = _ai_key(provider)
    if not provider_state["has_key"] or not key:
        return {
            "ok": False,
            "error": "No API key saved in the AI Manager for that provider. Add one at /ai.",
        }
    if not provider_state["base_url"]:
        return {"ok": False, "error": "The AI provider has no base URL configured."}
    instruction = _clean(run_prompt, MAX_PROMPT) or state["default_prompt"] or DEFAULT_PROMPT
    user_prompt = (
        "Instruction:\n" + instruction + "\n\n"
        "Markdown page:\n" + text
    )
    output, error = _chat_completion(
        provider_state["base_url"], key, state["ai_model"], user_prompt, len(text)
    )
    if output is None:
        return {"ok": False, "error": error}
    return {
        "ok": True,
        "content": output,
        "model": state["ai_model"],
        "provider": provider_state["label"],
    }


def _chat_completion(
    base_url: str, api_key: str, model: str, user_prompt: str, content_chars: int
) -> tuple[str | None, str]:
    endpoint = base_url.rstrip("/") + "/chat/completions"
    max_tokens = min(8000, max(800, content_chars // 3 + 400))
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a technical documentation editor. Follow the instruction "
                    "and return only the finished Markdown page. Do not wrap the whole "
                    "answer in a code fence and do not add commentary."
                ),
            },
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
        "max_tokens": max_tokens,
    }
    request = Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ZerrtikaHostControlPanel/1.0",
        },
        method="POST",
    )
    _load_core_modules()
    try:
        with _open(request, AI_TIMEOUT) as response:
            raw = response.read(5_000_000)
    except HTTPError as exc:
        body = exc.read(20_000)
        detail = ""
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
            message = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(message, dict):
                detail = str(message.get("message") or "")
            elif message:
                detail = str(message)
        except (ValueError, UnicodeDecodeError):
            detail = ""
        suffix = f": {_clean(detail, 160)}" if detail else "."
        return None, f"The AI provider returned HTTP {exc.code}{suffix}"
    except (URLError, TimeoutError, OSError) as exc:
        return None, f"Could not reach the AI provider ({type(exc).__name__})."
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        choices = parsed.get("choices") if isinstance(parsed, dict) else None
        content = choices[0]["message"]["content"] if choices else ""
    except (ValueError, KeyError, IndexError, TypeError, UnicodeDecodeError):
        return None, "The AI provider did not return a usable completion."
    output = str(content or "").strip()
    if output.startswith("```"):
        lines = output.splitlines()
        lines = lines[1:]
        while lines and lines[-1].strip() == "```":
            lines.pop()
        output = "\n".join(lines).strip()
    if not output:
        return None, "The AI returned an empty page."
    return output[:MAX_CONTENT], ""


def estimate_cost(model: dict[str, Any], content_chars: int = 8000) -> float | None:
    in_price = model.get("input")
    out_price = model.get("output")
    if in_price is None or out_price is None:
        return None
    input_tokens = AI_INPUT_TOKEN_ESTIMATE + max(content_chars, 0) // 4
    output_tokens = max(content_chars, 0) // 4
    try:
        return (
            float(in_price) * input_tokens / 1_000_000
            + float(out_price) * output_tokens / 1_000_000
        )
    except (TypeError, ValueError):
        return None


def suggest_models(
    models: list[dict[str, Any]], content_chars: int = 8000
) -> list[dict[str, Any]]:
    chat_models = [
        model for model in models
        if model.get("input") is not None and model.get("output") is not None
        and not any(hint in str(model.get("id") or "").lower() for hint in _NON_CHAT_HINTS)
    ]
    if not chat_models:
        return [
            {
                "kind": kind, "label": label,
                "model": {"id": model_id, "name": model_id,
                          "input": None, "output": None},
                "note": note, "basis": "curated", "cost": None,
            }
            for kind, label, model_id, note in CURATED_SUGGESTIONS
        ]
    by_id = {str(model.get("id")): model for model in chat_models}
    suggestions: list[dict[str, Any]] = []
    used: set[str] = set()
    for kind, label, model_id, note in CURATED_SUGGESTIONS:
        model = by_id.get(model_id)
        if model is None:
            continue
        suggestions.append({
            "kind": kind, "label": label, "model": model, "note": note,
            "basis": "curated", "cost": estimate_cost(model, content_chars),
        })
        used.add(model_id)
    remaining = sorted(
        (model for model in chat_models if str(model.get("id")) not in used),
        key=lambda model: estimate_cost(model, content_chars) or 0.0,
    )
    if remaining:
        picks = [
            ("budget", "Budget", remaining[0],
             "Lowest priced chat model in your AI Manager catalogue."),
            ("general", "General", remaining[len(remaining) // 2],
             "Mid-priced model in your AI Manager catalogue."),
            ("accurate", "Most accurate", remaining[-1],
             "Highest priced model in your AI Manager catalogue; top-tier quality."),
        ]
        for kind, label, model, note in picks:
            if any(item["kind"] == kind for item in suggestions):
                continue
            suggestions.append({
                "kind": kind, "label": label, "model": model, "note": note,
                "basis": "catalogue", "cost": estimate_cost(model, content_chars),
            })
    return suggestions


def format_cost(value: float | None) -> str:
    if value is None:
        return "\u2014"
    if value == 0:
        return "$0"
    if value < 0.000001:
        return f"${value:.8f}"
    return f"${value:.6f}"
