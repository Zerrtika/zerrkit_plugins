"""Docker-backed database engine management for the Database Toolkit plugin.

Every Docker call is a fixed argv list run with ``shell=False``. Request values
only select an engine or a validated identifier from the plugin's own state;
they never become a command, a shell string or a filesystem path. State lives
in ``runtime/plugin_data/database_toolkit/`` so marketplace updates preserve it.
"""

from __future__ import annotations

import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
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
        if os.name == "nt" else {}
    )

HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = HERE.parent.parent
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else PLUGIN_ROOT / "runtime"
) / "plugin_data" / "database_toolkit"
SETTINGS_FILE = DATA_DIR / "settings.json"
PROJECTS_DIR = DATA_DIR / "projects"
BACKUPS_DIR = DATA_DIR / "backups"

ENGINES: dict[str, dict[str, Any]] = {
    "mysql": {
        "label": "MySQL", "image": "mysql:8.0", "port": 3306, "internal": 3306,
        "data_path": "/var/lib/mysql", "cli": "mysql", "dump": "mysqldump",
        "root_env": "MYSQL_ROOT_PASSWORD", "restore_cli": "mysql",
        "root_user": "root",
    },
    "mariadb": {
        "label": "MariaDB", "image": "mariadb:11", "port": 3307, "internal": 3306,
        "data_path": "/var/lib/mysql", "cli": "mariadb", "dump": "mariadb-dump",
        "root_env": "MARIADB_ROOT_PASSWORD", "restore_cli": "mariadb",
        "root_user": "root",
    },
    "postgres": {
        "label": "PostgreSQL", "image": "postgres:16", "port": 5432, "internal": 5432,
        "data_path": "/var/lib/postgresql/data", "cli": "psql", "dump": "pg_dump",
        "root_env": "POSTGRES_PASSWORD", "restore_cli": "psql",
        "root_user": "postgres",
    },
    "mongodb": {
        "label": "MongoDB", "image": "mongo:7", "port": 27017, "internal": 27017,
        "data_path": "/data/db", "cli": "mongosh", "dump": "mongodump",
        "root_env": "MONGO_INITDB_ROOT_PASSWORD", "restore_cli": "mongorestore",
        "root_user": "root",
    },
}
BACKUP_INTERVALS = (3600, 10800, 21600, 43200, 86400, 172800, 604800)
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
PASSWORD_RE = re.compile(r"^[A-Za-z0-9!@#$%^&*_-]{4,64}$")
_SAFE_ENV_RE = re.compile(r"^[A-Za-z0-9!@#$%^&*_-]+$")
_LOCK = threading.RLock()
_DOCKER_CACHE: dict[str, Any] = {"at": 0.0, "binary": None}
_COMPOSE_CACHE: dict[str, Any] = {"at": 0.0, "argv": []}
_DAEMON_CACHE: dict[str, Any] = {"at": 0.0, "value": None}
_SIZE_CACHE: dict[str, Any] = {}


# --- persistence ------------------------------------------------------------------

def _default_settings() -> dict[str, Any]:
    engines = {
        key: {
            "enabled": False, "port": info["port"], "image": info["image"],
            "password": "", "backup_enabled": False, "max_concurrent": 1,
        }
        for key, info in ENGINES.items()
    }
    return {
        "engines": engines, "schemas": [], "queries": [], "backups": [],
        "backup_interval": 86400,
    }


def load_settings() -> dict[str, Any]:
    defaults = _default_settings()
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    legacy = HERE / "settings.json"
    if legacy.is_file() and not SETTINGS_FILE.is_file():
        try:
            shutil.copy2(legacy, SETTINGS_FILE)
        except OSError:
            pass
    raw: Any = {}
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    result = defaults
    result.update(raw)
    engines = result.get("engines")
    if not isinstance(engines, dict):
        engines = {}
    for key, info in ENGINES.items():
        entry = engines.get(key) if isinstance(engines.get(key), dict) else {}
        merged = dict(defaults["engines"][key])
        merged.update(entry)
        merged["port"] = _safe_port(merged.get("port"), info["port"])
        merged["max_concurrent"] = _safe_int(merged.get("max_concurrent"), 1, 1, 8)
        engines[key] = merged
    result["engines"] = engines
    for field in ("schemas", "queries", "backups"):
        if not isinstance(result.get(field), list):
            result[field] = []
    result["backup_interval"] = _safe_int(
        result.get("backup_interval"), 86400, 3600, 604800
    )
    if result.get("backup_interval") not in BACKUP_INTERVALS:
        result["backup_interval"] = 86400
    return result


