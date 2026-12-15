"""Storage, metadata fetching and the search index for the Bookmarks plugin.

Everything that must survive a marketplace update lives in
``runtime/plugin_data/bookmarks/`` at the app root (``ZBCP_DATA_DIR``
overrides it): ``bookmarks.json``, ``settings.json`` and ``index.json``.
The plugin never stores an AI key: it reads the endpoint and key from the core
AI Manager, and page scraping goes through the core ``spider`` module when a
Spider API key is configured and the setting is switched on.

Only fixed HTTPS endpoints are called. A bookmark URL is validated as a plain
``http(s)`` URL; request text never becomes a command or a filesystem path.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import secrets
import sys
import threading
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request

HERE = Path(__file__).resolve().parent
_APP_ROOT = HERE.parent.parent
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else _APP_ROOT / "runtime"
) / "plugin_data" / "bookmarks"
BOOKMARKS_FILE = DATA_DIR / "bookmarks.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
INDEX_FILE = DATA_DIR / "index.json"

_LOCK = threading.RLock()

MAX_BOOKMARKS = 5000
MAX_URL = 2048
MAX_TITLE = 200
MAX_DESCRIPTION = 2000
MAX_TAGS = 24
MAX_TAG = 32
MAX_CATEGORY = 40
MAX_CATEGORIES = 24
INDEX_VERSION = 2
MAX_ICON = 300_000
MAX_HTML_BYTES = 1_500_000
MAX_AI_CHARS = 12_000
AI_INPUT_TOKEN_ESTIMATE = 700  # system prompt + URL and JSON envelope
AI_OUTPUT_TOKEN_ESTIMATE = 1600  # answer plus the reasoning budget of thinking models
AI_TIMEOUT = 90

ID_RE = re.compile(r"^[a-f0-9]{16}$")
CSS_CLASS_RE = re.compile(r"^[A-Za-z0-9_ -]{1,120}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,139}$")
DATA_ICON_RE = re.compile(r"^data:image/(png|jpeg|gif|webp|svg\+xml);base64,[A-Za-z0-9+/=\s]+$")
ICON_TYPES = ("none", "url", "css", "file")
SORTS = ("updated", "created", "title")

DEFAULT_SETTINGS = {
    "ai_provider": "openrouter",
    "ai_model": "",
    "use_spider": True,
}

# --- core module imports --------------------------------------------------------

# The panel loads this file through importlib while the control panel folder is
# already on sys.path. The fallback covers a direct import from a source
# checkout, where the plugin sits beside a sibling ``core/`` repository.
_ai_manager: Any = None
_core_db: Any = None
_spider: Any = None
_http_client: Any = None


def _load_core_modules() -> None:
    global _ai_manager, _core_db, _spider, _http_client
    if _ai_manager is not None:
        return
    try:
        import ai as ai_module  # type: ignore
        import db as db_module  # type: ignore
        import http_client as http_module  # type: ignore
        import spider as spider_module  # type: ignore
    except ImportError:
        candidate = None
        for parent in HERE.parents:
            for option in (parent / "control_panel", parent / "core" / "control_panel"):
                if (option / "ai.py").is_file() and (option / "spider.py").is_file():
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
            import spider as spider_module  # type: ignore
        except ImportError:
            return
    _ai_manager, _core_db, _spider, _http_client = (
        ai_module, db_module, spider_module, http_module,
    )


def core_available() -> bool:
    _load_core_modules()
    return _ai_manager is not None and _core_db is not None


def _open(request: Request, timeout: float):
    """Open a request with the core CA-aware helper, or stdlib as a fallback."""
    _load_core_modules()
    if _http_client is not None:
        return _http_client.urlopen(request, timeout)
    from urllib.request import urlopen  # pragma: no cover - core normally loads
    return urlopen(request, timeout=timeout)


# --- small helpers ---------------------------------------------------------------


def _clean(value: Any, limit: int = 500) -> str:
    return str(value or "").strip()[:limit]


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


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


def normalize_tags(value: Any) -> list[str]:
    """Normalize a tag list or comma-separated string, deduplicated by case."""
    if isinstance(value, str):
        parts = re.split(r"[,\n]", value)
    elif isinstance(value, (list, tuple)):
        parts = [str(item) for item in value]
    else:
        parts = []
    tags: list[str] = []
    seen: set[str] = set()
    for part in parts:
        tag = re.sub(r"\s+", " ", str(part or "").strip().lstrip("#")).strip()
        if not tag:
            continue
        tag = tag[:MAX_TAG]
        folded = tag.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        tags.append(tag)
        if len(tags) >= MAX_TAGS:
            break
    return tags


def normalize_category(value: Any) -> str:
    """Normalize one optional category label (blank means uncategorized)."""
    text = re.sub(r"\s+", " ", str(value or "").strip())
    text = text.strip(" \t\r\n'\"`")
    return text[:MAX_CATEGORY]


def validate_url(value: Any) -> str:
    text = _clean(value, MAX_URL + 1)
    if not text:
        raise ValueError("Enter a URL.")
    if len(text) > MAX_URL:
        raise ValueError("That URL is too long.")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Enter a full http:// or https:// URL.")
    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not supported.")
    return text


def host_label(url: str) -> str:
    try:
        return urlparse(url).hostname or url
    except ValueError:
        return url


# --- bookmarks -------------------------------------------------------------------


def _normalize_icon(icon_type: Any, icon: Any) -> tuple[str, str]:
    kind = _clean(icon_type, 10).lower() or "none"
    if kind not in ICON_TYPES:
        kind = "none"
    value = str(icon or "")[:MAX_ICON]
    if kind == "none":
        return "none", ""
    if kind == "css":
        value = _clean(value, 120)
        if not value or not CSS_CLASS_RE.match(value):
            raise ValueError("A CSS icon class may use letters, digits, spaces, dash and underscore.")
        return kind, value
    if kind == "file":
        if not DATA_ICON_RE.match(value.strip()):
            raise ValueError("Upload a PNG, JPEG, GIF, WebP or SVG image under 200 KB.")
        return kind, value.strip()
    value = value.strip()
    if value.startswith("data:image/"):
        if not DATA_ICON_RE.match(value):
            raise ValueError("That inline image data is not supported.")
        return "file", value
    if not value:
        return "none", ""
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("An icon URL must start with http:// or https://.")
    return "url", value


def _normalize_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    try:
        url = validate_url(raw.get("url"))
    except ValueError:
        return None
    entry_id = _clean(raw.get("id"), 32)
    if not ID_RE.match(entry_id):
        entry_id = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    title = _clean(raw.get("title"), MAX_TITLE) or host_label(url)
    description = _clean(raw.get("description"), MAX_DESCRIPTION)
    tags = normalize_tags(raw.get("tags"))
    category = normalize_category(raw.get("category"))
    try:
        icon_type, icon = _normalize_icon(raw.get("icon_type"), raw.get("icon"))
    except ValueError:
        icon_type, icon = "none", ""
    created = _clean(raw.get("created_at"), 40) or now()
    updated = _clean(raw.get("updated_at"), 40) or created
    return {
        "id": entry_id,
        "url": url,
        "title": title,
        "description": description,
        "category": category,
        "tags": tags,
        "icon_type": icon_type,
        "icon": icon,
        "created_at": created,
        "updated_at": updated,
        "source": _clean(raw.get("source"), 20) or "manual",
    }


def load_bookmarks() -> list[dict[str, Any]]:
    raw = _read_json(BOOKMARKS_FILE, {"bookmarks": []})
    items = raw.get("bookmarks") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    result: list[dict[str, Any]] = []
    for item in items[:MAX_BOOKMARKS]:
        entry = _normalize_entry(item)
        if entry is not None:
            result.append(entry)
    return result


def save_bookmarks(entries: list[dict[str, Any]]) -> None:
    _write_json(BOOKMARKS_FILE, {"version": 1, "bookmarks": entries})


def find(bookmark_id: str) -> dict[str, Any] | None:
    target = _clean(bookmark_id, 32)
    for entry in load_bookmarks():
        if entry["id"] == target:
            return entry
    return None


def validate(payload: dict[str, Any], *, previous: str = "") -> dict[str, Any]:
    """Validate a create/edit payload and return a normalized entry."""
    url = validate_url(payload.get("url"))
    title = _clean(payload.get("title"), MAX_TITLE) or host_label(url)
    description = _clean(payload.get("description"), MAX_DESCRIPTION)
    tags = normalize_tags(payload.get("tags"))
    icon_type, icon = _normalize_icon(payload.get("icon_type"), payload.get("icon"))
    entries = load_bookmarks()
    existing = None
    if previous:
        existing = next((item for item in entries if item["id"] == previous), None)
        if existing is None:
            raise ValueError("That bookmark no longer exists.")
    proposed = normalize_category(payload.get("category"))
    category = proposed
    current_category = str(existing.get("category") or "") if existing else ""
    if proposed and current_category and proposed.casefold() == current_category.casefold():
        category = current_category
    elif proposed:
        other_entries = [
            item for item in entries
            if existing is None or item["id"] != existing["id"]
        ]
        known = {label for label, _ in all_categories(other_entries)}
        match = next((label for label in known if label.casefold() == proposed.casefold()), "")
        if match:
            category = match
        elif len(known) >= MAX_CATEGORIES:
            raise ValueError(
                f"Category limit reached ({MAX_CATEGORIES}). Reuse an existing category or remove one."
            )
    created = str(existing["created_at"]) if existing else now()
    return {
        "id": existing["id"] if existing else secrets.token_hex(8),
        "url": url,
        "title": title,
        "description": description,
        "category": category,
        "tags": tags,
        "icon_type": icon_type,
        "icon": icon,
        "created_at": created,
        "updated_at": now(),
        "source": _clean(payload.get("source"), 20) or (
            existing["source"] if existing else "manual"
        ),
    }


def upsert(payload: dict[str, Any], *, previous: str = "") -> dict[str, Any]:
    entries = load_bookmarks()
    existing = None
    if previous:
        existing = next((item for item in entries if item["id"] == previous), None)
    if existing is None and not previous and len(entries) >= MAX_BOOKMARKS:
        raise ValueError(f"Bookmark limit reached ({MAX_BOOKMARKS}).")
    entry = validate(payload, previous=previous)
    kept = [item for item in entries if item["id"] != entry["id"]]
    kept.append(entry)
    kept.sort(key=lambda item: (str(item["created_at"]), item["title"].casefold()), reverse=True)
    save_bookmarks(kept)
    compile_index(kept)
    return entry


def delete(bookmark_id: str) -> bool:
    target = _clean(bookmark_id, 32)
    entries = load_bookmarks()
    kept = [item for item in entries if item["id"] != target]
    if len(kept) == len(entries):
        return False
    save_bookmarks(kept)
    compile_index(kept)
    return True


def all_tags() -> list[tuple[str, int]]:
    counts: dict[str, tuple[str, int]] = {}
    for entry in load_bookmarks():
        for tag in entry["tags"]:
            key = tag.casefold()
            label, count = counts.get(key, (tag, 0))
            counts[key] = (label, count + 1)
    return sorted(counts.values(), key=lambda item: item[0].casefold())


def all_categories(entries: list[dict[str, Any]] | None = None) -> list[tuple[str, int]]:
    counts: dict[str, tuple[str, int]] = {}
    items = load_bookmarks() if entries is None else entries
    for entry in items:
        label = str(entry.get("category") or "").strip()
        if not label:
            continue
        key = label.casefold()
        existing_label, count = counts.get(key, (label, 0))
        counts[key] = (existing_label, count + 1)
    return sorted(counts.values(), key=lambda item: item[0].casefold())


def resolve_ai_category(
    value: Any, entries: list[dict[str, Any]] | None = None
) -> tuple[str, str]:
    """Map an AI-proposed category to an existing one or create a new one.

    Returns ``(category, warning)``. When the category cap is reached the
    bookmark is left uncategorized rather than growing the list further.
    """
    items = load_bookmarks() if entries is None else entries
    proposed = normalize_category(value)
    if not proposed:
        return "", ""
    labels = [label for label, _ in all_categories(items)]
    for label in labels:
        if label.casefold() == proposed.casefold():
            return label, ""
    if len(labels) >= MAX_CATEGORIES:
        return "", (
            f"Category limit reached ({MAX_CATEGORIES}); bookmark left uncategorized."
        )
    return proposed, ""


def sort_entries(entries: list[dict[str, Any]], sort: str, direction: str) -> list[dict[str, Any]]:
    key_name = sort if sort in SORTS else "updated"
    reverse = str(direction or "desc").lower() != "asc"
    if key_name == "title":
        return sorted(
            entries,
            key=lambda item: (str(item["title"]).casefold(), str(item["url"]).casefold()),
            reverse=reverse,
        )
    field = "created_at" if key_name == "created" else "updated_at"
    return sorted(
        entries,
        key=lambda item: (str(item[field]), str(item["title"]).casefold()),
        reverse=reverse,
    )


# --- search index ----------------------------------------------------------------


def _tokens(text: Any) -> list[str]:
    return [token[:40] for token in re.findall(r"[^\W_]{2,}", str(text or "").casefold())]


def _doc_scores(entry: dict[str, Any]) -> dict[str, int]:
    scores: dict[str, int] = {}

    def add(text: Any, weight: int) -> None:
        for token in _tokens(text):
            scores[token] = scores.get(token, 0) + weight

    add(entry["title"], 5)
    add(str(entry.get("category") or ""), 4)
    add(" ".join(entry["tags"]), 4)
    add(entry["description"], 2)
    add(entry["url"], 1)
    add(host_label(entry["url"]), 2)
    return scores


def build_index(entries: list[dict[str, Any]]) -> dict[str, Any]:
    terms: dict[str, dict[str, int]] = {}
    docs: dict[str, dict[str, Any]] = {}
    for entry in entries:
        docs[entry["id"]] = {
            "title": entry["title"],
            "url": entry["url"],
            "category": str(entry.get("category") or ""),
            "tags": entry["tags"],
        }
        for token, score in _doc_scores(entry).items():
            terms.setdefault(token, {})[entry["id"]] = score
    return {
        "version": INDEX_VERSION,
        "built_at": now(),
        "count": len(entries),
        "ids": sorted(docs),
        "terms": terms,
        "docs": docs,
    }


def load_index() -> dict[str, Any]:
    raw = _read_json(INDEX_FILE, {})
    return raw if isinstance(raw, dict) else {}


def compile_index(entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Rebuild and store the search index, returning its stats."""
    items = load_bookmarks() if entries is None else entries
    index = build_index(items)
    _write_json(INDEX_FILE, index)
    try:
        size = INDEX_FILE.stat().st_size
    except OSError:
        size = 0
    return {
        "ok": True,
        "built_at": index["built_at"],
        "count": index["count"],
        "terms": len(index["terms"]),
        "bytes": size,
    }