def save_settings(settings: dict[str, Any]) -> None:
    """Atomic write under a process lock; scheduled backups write concurrently."""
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


def _safe_port(value: Any, default: int) -> int:
    try:
        port = int(value)
        return port if 1 <= port <= 65535 else default
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
        return number if low <= number <= high else default
    except (TypeError, ValueError):
        return default


def _ident(value: Any, field: str = "name") -> str:
    text = str(value or "").strip()
    if not IDENT_RE.match(text):
        raise ValueError(f"Invalid {field}: use letters, digits and underscores (max 64).")
    return text


def _password(value: Any, current: str = "") -> str:
    text = str(value or "").strip()
    if not text:
        return current
    if not PASSWORD_RE.match(text):
        raise ValueError("Password must be 4-64 letters, digits or !@#$%^&*_-.")
    return text


def _engine(key: Any) -> str:
    name = str(key or "").strip().lower()
    if name not in ENGINES:
        raise ValueError("Choose MySQL, MariaDB, PostgreSQL or MongoDB.")
    return name


def _new_id() -> str:
    return secrets.token_hex(6)


# --- docker helpers ----------------------------------------------------------------

def docker_binary() -> str | None:
    now = time.monotonic()
    cached = _DOCKER_CACHE["binary"]
    if cached and now - _DOCKER_CACHE["at"] < 30:
        return str(cached)
    found = shutil.which("docker")
    if not found:
        for folder in ("/usr/bin", "/bin", "/usr/sbin", "/sbin", "/usr/local/bin",
                       "/opt/bin", os.path.expanduser("~/.local/bin")):
            candidate = os.path.join(folder, "docker")
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                found = candidate
                break
    _DOCKER_CACHE.update({"at": now, "binary": found or ""})
    return found


def compose_command() -> list[str]:
    """Cached ``docker compose`` probe with a standalone Compose fallback."""
    now = time.monotonic()
    cached = _COMPOSE_CACHE["argv"]
    if cached and now - _COMPOSE_CACHE["at"] < 30:
        return list(cached)
    docker = docker_binary()
    standalone = shutil.which("docker-compose")
    argv: list[str] = []
    if docker:
        ok, _ = _run([docker, "compose", "version"], 10)
        argv = [docker, "compose"] if ok else ([standalone] if standalone else [docker, "compose"])
    elif standalone:
        argv = [standalone]
    _COMPOSE_CACHE.update({"at": now, "argv": argv})
    return list(argv)


def _run(argv: list[str], timeout: int = 30) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            timeout=timeout, check=False, shell=False, **HIDDEN,
        )
        output = (result.stdout or "").strip() or (result.stderr or "").strip()
        return result.returncode == 0, output
    except FileNotFoundError:
        return False, "Docker CLI not found on PATH."
    except subprocess.TimeoutExpired:
        return False, f"Command timed out after {timeout} seconds."
    except OSError as exc:
        return False, f"Could not run command: {exc}"