def ensure_index(entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    items = load_bookmarks() if entries is None else entries
    index = load_index()
    if (
        index.get("version") != INDEX_VERSION
        or sorted(index.get("ids") or []) != sorted(item["id"] for item in items)
    ):
        compile_index(items)
        index = load_index()
    return index


def search(query: str, entries: list[dict[str, Any]], index: dict[str, Any]) -> list[str]:
    """Rank bookmark ids for a query using exact and prefix term matches."""
    tokens = _tokens(query)
    if not tokens:
        return []
    terms = index.get("terms") if isinstance(index.get("terms"), dict) else {}
    scores: dict[str, float] = {}
    for token in tokens[:12]:
        matched: set[str] = set()
        for term, docs in terms.items():
            if term == token:
                factor = 1.0
            elif term.startswith(token):
                factor = 0.5
            else:
                continue
            matched.add(term)
            if not isinstance(docs, dict):
                continue
            for bookmark_id, score in docs.items():
                try:
                    value = float(score) * factor
                except (TypeError, ValueError):
                    continue
                scores[bookmark_id] = scores.get(bookmark_id, 0.0) + value
        if len(matched) > 2000:  # pathological index; keep the request bounded
            break
    known = {entry["id"] for entry in entries}
    ranked = [
        (score, bookmark_id)
        for bookmark_id, score in scores.items()
        if bookmark_id in known
    ]
    ranked.sort(key=lambda pair: (-pair[0], pair[1]))
    return [bookmark_id for _, bookmark_id in ranked]


# --- plugin settings --------------------------------------------------------------


def load_settings() -> dict[str, Any]:
    raw = _read_json(SETTINGS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    provider = _clean(raw.get("ai_provider"), 32) or str(DEFAULT_SETTINGS["ai_provider"])
    model = _clean(raw.get("ai_model"), 140)
    use_spider = raw.get("use_spider", DEFAULT_SETTINGS["use_spider"])
    if not isinstance(use_spider, bool):
        use_spider = str(use_spider).strip().lower() in {"1", "true", "yes", "on"}
    return {
        "ai_provider": provider,
        "ai_model": model,
        "use_spider": use_spider,
    }


def save_settings(
    ai_provider: str, ai_model: str, use_spider: bool
) -> dict[str, Any]:
    _load_core_modules()
    provider = _clean(ai_provider, 32) or str(DEFAULT_SETTINGS["ai_provider"])
    allowed = (
        {str(item["key"]) for item in _ai_manager.providers()}
        if _ai_manager is not None else {"openrouter", "openai_compatible"}
    )
    if provider not in allowed:
        raise ValueError("Choose a provider configured in the AI Manager.")
    model = _clean(ai_model, 140)
    if model and not MODEL_RE.match(model):
        raise ValueError("The model id may use letters, digits, dot, dash, underscore, slash, colon, at and plus.")
    state = {
        "ai_provider": provider,
        "ai_model": model,
        "use_spider": bool(use_spider),
    }
    _write_json(SETTINGS_FILE, state)
    return state


def ai_provider_state(provider: str) -> dict[str, Any]:
    """Endpoint, key presence and label from the core AI Manager."""
    _load_core_modules()
    fallback = {
        "provider": provider, "label": provider, "base_url": "",
        "has_key": False, "masked_key": "", "pricing": False,
    }
    if _ai_manager is None:
        return fallback
    try:
        info = _ai_manager.get_provider(provider) or _ai_manager.providers()[0]
        cfg = _ai_manager.config(str(info["key"]))
    except Exception:
        return fallback
    return {
        "provider": str(info["key"]),
        "label": str(info["label"]),
        "base_url": str(cfg.get("base_url") or ""),
        "has_key": bool(cfg.get("has_key")),
        "masked_key": str(cfg.get("masked_key") or ""),
        "pricing": bool(cfg.get("pricing")),
    }


def ai_ready() -> bool:
    state = load_settings()
    if not state["ai_model"]:
        return False
    return bool(ai_provider_state(state["ai_provider"])["has_key"])


def providers() -> list[dict[str, str]]:
    """AI providers from the core AI Manager, or a safe fallback."""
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
    """Models and prices from the AI Manager (cached for a few minutes)."""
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


def ai_key(provider: str) -> str:
    _load_core_modules()
    if _core_db is None:
        return ""
    try:
        row = _core_db.get_ai_key(provider) or {}
    except Exception:
        return ""
    return str(row.get("api_key") or "")


def spider_state() -> dict[str, Any]:
    _load_core_modules()
    if _spider is None:
        return {"configured": False, "masked_key": "", "return_format": "markdown",
                "timeout": 30, "readability": True, "cache": True, "max_chars": 20000}
    try:
        return _spider.config()
    except Exception:
        return {"configured": False, "masked_key": "", "return_format": "markdown",
                "timeout": 30, "readability": True, "cache": True, "max_chars": 20000}


# --- page metadata ----------------------------------------------------------------


class _MetaParser(HTMLParser):
    """Collect title, meta tags, icon link and a text fallback from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.metas: dict[str, list[str]] = {}
        self.icon = ""
        # Declared icon links ordered by preference: plain icon first, then
        # shortcut/apple-touch, then any other rel that mentions "icon".
        self.icons: list[tuple[int, str]] = []
        self.text_parts: list[str] = []
        self._in_title = False
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value for key, value in attrs if key}
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (
                values.get("property") or values.get("name") or values.get("itemprop") or ""
            ).strip().lower()
            content = str(values.get("content") or "").strip()
            if key and content:
                self.metas.setdefault(key, []).append(content)
        elif tag == "link":
            rel = str(values.get("rel") or "").strip().lower()
            href = str(values.get("href") or "").strip()
            if href and "icon" in rel:
                if not self.icon:
                    self.icon = href
                if rel in {"icon", "shortcut icon"}:
                    priority = 0
                elif "apple-touch-icon" in rel or "mask-icon" in rel:
                    priority = 1
                else:
                    priority = 2
                self.icons.append((priority, href))
        elif tag in {"script", "style", "noscript", "template"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        elif tag in {"script", "style", "noscript", "template"} and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        text = re.sub(r"\s+", " ", data).strip()
        if not text:
            return
        if self._in_title:
            self.title += (" " if self.title else "") + text
        elif not self._skip_depth:
            self.text_parts.append(text)

    def first(self, *keys: str) -> str:
        for key in keys:
            values = self.metas.get(key)
            if values:
                return _clean(values[0], MAX_DESCRIPTION)
        return ""

    def text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.text_parts)).strip()

    def icon_candidates(self) -> list[str]:
        ordered = sorted(enumerate(self.icons), key=lambda pair: (pair[1][0], pair[0]))
        return [href for _, (_, href) in ordered]


def _icon_available(url: str, timeout: float = 5.0) -> bool:
    """Report whether an icon URL actually resolves (not a 404 page)."""
    headers = {
        "User-Agent": "ZerrtikaHostControlPanel/1.0 (+bookmarks)",
        "Accept": "image/*,*/*;q=0.8",
    }
    for method in ("HEAD", "GET"):
        request = Request(url, headers=headers, method=method)
        try:
            with _open(request, timeout) as response:
                if method == "GET":
                    response.read(1)
                return 200 <= int(getattr(response, "status", 200)) < 400
        except HTTPError as exc:
            # Some servers reject HEAD with 403/405; retry with a GET probe.
            if method == "HEAD" and exc.code in {403, 405, 501}:
                continue
            return False
        except (URLError, TimeoutError, OSError):
            return False
    return False


def _first_working_icon(candidates: list[str], page_url: str) -> str:
    """Return the first icon URL that resolves, checking favicon.ico last."""
    parsed_page = urlparse(page_url)
    fallback = f"{parsed_page.scheme}://{parsed_page.netloc}/favicon.ico"
    urls: list[str] = []
    for raw in candidates:
        if not raw:
            continue
        if raw.startswith("data:image/"):
            return raw
        absolute = urljoin(page_url, raw)
        if urlparse(absolute).scheme in {"http", "https"} and absolute not in urls:
            urls.append(absolute)
    if fallback not in urls:
        urls.append(fallback)
    for candidate in urls:
        if _icon_available(candidate):
            return candidate
    return ""


def _icon_for_url(page_url: str, html_text: str = "") -> tuple[str, str]:
    """Pick a working icon URL for a page, parsing its HTML when needed."""
    if not html_text:
        try:
            html_text, _ = _http_get(page_url)
        except (HTTPError, URLError, TimeoutError, OSError):
            html_text = ""
    parser = _MetaParser()
    if html_text:
        try:
            parser.feed(html_text)
            parser.close()
        except Exception:
            pass
    chosen = _first_working_icon(parser.icon_candidates(), page_url)
    if not chosen:
        return "none", ""
    if chosen.startswith("data:image/"):
        try:
            return _normalize_icon("file", chosen)
        except ValueError:
            return "none", ""
    return "url", chosen


def _html_metadata(html_text: str, url: str, source: str) -> dict[str, Any]:
    parser = _MetaParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    title = (
        parser.first("og:title", "twitter:title", "title")
        or _clean(parser.title, MAX_TITLE)
        or host_label(url)
    )
    description = parser.first(
        "og:description", "description", "twitter:description", "summary"
    )
    if not description:
        description = _clean(parser.text(), 280)
    keywords: list[str] = []
    for key in ("keywords", "news_keywords", "article:tag"):
        for value in parser.metas.get(key, []):
            keywords.extend(re.split(r"[,;]", value))
    tags = normalize_tags(keywords)[:8]
    icon_candidates = parser.icon_candidates()
    icon_type, icon_value = "url", ""
    chosen = _first_working_icon(icon_candidates, url)
    if chosen.startswith("data:image/"):
        try:
            icon_type, icon_value = _normalize_icon("file", chosen)
        except ValueError:
            icon_type, icon_value = "none", ""
    elif chosen:
        icon_value = chosen
    else:
        icon_type = "none"
    return {
        "url": url,
        "title": _clean(title, MAX_TITLE),
        "description": description,
        "tags": tags,
        "icon_type": icon_type,
        "icon": icon_value,
        "source": source,
    }


def _http_get(url: str, timeout: float = 12.0) -> tuple[str, str]:
    _load_core_modules()
    request = Request(
        url,
        headers={
            "User-Agent": "ZerrtikaHostControlPanel/1.0 (+bookmarks)",
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            "Accept-Language": "en",
        },
        method="GET",
    )
    with _open(request, timeout) as response:
        charset = "utf-8"
        content_type = str(response.headers.get("Content-Type") or "")
        match = re.search(r"charset=([\w-]+)", content_type, re.IGNORECASE)
        if match:
            charset = match.group(1)
        raw = response.read(MAX_HTML_BYTES)
    try:
        return raw.decode(charset, errors="replace"), content_type
    except LookupError:
        return raw.decode("utf-8", errors="replace"), content_type


def _spider_scrape(
    url: str, return_format: str, max_chars: int, readability: bool | None = None
) -> dict[str, Any]:
    _load_core_modules()
    if _spider is None:
        return {"ok": False, "error": "Spider module unavailable."}
    try:
        return _spider.scrape(
            url, return_format=return_format, max_chars=max_chars, readability=readability
        )
    except Exception as exc:
        return {"ok": False, "error": f"Spider failed ({type(exc).__name__})."}


def fetch_metadata(url: str, *, use_spider: bool = True) -> dict[str, Any]:
    """Pull generic metadata, preferring Spider when it is configured."""
    try:
        target = validate_url(url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    warning = ""
    if use_spider and spider_state().get("configured"):
        result = _spider_scrape(target, "raw", 200_000, readability=False)
        if result.get("ok"):
            data = _html_metadata(str(result.get("content") or ""), target, "spider")
            has_real_title = bool(data["title"]) and data["title"] != host_label(target)
            if data["description"] or has_real_title:
                return {"ok": True, "data": data, "source": "spider",
                        "cost": result.get("cost")}
        else:
            warning = str(result.get("error") or "Spider could not scrape that page.")
    try:
        html_text, _ = _http_get(target)
    except HTTPError as exc:
        message = f"The page returned HTTP {exc.code}."
        return {"ok": False, "error": (warning + " " if warning else "") + message}
    except (URLError, TimeoutError, OSError) as exc:
        message = f"Could not fetch that page ({type(exc).__name__})."
        return {"ok": False, "error": (warning + " " if warning else "") + message}
    data = _html_metadata(html_text, target, "direct")
    response: dict[str, Any] = {"ok": True, "data": data, "source": "direct"}
    if warning:
        response["warning"] = warning
    return response


def _page_text_for_ai(url: str, use_spider: bool) -> tuple[str, str, str]:
    """Return (content, source, warning) for the AI prompt."""
    warning = ""
    if use_spider and spider_state().get("configured"):
        result = _spider_scrape(url, "markdown", 200_000)
        if result.get("ok") and result.get("content"):
            return str(result["content"])[:MAX_AI_CHARS], "spider", ""
        warning = str(result.get("error") or "")
    try:
        html_text, _ = _http_get(url)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        detail = f"page fetch failed ({type(exc).__name__})"
        return "", "direct", (warning + "; " if warning else "") + detail
    parser = _MetaParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    return parser.text()[:MAX_AI_CHARS], "direct", warning


AI_SYSTEM_PROMPT = (
    "You turn a web page into one bookmark record. Reply with a single JSON object "
    "and nothing else, with exactly these keys: "
    '"title" (string, at most 120 characters, the page title without a site-name suffix), '
    '"description" (string, one or two sentences, at most 280 characters, what the page is about), '
    '"tags" (array of 3 to 6 short lowercase tags, no # symbol, useful for filtering), '
    '"category" (string, at most 40 characters, one short broad category such as '
    '"Developer Tools", "Hosting" or "Learning": prefer the single best match from the '
    "existing categories listed by the user; if none fits, propose a new broad category "
    "rather than a near-duplicate or a very narrow one). "
    "Use only facts present in the page content. Do not invent authors, dates or claims. "
    "Do not include an icon."
)


def _parse_ai_payload(text: str) -> dict[str, Any] | None:
    body = str(text or "").strip()
    if body.startswith("```"):
        body = re.sub(r"^```[A-Za-z]*\s*", "", body)
        body = re.sub(r"\s*```$", "", body)
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(body[start : end + 1])
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("bookmark"), dict):
        payload = payload["bookmark"]
    title = _clean(
        payload.get("title") or payload.get("name") or payload.get("Name"), MAX_TITLE
    )
    description = _clean(
        payload.get("description") or payload.get("summary") or payload.get("Summary"),
        280,
    )
    tags = normalize_tags(
        payload.get("tags") or payload.get("keywords") or payload.get("Tags")
    )[:6]
    category = normalize_category(
        payload.get("category")
        or payload.get("Category")
        or payload.get("group")
        or payload.get("Group")
    )
    if not title and not description:
        return None
    return {
        "title": title,
        "description": description,
        "tags": tags,
        "category": category,
    }


def _completion_parts(raw: bytes) -> tuple[str, str, str] | None:
    """Return (content, finish_reason, reasoning) from a chat completion."""
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        choices = parsed.get("choices") if isinstance(parsed, dict) else None
        choice = choices[0] if choices else {}
        message = choice.get("message") if isinstance(choice, dict) else {}
        content = message.get("content") if isinstance(message, dict) else ""
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            )
        return (
            str(content or ""),
            str(choice.get("finish_reason") or "") if isinstance(choice, dict) else "",
            str(message.get("reasoning") or "") if isinstance(message, dict) else "",
        )
    except (ValueError, KeyError, IndexError, TypeError, UnicodeDecodeError):
        return None


def _provider_error(status: int, raw: bytes) -> str:
    detail = ""
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        message = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(message, dict):
            detail = str(message.get("message") or "")
        elif message:
            detail = str(message)
    except (ValueError, UnicodeDecodeError):
        detail = ""
    suffix = f": {_clean(detail, 160)}" if detail else "."
    return f"The AI provider returned HTTP {status}{suffix}"


def _chat_completion(
    base_url: str, api_key: str, model: str, user_prompt: str
) -> tuple[dict[str, Any] | None, str]:
    endpoint = base_url.rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": AI_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
        # Thinking models spend part of this on reasoning before the JSON
        # answer, so 600 is too small even though the answer itself is short.
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }

    def send(body: dict[str, Any]) -> tuple[int, bytes, str]:
        request = Request(
            endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "ZerrtikaHostControlPanel/1.0",
            },
            method="POST",
        )
        try:
            with _open(request, AI_TIMEOUT) as response:
                return int(getattr(response, "status", 200)), response.read(2_000_000), ""
        except HTTPError as exc:
            return int(exc.code), exc.read(20_000), ""
        except (URLError, TimeoutError, OSError) as exc:
            return 0, b"", f"Could not reach the AI provider ({type(exc).__name__})."

    status, raw, error = send(payload)
    if status == 0:
        return None, error
    # Not every model accepts response_format; retry once without it.
    if status == 400:
        payload.pop("response_format", None)
        status, raw, error = send(payload)
        if status == 0:
            return None, error
    if status != 200:
        return None, _provider_error(status, raw)
    parts = _completion_parts(raw)
    if parts is None:
        return None, "The AI provider did not return a usable completion."
    content, finish_reason, reasoning = parts

    # A reasoning model can exhaust a small output budget before writing the
    # answer. Retry once with a larger budget before giving up.
    if not content.strip() and finish_reason == "length":
        payload["max_tokens"] = 4000
        status, raw, error = send(payload)
        if status == 0:
            return None, error
        if status != 200:
            return None, _provider_error(status, raw)
        parts = _completion_parts(raw)
        if parts is None:
            return None, "The AI provider did not return a usable completion."
        content, finish_reason, reasoning = parts

    if not content.strip():
        if finish_reason == "length":
            return None, (
                "The model hit its token limit before writing metadata. "
                "Raise the output budget or choose a non-reasoning model."
            )
        if reasoning:
            return None, (
                "The model returned reasoning but no bookmark metadata. "
                "Choose a non-reasoning model or retry."
            )
        return None, "The AI reply did not contain bookmark metadata."
    data = _parse_ai_payload(content)
    if data is None:
        return None, "The AI reply did not contain usable bookmark metadata."
    return data, ""


def ai_fetch(url: str) -> dict[str, Any]:
    """Analyze a page with the AI model configured in plugin settings."""
    state = load_settings()
    if not state["ai_model"]:
        return {"ok": False, "error": "Choose an AI model in Bookmarks settings first."}
    provider = state["ai_provider"]
    provider_state = ai_provider_state(provider)
    key = ai_key(provider)
    if not provider_state["has_key"] or not key:
        return {
            "ok": False,
            "error": "No API key saved in the AI Manager for that provider. Add one at /ai.",
        }
    if not provider_state["base_url"]:
        return {"ok": False, "error": "The AI provider has no base URL configured."}
    try:
        target = validate_url(url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    content, source, warning = _page_text_for_ai(target, bool(state["use_spider"]))
    if not content.strip():
        suffix = f" ({warning})" if warning else ""
        return {"ok": False, "error": "Could not read any text from that page" + suffix + "."}
    entries = load_bookmarks()
    labels = [label for label, _ in all_categories(entries)]
    existing_categories = ", ".join(labels) if labels else "(none yet)"
    prompt = (
        "URL: " + target + "\n"
        "Existing categories: " + existing_categories + "\n\n"
        "Page content (truncated):\n" + content[:MAX_AI_CHARS]
    )
    data, error = _chat_completion(
        provider_state["base_url"], key, state["ai_model"], prompt
    )
    if data is None:
        return {"ok": False, "error": error}
    icon_type, icon_value = _icon_for_url(target)
    category, category_warning = resolve_ai_category(data.get("category"), entries)
    data.update({
        "url": target,
        "category": category,
        "icon_type": icon_type,
        "icon": icon_value,
        "source": "ai",
    })
    warnings = [item for item in (warning, category_warning) if item]
    response: dict[str, Any] = {
        "ok": True, "data": data, "model": state["ai_model"], "page_source": source,
    }
    if warnings:
        response["warning"] = " ".join(warnings)
    return response


# --- cost hints -------------------------------------------------------------------

# Models that cannot answer a chat completion are excluded from price hints.
_NON_CHAT_HINTS = (
    "embed", "moderation", "whisper", "tts", "dall-e", "stable-diffusion",
    "flux", "sdxl", "rerank", "guard", "clip", "upscale", "vision-ocr",
)

CURATED_SUGGESTIONS = (
    ("budget", "Budget", "google/gemini-2.0-flash-001",
     "Cheapest capable chat models; enough for clear titles and tags."),
    ("general", "General", "openai/gpt-4o-mini",
     "Balanced quality and price; the recommended default."),
    ("accurate", "Most accurate", "anthropic/claude-sonnet-4",
     "Top-tier reasoning for awkward pages and exact tag wording."),
)


def estimate_cost(model: dict[str, Any], content_chars: int = MAX_AI_CHARS) -> float | None:
    """Approximate USD for one metadata fetch, using AI Manager prices."""
    in_price = model.get("input")
    out_price = model.get("output")
    if in_price is None or out_price is None:
        return None
    input_tokens = AI_INPUT_TOKEN_ESTIMATE + max(content_chars, 0) // 4
    try:
        return (
            float(in_price) * input_tokens / 1_000_000
            + float(out_price) * AI_OUTPUT_TOKEN_ESTIMATE / 1_000_000
        )
    except (TypeError, ValueError):
        return None


def suggest_models(models: list[dict[str, Any]], content_chars: int = MAX_AI_CHARS) -> list[dict[str, Any]]:
    """Three tiered suggestions with approximate cost per fetch."""
    chat_models = [
        model for model in models
        if model.get("input") is not None and model.get("output") is not None
        and not any(hint in str(model.get("id") or "").lower() for hint in _NON_CHAT_HINTS)
    ]
    if not chat_models:
        # No catalogue (no key or fetch failed): still name the curated tiers so
        # the page explains what to pick once a key is saved.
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
                "basis": "catalogue",
                "cost": estimate_cost(model, content_chars),
            })
    return suggestions


def format_fetch_cost(value: float | None) -> str:
    if value is None:
        return "\u2014"
    if value == 0:
        return "$0"
    if value < 0.000001:
        return f"${value:.8f}"
    return f"${value:.6f}"