def _run_to_file(argv: list[str], target: Path, timeout: int = 900) -> tuple[bool, str]:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as handle:
            result = subprocess.run(
                argv, stdout=handle, stderr=subprocess.PIPE, timeout=timeout,
                check=False, shell=False, **HIDDEN,
            )
        error = (result.stderr or b"").decode("utf-8", "replace").strip()
        return result.returncode == 0, error or ("Backup written." if result.returncode == 0 else "Failed.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def _run_with_file(argv: list[str], source: Path, timeout: int = 900) -> tuple[bool, str]:
    try:
        with source.open("rb") as handle:
            result = subprocess.run(
                argv, stdin=handle, capture_output=True, timeout=timeout,
                check=False, shell=False, **HIDDEN,
            )
        output = ((result.stdout or b"") + (result.stderr or b"")).decode(
            "utf-8", "replace"
        ).strip()
        return result.returncode == 0, output[:4000]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def _run_with_stdin(argv: list[str], text: str, timeout: int = 60) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            argv, input=text.encode("utf-8"), capture_output=True, timeout=timeout,
            check=False, shell=False, **HIDDEN,
        )
        output = ((result.stdout or b"") + (result.stderr or b"")).decode(
            "utf-8", "replace"
        ).strip()
        return result.returncode == 0, output[:8000]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def daemon_state(*, force: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    cached = _DAEMON_CACHE["value"]
    if cached is not None and not force and now - _DAEMON_CACHE["at"] < 3:
        return dict(cached)
    docker = docker_binary()
    if not docker:
        value = {"state": "cli_missing", "version": "", "message": "Docker CLI not found on PATH."}
    else:
        ok, output = _run([docker, "info", "--format", "{{.ServerVersion}}"], 10)
        value = (
            {"state": "running", "version": output, "message": "Docker is running."}
            if ok else
            {"state": "stopped", "version": "", "message": (output or "Docker daemon is not reachable.")[:300]}
        )
    _DAEMON_CACHE.update({"at": now, "value": value})
    return dict(value)


def compose_base(engine: str) -> list[str]:
    argv = compose_command()
    if not argv:
        return []
    return [
        *argv, "-p", f"zbc-db-{engine}",
        "-f", str(PROJECTS_DIR / engine / "compose.yaml"),
    ]


def compose_argv(engine: str, *tail: str) -> list[str]:
    base = compose_base(engine)
    return [*base, *tail] if base else []


def _yaml(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_compose(engine: str, config: dict[str, Any]) -> Path:
    info = ENGINES[engine]
    password = str(config.get("password") or "")
    env = {info["root_env"]: password}
    if engine == "mongodb":
        env["MONGO_INITDB_ROOT_USERNAME"] = "root"
    env_lines = "\n".join(f"      {key}: {_yaml(value)}" for key, value in env.items())
    content = (
        "services:\n"
        f"  {engine}:\n"
        f"    image: {_yaml(str(config.get('image') or info['image']))}\n"
        f"    container_name: zbc-db-{engine}\n"
        "    restart: unless-stopped\n"
        "    ports:\n"
        f"      - {_yaml(str(config['port']) + ':' + str(info['internal']))}\n"
        "    environment:\n"
        f"{env_lines}\n"
        "    volumes:\n"
        f"      - zbc-db-{engine}-data:{info['data_path']}\n"
        "    labels:\n"
        "      zerrkit.managed_by: database_toolkit\n"
        "volumes:\n"
        f"  zbc-db-{engine}-data:\n"
    )
    project = PROJECTS_DIR / engine
    project.mkdir(parents=True, exist_ok=True)
    target = project / "compose.yaml"
    target.write_text(content, encoding="utf-8")
    return target


def container_state(engine: str) -> dict[str, Any]:
    docker = docker_binary()
    if not docker:
        return {"running": False, "exists": False, "status": "Docker CLI not found"}
    ok, output = _run([
        docker, "ps", "-a", "--filter", f"name=^/zbc-db-{engine}$",
        "--format", "{{.Status}}",
    ], 10)
    text = (output or "").strip()
    running = bool(ok and text and text.lower().startswith("up"))
    return {
        "running": running,
        "exists": bool(text),
        "status": text or ("not deployed" if ok else "unknown"),
    }


# --- engine lifecycle --------------------------------------------------------------

def engine_action(engine: str, action: str, config: dict[str, Any]) -> tuple[bool, str]:
    """Deploy/stop/start/restart/remove/logs/refresh an engine container."""
    engine = _engine(engine)
    if action not in {"deploy", "stop", "start", "restart", "remove", "logs"}:
        return False, "Unknown engine action."
    if daemon_state()["state"] != "running" and action != "remove":
        return False, "Docker daemon is not running. Start Docker in Docker Toolkit first."
    if action == "deploy":
        if not _SAFE_ENV_RE.match(str(config.get("password") or "")):
            return False, "Set a root password using letters, digits or !@#$%^&*_- before deploying."
        write_compose(engine, config)
        ok, output = _run(compose_argv(engine, "up", "-d"), 300)
        return ok, (output or "Engine deployed.")[:1500]
    if not (PROJECTS_DIR / engine / "compose.yaml").is_file():
        return False, "This engine has no Compose project yet; deploy it first."
    mapping = {
        "stop": ("stop", 60), "start": ("start", 60), "restart": ("restart", 60),
        "remove": ("down", 120),
    }
    if action == "logs":
        ok, output = _run(compose_argv(engine, "logs", "--tail", "120"), 30)
        return ok, (output or "No log output.")[:8000]
    command, timeout = mapping[action]
    ok, output = _run(compose_argv(engine, command), timeout)
    return ok, (output or f"Engine {action}ed.")[:1500]


# --- schema and user operations -----------------------------------------------------

def _exec_argv(engine: str, password: str, tail: list[str], env: dict[str, str] | None = None) -> list[str]:
    argv = compose_base(engine)
    if not argv:
        return []
    argv += ["exec", "-T"]
    for key, value in (env or {}).items():
        argv += ["-e", f"{key}={value}"]
    return [*argv, engine, *tail]


def _sql(engine: str, database: str, statement: str, password: str) -> tuple[bool, str]:
    if engine in ("mysql", "mariadb"):
        cli = ENGINES[engine]["cli"]
        argv = _exec_argv(engine, password, [
            cli, "-u", "root", "-N", "-B", "-e", statement,
        ], {"MYSQL_PWD": password})
        return _run(argv, 25)
    if engine == "postgres":
        argv = _exec_argv(engine, password, [
            "psql", "-U", "postgres", "-d", database or "postgres", "-v",
            "ON_ERROR_STOP=1", "-Atc", statement,
        ], {"PGPASSWORD": password})
        return _run(argv, 25)
    # MongoDB uses mongosh expressions instead of SQL.
    argv = _exec_argv(engine, password, [
        "mongosh", "mongodb://127.0.0.1:27017/" + database, "--quiet",
        "-u", "root", "-p", password, "--authenticationDatabase", "admin",
        "--eval", statement,
    ])
    return _run(argv, 25)


def list_schemas(engine: str, config: dict[str, Any]) -> list[str]:
    engine = _engine(engine)
    if not container_state(engine)["running"]:
        return []
    password = str(config.get("password") or "")
    if not password:
        return []
    if engine in ("mysql", "mariadb"):
        ok, output = _sql(engine, "", "SHOW DATABASES;", password)
        skip = {"information_schema", "mysql", "performance_schema", "sys"}
        return [line.strip() for line in output.splitlines()
                if line.strip() and line.strip().lower() not in skip] if ok else []
    if engine == "postgres":
        ok, output = _sql(
            engine, "postgres",
            "SELECT datname FROM pg_database WHERE datistemplate = false ORDER BY datname;",
            password,
        )
        skip = {"postgres", "template0", "template1"}
        return [line.strip() for line in output.splitlines()
                if line.strip() and line.strip().lower() not in skip] if ok else []
    ok, output = _sql(
        engine, "admin",
        "db.adminCommand({listDatabases:1}).databases.map(function(d){return d.name}).join('\\n')",
        password,
    )
    skip = {"admin", "config", "local"}
    return [line.strip() for line in output.splitlines()
            if line.strip() and line.strip().lower() not in skip] if ok else []


def schema_size(engine: str, database: str, config: dict[str, Any]) -> int:
    key = f"{engine}:{database}:{config.get('password', '')}"
    now = time.monotonic()
    cached = _SIZE_CACHE.get(key)
    if cached and now - cached[0] < 20:
        return int(cached[1])
    password = str(config.get("password") or "")
    if engine in ("mysql", "mariadb"):
        statement = (
            "SELECT IFNULL(SUM(data_length+index_length),0) FROM "
            f"information_schema.tables WHERE table_schema='{database}';"
        )
        ok, output = _sql(engine, database, statement, password)
    elif engine == "postgres":
        ok, output = _sql(engine, "postgres", f"SELECT pg_database_size('{database}');", password)
    else:
        ok, output = _sql(
            engine, database,
            f"db.getSiblingDB('{database}').stats().dataSize", password,
        )
    size = 0
    if ok:
        try:
            size = max(0, int(float(output.strip().splitlines()[-1])))
        except (ValueError, IndexError):
            size = 0
    _SIZE_CACHE[key] = (now, size)
    return size


def human_size(value: int) -> str:
    number = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if number < 1024 or unit == "TB":
            return f"{number:.0f} {unit}" if unit == "B" else f"{number:.1f} {unit}"
        number /= 1024
    return f"{number:.1f} TB"


def create_schema(settings: dict[str, Any], engine: str, database: str,
                  user: str, password: str) -> tuple[bool, str]:
    engine = _engine(engine)
    database, user = _ident(database, "schema name"), _ident(user, "user name")
    password = _password(password) or secrets.token_urlsafe(10)[:16]
    root = str(settings["engines"][engine].get("password") or "")
    if not root:
        return False, "Set the engine root password on the Engines page first."
    if engine in ("mysql", "mariadb"):
        statements = [
            f"CREATE DATABASE IF NOT EXISTS `{database}`;",
            f"CREATE USER IF NOT EXISTS '{user}'@'%' IDENTIFIED BY '{password}';",
            f"GRANT ALL PRIVILEGES ON `{database}`.* TO '{user}'@'%';",
            "FLUSH PRIVILEGES;",
        ]
    elif engine == "postgres":
        statements = [
            f"CREATE USER {user} WITH PASSWORD '{password}';",
            f"CREATE DATABASE {database} OWNER {user};",
        ]
    else:
        statements = [
            f"db.getSiblingDB('{database}').createCollection('zbc_init');",
            f"db.getSiblingDB('{database}').createUser({{user:'{user}',pwd:'{password}',"
            f"roles:[{{role:'readWrite',db:'{database}'}}]}});",
        ]
    connect_db = "postgres" if engine == "postgres" else database
    for statement in statements:
        ok, output = _sql(engine, connect_db, statement, root)
        if not ok and "already exists" not in output.lower():
            return False, output[:500]
    settings["schemas"].append({
        "id": _new_id(), "engine": engine, "name": database, "user": user,
        "password": password, "backup_enabled": False, "created_at": _now(),
    })
    save_settings(settings)
    return True, f"Created schema '{database}' and user '{user}'."


def update_schema(settings: dict[str, Any], identifier: str, password: str,
                  backup_enabled: bool | None = None) -> tuple[bool, str]:
    record = next((item for item in settings["schemas"]
                   if item.get("id") == identifier), None)
    if record is None:
        return False, "Schema not found."
    engine = _engine(record.get("engine"))
    root = str(settings["engines"][engine].get("password") or "")
    new_password = _password(password, str(record.get("password") or ""))
    password = _password(new_password)
    user = _ident(record.get("user"), "user name")
    database = _ident(record.get("name"), "schema name")
    if password and password != record.get("password"):
        if engine in ("mysql", "mariadb"):
            statement = f"ALTER USER '{user}'@'%' IDENTIFIED BY '{password}';"
        elif engine == "postgres":
            statement = f"ALTER USER {user} WITH PASSWORD '{password}';"
        else:
            statement = (
                f"db.getSiblingDB('{database}').changeUserPassword('{user}','{password}');"
            )
        ok, output = _sql(engine, database, statement, root)
        if not ok:
            return False, output[:500]
        record["password"] = password
    if backup_enabled is not None:
        record["backup_enabled"] = bool(backup_enabled)
    save_settings(settings)
    return True, f"Updated schema '{database}'."


def delete_schema(settings: dict[str, Any], identifier: str,
                  drop_database: bool = False) -> tuple[bool, str]:
    record = next((item for item in settings["schemas"]
                   if item.get("id") == identifier), None)
    if record is None:
        return False, "Schema not found."
    engine = _engine(record.get("engine"))
    root = str(settings["engines"][engine].get("password") or "")
    database = _ident(record.get("name"), "schema name")
    user = _ident(record.get("user"), "user name")
    if drop_database:
        if engine in ("mysql", "mariadb"):
            statements = [
                f"DROP DATABASE IF EXISTS `{database}`;",
                f"DROP USER IF EXISTS '{user}'@'%';",
            ]
        elif engine == "postgres":
            statements = [f"DROP DATABASE IF EXISTS {database};",
                          f"DROP USER IF EXISTS {user};"]
        else:
            statements = [
                f"db.getSiblingDB('{database}').dropDatabase();"
            ]
        connect_db = "postgres" if engine == "postgres" else database
        for statement in statements:
            ok, output = _sql(engine, connect_db, statement, root)
            if not ok:
                return False, output[:500]
    settings["schemas"] = [item for item in settings["schemas"]
                           if item.get("id") != identifier]
    save_settings(settings)
    return True, f"Removed schema '{database}' from the toolkit."


# --- SQL editor --------------------------------------------------------------------

DANGEROUS_RE = re.compile(
    r"\b(drop\s+(database|schema)|shutdown|alter\s+system|pg_terminate_backend)\b",
    re.IGNORECASE,
)


def lint_sql(text: str) -> list[dict[str, str]]:
    sql = str(text or "").strip()
    issues: list[dict[str, str]] = []
    if not sql:
        return [{"level": "error", "message": "Enter a SQL statement."}]
    if sql.count("'") % 2 or sql.count('"') % 2:
        issues.append({"level": "error", "message": "Unbalanced quotes."})
    statements = [part for part in sql.split(";") if part.strip()]
    if len(statements) > 1:
        issues.append({"level": "warning", "message": "Multiple statements in one run."})
    if not sql.endswith(";"):
        issues.append({"level": "warning", "message": "Statement does not end with a semicolon."})
    if DANGEROUS_RE.search(sql):
        issues.append({"level": "error", "message": "Destructive/server-level statements are blocked."})
    for word in ("DELETE", "UPDATE"):
        if re.search(rf"\b{word}\b", sql, re.IGNORECASE) and not re.search(
            r"\bWHERE\b", sql, re.IGNORECASE
        ):
            issues.append({"level": "warning", "message": f"{word} without a WHERE clause."})
    return issues


def execute_sql(settings: dict[str, Any], engine: str, database: str,
                text: str) -> tuple[bool, str]:
    engine = _engine(engine)
    database = _ident(database, "schema name")
    sql = str(text or "").strip()[:20000]
    issues = lint_sql(sql)
    if any(item["level"] == "error" for item in issues):
        return False, "; ".join(item["message"] for item in issues)
    root = str(settings["engines"][engine].get("password") or "")
    if not root:
        return False, "Set the engine root password first."
    if engine == "mongodb":
        return _sql(engine, database, sql.rstrip().rstrip(";"), root)
    if engine in ("mysql", "mariadb"):
        cli = ENGINES[engine]["cli"]
        argv = _exec_argv(engine, root, [
            cli, "-u", "root", "-B", database,
        ], {"MYSQL_PWD": root})
    else:
        argv = _exec_argv(engine, root, [
            "psql", "-U", "postgres", "-d", database, "-v", "ON_ERROR_STOP=1",
        ], {"PGPASSWORD": root})
    if not argv:
        return False, "Compose is not available."
    return _run_with_stdin(argv, sql, 120)


def save_query(settings: dict[str, Any], identifier: str, name: str, engine: str,
               database: str, text: str) -> tuple[bool, str]:
    name = str(name or "").strip()[:80]
    if not name:
        return False, "Enter a query name."
    engine = _engine(engine)
    database = _ident(database, "schema name")
    sql = str(text or "")[:20000]
    if not sql.strip():
        return False, "Enter SQL to save."
    record = next((item for item in settings["queries"]
                   if item.get("id") == identifier), None)
    if record is None:
        record = {"id": _new_id()}
        settings["queries"].append(record)
    record.update({"name": name, "engine": engine, "schema": database, "sql": sql})
    save_settings(settings)
    return True, f"Saved query '{name}'."


def delete_query(settings: dict[str, Any], identifier: str) -> tuple[bool, str]:
    before = len(settings["queries"])
    settings["queries"] = [item for item in settings["queries"]
                           if item.get("id") != identifier]
    if len(settings["queries"]) == before:
        return False, "Saved query not found."
    save_settings(settings)
    return True, "Deleted the saved query."


# --- backups -----------------------------------------------------------------------

def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _backup_target(engine: str, database: str, suffix: str) -> Path:
    folder = BACKUPS_DIR / engine / database
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{_stamp()}_{_new_id()}.{suffix}"


def run_backup(settings: dict[str, Any], engine: str, database: str) -> dict[str, Any]:
    engine = _engine(engine)
    database = _ident(database, "schema name")
    config = settings["engines"][engine]
    if not config.get("enabled"):
        return {"ok": False, "message": f"{ENGINES[engine]['label']} is not enabled."}
    state = container_state(engine)
    if not state["running"]:
        return {"ok": False, "message": f"{ENGINES[engine]['label']} container is not running."}
    root = str(config.get("password") or "")
    if not root:
        return {"ok": False, "message": "Set the engine root password first."}
    if engine in ("mysql", "mariadb"):
        cli = ENGINES[engine]["dump"]
        target = _backup_target(engine, database, "sql")
        argv = _exec_argv(engine, root, [
            cli, "-u", "root", "--databases", database,
        ], {"MYSQL_PWD": root})
        suffix = "sql"
    elif engine == "postgres":
        target = _backup_target(engine, database, "sql")
        argv = _exec_argv(engine, root, [
            "pg_dump", "-U", "postgres", "-d", database,
        ], {"PGPASSWORD": root})
        suffix = "sql"
    else:
        target = _backup_target(engine, database, "archive")
        argv = _exec_argv(engine, root, [
            "mongodump", "--archive", "--db", database,
            "-u", "root", "-p", root, "--authenticationDatabase", "admin",
        ])
        suffix = "archive"
    if not argv:
        return {"ok": False, "message": "Compose is not available."}
    ok, message = _run_to_file(argv, target)
    if not ok:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": False, "message": message[:500]}
    try:
        size = target.stat().st_size
    except OSError:
        size = 0
    record = {
        "id": _new_id(), "engine": engine, "schema": database,
        "filename": str(target.relative_to(DATA_DIR)), "format": suffix,
        "size": size, "created_at": _now(), "status": "ok", "source": "manual",
    }
    with _LOCK:
        settings = load_settings()
        settings["backups"].insert(0, record)
        settings["backups"] = settings["backups"][:300]
        save_settings(settings)
    return {"ok": True, "message": f"Backed up {engine}/{database} ({human_size(size)}).",
            "backup": record}


def backup_path(settings: dict[str, Any], identifier: str) -> tuple[dict[str, Any] | None, Path | None]:
    record = next((item for item in settings.get("backups", [])
                   if item.get("id") == identifier), None)
    if record is None:
        return None, None
    candidate = (DATA_DIR / str(record.get("filename") or "")).resolve()
    root = BACKUPS_DIR.resolve()
    if not str(candidate).startswith(str(root) + os.sep) or not candidate.is_file():
        return record, None
    return record, candidate


def restore_backup(settings: dict[str, Any], identifier: str) -> dict[str, Any]:
    record, path = backup_path(settings, identifier)
    if record is None:
        return {"ok": False, "message": "Backup not found."}
    if path is None:
        return {"ok": False, "message": "Backup file is missing."}
    engine = _engine(record.get("engine"))
    database = _ident(record.get("name") or record.get("schema"), "schema name")
    config = settings["engines"][engine]
    root = str(config.get("password") or "")
    if not container_state(engine)["running"]:
        return {"ok": False, "message": f"{ENGINES[engine]['label']} container is not running."}
    if engine in ("mysql", "mariadb"):
        cli = ENGINES[engine]["restore_cli"]
        argv = _exec_argv(engine, root, [cli, "-u", "root", database],
                          {"MYSQL_PWD": root})
    elif engine == "postgres":
        argv = _exec_argv(engine, root, [
            "psql", "-U", "postgres", "-d", database, "-v", "ON_ERROR_STOP=1",
        ], {"PGPASSWORD": root})
    else:
        argv = _exec_argv(engine, root, [
            "mongorestore", "--archive", "--drop",
            "-u", "root", "-p", root, "--authenticationDatabase", "admin",
        ])
    if not argv:
        return {"ok": False, "message": "Compose is not available."}
    ok, output = _run_with_file(argv, path)
    return {"ok": ok, "message": (output or ("Restored " + database))[:500]}


def delete_backup(settings: dict[str, Any], identifier: str) -> dict[str, Any]:
    record, path = backup_path(settings, identifier)
    if record is None:
        return {"ok": False, "message": "Backup not found."}
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass
    settings["backups"] = [item for item in settings["backups"]
                           if item.get("id") != identifier]
    save_settings(settings)
    return {"ok": True, "message": "Deleted the backup."}


def scheduled_backup(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Scheduler handler: back up enabled schemas within per-engine concurrency limits."""
    settings = load_settings()
    if daemon_state()["state"] != "running":
        return {"ok": False, "message": "Docker daemon is not running.",
                "lines": ["Docker daemon is not running."]}
    targets: list[tuple[str, str]] = []
    for engine, engine_cfg in settings["engines"].items():
        if not engine_cfg.get("enabled") or not engine_cfg.get("backup_enabled"):
            continue
        if not container_state(engine)["running"]:
            continue
        for record in settings["schemas"]:
            if record.get("engine") == engine and record.get("backup_enabled"):
                targets.append((engine, str(record.get("name"))))
    if not targets:
        return {"ok": True, "message": "No databases are configured for backup.",
                "lines": ["No enabled engines/schema have backups turned on."]}
    semaphores: dict[str, threading.BoundedSemaphore] = {}
    for engine, engine_cfg in settings["engines"].items():
        limit = _safe_int(engine_cfg.get("max_concurrent"), 1, 1, 8)
        semaphores[engine] = threading.BoundedSemaphore(limit)
    outcomes: list[str] = []

    def worker(engine: str, database: str) -> None:
        with semaphores[engine]:
            result = run_backup(load_settings(), engine, database)
        outcomes.append(
            f"{engine}/{database}: {'ok' if result.get('ok') else 'failed'} - "
            f"{result.get('message', '')}"
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(worker, engine, database) for engine, database in targets]
        for future in futures:
            try:
                future.result()
            except Exception as exc:  # recorded in the run log, never raised into scheduler
                outcomes.append(f"backup error: {type(exc).__name__}: {exc}")
    failures = [line for line in outcomes if ": failed" in line or "error" in line]
    return {
        "ok": not failures,
        "message": f"{len(targets) - len(failures)} of {len(targets)} backups succeeded.",
        "lines": outcomes,
    }


def status() -> dict[str, Any]:
    settings = load_settings()
    daemon = daemon_state()
    engines: list[dict[str, Any]] = []
    total_schemas = 0
    total_size = 0
    for key, info in ENGINES.items():
        cfg = settings["engines"][key]
        if not cfg.get("enabled"):
            continue
        schemas = [item for item in settings["schemas"] if item.get("engine") == key]
        size = sum(schema_size(key, str(item.get("name")), cfg) for item in schemas)
        state = container_state(key)
        engines.append({
            "key": key, "label": info["label"], "state": state["status"],
            "running": state["running"], "schema_count": len(schemas),
            "size_bytes": size, "size": human_size(size),
            "backup_enabled": bool(cfg.get("backup_enabled")),
            "max_concurrent": int(cfg.get("max_concurrent") or 1),
            "port": int(cfg.get("port") or info["port"]),
        })
        total_schemas += len(schemas)
        total_size += size
    backups = settings.get("backups", [])
    return {
        "ok": True, "daemon": daemon["state"], "engines": engines,
        "total_schemas": total_schemas, "total_size_bytes": total_size,
        "total_size": human_size(total_size), "backup_count": len(backups),
        "backup_size": human_size(sum(int(item.get("size") or 0) for item in backups)),
    }
