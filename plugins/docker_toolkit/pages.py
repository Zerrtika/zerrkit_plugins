"""Trusted page handlers for the Docker Toolkit plugin.

Every Docker operation runs a fixed argv list through ``subprocess.run`` with
``shell=False``. Request values are only ever used after being validated and
resolved against a live list (container IDs, volume/network names) or against a
directory under the configured Compose root (project folders and files). The
Docker executable itself always comes from ``shutil.which`` — never from a
request or a saved setting.

The core app calls the ``render_*`` and ``api_*`` handlers declared in
``plugin.json``; this module is only imported while the plugin is enabled.
"""

from __future__ import annotations

import html
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = HERE.parent.parent  # zerrkit_plugins/ for an installed plugin
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else PLUGIN_ROOT / "runtime"
) / "plugin_data" / "docker_toolkit"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
# Persist settings and Compose projects outside the plugin folder so a
# marketplace update (which replaces that folder) does not erase them.
SETTINGS_FILE = DATA_DIR / "settings.json"

# Reverse Proxy Toolkit marks the Compose files it owns so this plugin never
# lists or changes them: those projects belong to that plugin's UI alone.
MANAGED_MARKER = "zerrkit.managed_by: reverse_proxy_toolkit"
COMPOSE_NAMES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")

_LOCK = threading.RLock()
try:  # core node registry; absent on older panels, so remote deploy is optional.
    import nodes as core_nodes
except ImportError:  # pragma: no cover - older panel
    core_nodes = None  # type: ignore[assignment]

try:  # host.py is the core's single source of OS detection when available.
    import host as _host
    _HOST_OS = _host.HOST_OS
    _HIDDEN = _host.hidden_process_kwargs()
except ImportError:  # standalone imports during development/tests
    _host = None
    _HOST_OS = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(
        platform.system(), ""
    )
    _HIDDEN = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if os.name == "nt" else {}
    )

_DEFAULTS: dict[str, Any] = {
    "compose_root": str(DATA_DIR / "projects"),
    "volumes_root": str(DATA_DIR / "volumes"),
    "docker_command": "docker",
    "timeout": 60,
    "volume_paths": {},  # volume name -> bound host path
}


def _migrate_legacy_data() -> None:
    """Move settings and folders written by older versions out of the plugin."""
    for filename in ("settings.json",):
        legacy = HERE / filename
        if legacy.is_file() and not (DATA_DIR / filename).is_file():
            try:
                shutil.copy2(legacy, DATA_DIR / filename)
                legacy.unlink()
            except OSError:
                pass
    for folder in ("projects", "volumes"):
        legacy = HERE / folder
        target = DATA_DIR / folder
        if legacy.is_dir() and not target.exists():
            try:
                shutil.move(str(legacy), str(target))
            except OSError:
                pass


_migrate_legacy_data()

_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_REL_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_KV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*=[^\r\n]{1,200}$")
_DRIVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_DRIVERS = ("bridge", "overlay", "macvlan", "ipvlan")
_MAX_FILE_BYTES = 200_000


# --- small helpers --------------------------------------------------------------

def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _field(payload: dict[str, list[str]] | None, name: str, default: str = "") -> str:
    values = (payload or {}).get(name) or []
    return str(values[0]) if values else default


def _ok(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": True, "message": message, **extra}


def _fail(message: str) -> dict[str, Any]:
    return {"ok": False, "message": message}


def _intro(title: str, text: str, buttons: str = "") -> str:
    return (
        '<div class="mb-4 flex flex-wrap items-center justify-between gap-2">'
        f'<div><h2 class="text-xl font-semibold">{title}</h2>'
        f'<p class="text-sm text-base-content/60">{text}</p></div>{buttons}</div>'
    )


def _alert(text: str, kind: str = "info") -> str:
    return f'<div role="status" class="alert alert-{kind} text-sm mb-4">{_e(text)}</div>'


def _error(exc: Exception) -> str:
    return _intro("Docker Toolkit", "Docker Toolkit could not load this page.") + _alert(
        f"Error: {exc}", "error"
    )


def _script(area: str) -> str:
    """Shared AJAX helpers. Kept as a plain string to avoid f-string braces."""
    return """
<script>
(function () {
  var AREA = '__AREA__';
  function toast(message, ok) {
    if (window.zbcToast) window.zbcToast(message, ok);
    else console.log((ok ? 'OK: ' : 'Error: ') + message);
  }
  function params(fields) {
    var body = new URLSearchParams();
    Object.keys(fields).forEach(function (key) {
      if (fields[key] !== undefined && fields[key] !== null) body.append(key, fields[key]);
    });
    return body;
  }
  window.zbcDockerPost = function (fields, reload) {
    fetch(AREA, {method: 'POST', body: params(fields)})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        toast(data.message || (data.ok ? 'Done' : 'Failed'), !!data.ok);
        if (data.ok && reload) setTimeout(function () { location.reload(); }, 400);
      })
      .catch(function () { toast('Request failed', false); });
  };
  window.zbcDockerConfirm = function (message, fields) {
    if (window.confirm(message)) window.zbcDockerPost(fields, true);
  };
  window.zbcDockerService = function (fields, reload) {
    fetch('/api/docker/service', {method: 'POST', body: params(fields)})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        toast(data.message || (data.ok ? 'Done' : 'Failed'), !!data.ok);
        if (data.ok && reload) setTimeout(function () { location.reload(); }, 400);
      })
      .catch(function () { toast('Request failed', false); });
  };
  document.querySelectorAll('[data-docker-action]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var fields = {action: btn.dataset.dockerAction};
      Object.keys(btn.dataset).forEach(function (key) {
        if (['dockerAction', 'confirm', 'contentSource', 'valueFrom', 'valueKey', 'driverFrom', 'pathFrom', 'optsFrom', 'labelsFrom', 'nodeFrom'].indexOf(key) !== -1) return;
        fields[key] = btn.dataset[key];
      });
      if (btn.dataset.valueFrom) {
        var source = document.querySelector(btn.dataset.valueFrom);
        if (source) fields[btn.dataset.valueKey || 'name'] = source.value;
      }
      if (btn.dataset.driverFrom) {
        var driver = document.querySelector(btn.dataset.driverFrom);
        if (driver) fields.driver = driver.value;
      }
      if (btn.dataset.pathFrom) {
        var pathInput = document.querySelector(btn.dataset.pathFrom);
        if (pathInput) fields.path = pathInput.value;
      }
      if (btn.dataset.optsFrom) {
        var optsInput = document.querySelector(btn.dataset.optsFrom);
        if (optsInput) fields.opts = optsInput.value;
      }
      if (btn.dataset.labelsFrom) {
        var labelsInput = document.querySelector(btn.dataset.labelsFrom);
        if (labelsInput) fields.labels = labelsInput.value;
      }
      if (btn.dataset.contentSource) {
        var editor = document.querySelector(btn.dataset.contentSource);
        fields.content = editor ? editor.value : '';
      }
      if (btn.dataset.nodeFrom) {
        var picker = document.querySelector(btn.dataset.nodeFrom);
        fields.node = picker ? picker.value : 'local';
      }
      if (btn.dataset.confirm) window.zbcDockerConfirm(btn.dataset.confirm, fields);
      else window.zbcDockerPost(fields, true);
    });
  });
  document.querySelectorAll('[data-docker-get]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var fields = {action: btn.dataset.dockerGet};
      Object.keys(btn.dataset).forEach(function (key) {
        if (key !== 'dockerGet' && key !== 'output') fields[key] = btn.dataset[key];
      });
      fetch(AREA + '?' + params(fields).toString())
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data.ok) { toast(data.message || 'Failed', false); return; }
          var target = document.getElementById(btn.dataset.output || 'log-output');
          if (target) { target.textContent = data.text || ''; target.classList.remove('hidden'); }
        })
        .catch(function () { toast('Request failed', false); });
    });
  });
})();
</script>
""".replace("__AREA__", area)


_NODE_CONTAINER_SCRIPT = r"""
<script>
(function () {
  function value(id) {
    var element = document.getElementById(id);
    return element ? element.value.trim() : '';
  }
  function send(action) {
    var body = new URLSearchParams({
      action: action,
      node: value('compose-node'),
      name: value('node-container-name'),
      image: value('node-container-image'),
      ports: value('node-container-ports'),
      env_text: value('node-container-env')
    });
    fetch('/api/docker/compose', { method: 'POST', body: body })
      .then(function (response) { return response.json(); })
      .then(function (data) {
        if (window.zbcToast) window.zbcToast(data.message || '', !!data.ok);
        var output = document.getElementById('node-container-output');
        if (output && action === 'node_container_logs') {
          output.textContent = data.text || '';
          output.classList.remove('hidden');
        }
      })
      .catch(function () { if (window.zbcToast) window.zbcToast('Request failed', false); });
  }
  var deploy = document.getElementById('node-container-deploy');
  var logs = document.getElementById('node-container-logs');
  var remove = document.getElementById('node-container-remove');
  if (deploy) deploy.addEventListener('click', function () { send('node_container_deploy'); });
  if (logs) logs.addEventListener('click', function () { send('node_container_logs'); });
  if (remove) remove.addEventListener('click', function () {
    if (window.confirm('Remove this container on the node?')) send('node_container_remove');
  });
})();
</script>
"""


_COMPOSE_EDITOR_SCRIPT = r"""
<style>
  #compose-input.editor-active {
    color: transparent;
    -webkit-text-fill-color: transparent;
    caret-color: #9333ea;
  }
</style>
<script>
(function () {
  var input = document.getElementById('file-content');
  if (!input) return;
  var mode = input.dataset.fileMode || 'text';
  var pre = document.getElementById('compose-highlight');
  var issues = document.getElementById('compose-issues');
  var suggestions = document.getElementById('compose-suggestions');
  var keywords = [
    'services', 'image', 'build', 'context', 'dockerfile', 'ports', 'volumes',
    'environment', 'env_file', 'networks', 'depends_on', 'restart', 'command',
    'labels', 'healthcheck', 'container_name', 'working_dir', 'user', 'deploy'
  ];
  var ctx = null;
  var selected = 0;

  function esc(value) {
    return String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function highlight(line) {
    if (mode === 'text') return esc(line || ' ');
    var hash = line.indexOf('#');
    var code = hash >= 0 ? line.slice(0, hash) : line;
    var comment = hash >= 0 ? line.slice(hash) : '';
    var out = '';
    if (mode === 'env') {
      var pair = code.match(/^(\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*=\s*)(.*)$/);
      if (pair) {
        out = esc(pair[1]) + '<span class="text-primary font-semibold">' + esc(pair[2]) +
          '</span>' + esc(pair[3]) + '<span class="text-warning">' + esc(pair[4]) + '</span>';
      } else {
        out = esc(code);
      }
    } else {
      var pattern = /("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[A-Za-z_][\w.-]*|\d+(?:\.\d+)?|\btrue\b|\bfalse\b|\bnull\b)/g;
      var last = 0;
      var match;
      while ((match = pattern.exec(code)) !== null) {
        out += esc(code.slice(last, match.index));
        var token = match[0];
        var cls = 'text-base-content';
        if (token[0] === '"' || token[0] === "'") cls = 'text-warning';
        else if (/^\d/.test(token) || token === 'true' || token === 'false' || token === 'null') cls = 'text-info';
        else if (code.slice(match.index + token.length).trimLeft().charAt(0) === ':') cls = 'text-primary font-semibold';
        out += '<span class="' + cls + '">' + esc(token) + '</span>';
        last = match.index + token.length;
      }
      out += esc(code.slice(last));
    }
    if (comment) out += '<span class="text-base-content/40">' + esc(comment) + '</span>';
    return out || ' ';
  }

  function lint(lines) {
    var found = [];
    var seen = {};
    if (mode === 'env') {
      lines.forEach(function (line, index) {
        var text = line.trim();
        if (!text || text.charAt(0) === '#') return;
        var pair = text.match(/^([A-Za-z_][A-Za-z0-9_]*)\s*=/);
        if (!pair) {
          found.push({line: index + 1, text: 'Expected KEY=value'});
          return;
        }
        if (seen[pair[1]]) found.push({line: index + 1, text: 'Duplicate key: ' + pair[1]});
        seen[pair[1]] = true;
      });
      return found.slice(0, 20);
    }
    if (mode !== 'yaml') return found;
    var body = lines.join('\n');
    if (!/^\s*services\s*:/m.test(body)) found.push({line: 1, text: 'Missing top-level services: block'});
    if (/^\s*version\s*:/m.test(body)) found.push({line: 1, text: 'version: is obsolete in Compose v2'});
    lines.forEach(function (line, index) {
      if (/^\t/.test(line)) found.push({line: index + 1, text: 'Tabs cannot indent YAML'});
      var trimmed = line.trim();
      if (!trimmed || trimmed.charAt(0) === '#') return;
      var indent = line.length - line.replace(/^\s*/, '').length;
      if (indent % 2) found.push({line: index + 1, text: 'Use two-space indentation'});
      var key = trimmed.match(/^([A-Za-z_][\w.-]*)\s*:/);
      if (key) {
        var id = indent + '|' + key[1];
        if (seen[id]) found.push({line: index + 1, text: 'Duplicate key: ' + key[1]});
        seen[id] = true;
      }
      if ((line.match(/"/g) || []).length % 2) found.push({line: index + 1, text: 'Unbalanced double quote'});
    });
    return found.slice(0, 20);
  }

  function render() {
    var lines = input.value.split('\n');
    pre.innerHTML = lines.map(highlight).join('\n');
    pre.scrollTop = input.scrollTop;
    var found = lint(lines);
    issues.innerHTML = found.length
      ? found.map(function (item) {
          return '<li class="text-warning">Line ' + item.line + ': ' + esc(item.text) + '</li>';
        }).join('')
      : '<li class="text-success">No syntax issues found.</li>';
  }

  function hide() {
    suggestions.classList.add('hidden');
    suggestions.innerHTML = '';
    ctx = null;
  }

  function tokenAt() {
    if (mode !== 'yaml') return null;
    var before = input.value.slice(0, input.selectionStart);
    var match = before.match(/([A-Za-z_][A-Za-z0-9_-]*)$/);
    if (!match || match[1].length < 2) return null;
    return {word: match[1], start: input.selectionStart - match[1].length, end: input.selectionStart};
  }

  function show() {
    if (!ctx) return;
    var list = keywords.filter(function (word) {
      return word.indexOf(ctx.word.toLowerCase()) === 0 && word !== ctx.word;
    }).slice(0, 8);
    if (!list.length) return hide();
    selected = 0;
    suggestions.innerHTML = list.map(function (word) {
      return '<button type="button" data-value="' + esc(word) + '">' + esc(word) + '</button>';
    }).join('');
    suggestions.classList.remove('hidden');
    mark();
    Array.prototype.forEach.call(suggestions.children, function (button) {
      button.addEventListener('mousedown', function (event) {
        event.preventDefault();
        accept(button.dataset.value);
      });
    });
  }

  function mark() {
    Array.prototype.forEach.call(suggestions.children, function (child, index) {
      child.className = 'badge badge-outline badge-sm cursor-pointer ' +
        (index === selected ? 'badge-primary' : '');
    });
  }

  function accept(word) {
    if (!ctx) return;
    var value = input.value;
    input.value = value.slice(0, ctx.start) + word + value.slice(ctx.end);
    var position = ctx.start + word.length;
    input.setSelectionRange(position, position);
    input.focus();
    hide();
    render();
  }

  input.classList.add('editor-active');
  render();
  input.addEventListener('input', function () { render(); ctx = tokenAt(); show(); });
  input.addEventListener('scroll', function () { pre.scrollTop = input.scrollTop; });
  input.addEventListener('keydown', function (event) {
    var open = !suggestions.classList.contains('hidden');
    if (event.key === 'Tab' && open && suggestions.children.length) {
      event.preventDefault();
      accept(suggestions.children[selected].dataset.value);
    } else if (event.key === 'ArrowDown' && open) {
      event.preventDefault();
      selected = (selected + 1) % suggestions.children.length;
      mark();
    } else if (event.key === 'ArrowUp' && open) {
      event.preventDefault();
      selected = (selected - 1 + suggestions.children.length) % suggestions.children.length;
      mark();
    } else if (event.key === 'Escape') {
      hide();
    } else if (event.ctrlKey && event.key === ' ') {
      event.preventDefault();
      ctx = tokenAt();
      show();
    }
  });
})();
</script>
"""


def _button(label: str, action: str, css: str = "btn-ghost", **data: Any) -> str:
    attrs = " ".join(
        f'data-{key.replace("_", "-")}="{_e(value)}"' for key, value in data.items()
    )
    return (
        f'<button type="button" class="btn btn-xs {css}" '
        f'data-docker-action="{_e(action)}" {attrs}>{_e(label)}</button>'
    )


def _node_options() -> str:
    options = ['<option value="local">This host (local)</option>']
    try:
        registered = list(core_nodes.public_nodes()) if core_nodes is not None else []
    except Exception:
        registered = []
    for node in registered:
        options.append(
            f'<option value="{_e(node["key"])}">{_e(node["name"])} (Docker node)</option>'
        )
    return "".join(options)


# --- settings and safe path resolution -----------------------------------------

def settings() -> dict[str, Any]:
    with _LOCK:
        data = dict(_DEFAULTS)
        try:
            if SETTINGS_FILE.is_file():
                stored = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                if isinstance(stored, dict):
                    data.update({k: v for k, v in stored.items() if k in _DEFAULTS})
        except (OSError, ValueError):
            pass
        # Older versions stored paths inside the plugin folder; map them to the
        # persistent data root so saved projects are still found after updates.
        legacy_root = HERE.resolve()
        for key in ("compose_root", "volumes_root"):
            try:
                relative = Path(str(data[key])).expanduser().resolve().relative_to(legacy_root)
            except ValueError:
                continue
            data[key] = str(DATA_DIR / relative)
        if not isinstance(data.get("volume_paths"), dict):
            data["volume_paths"] = {}
        data["compose_root"] = str(Path(str(data["compose_root"])).expanduser())
        data["volumes_root"] = str(Path(str(data["volumes_root"])).expanduser())
        return data


def remember_volume_path(name: str, path: str, *, remove: bool = False) -> None:
    """Track the host path bound to a locally created volume."""
    with _LOCK:
        data = settings()
        paths = dict(data["volume_paths"])
        if remove:
            paths.pop(name, None)
        else:
            paths[name] = path
        data["volume_paths"] = paths
        SETTINGS_FILE.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def save_settings(payload: dict[str, list[str]] | None) -> dict[str, Any]:
    current = settings()
    changes: dict[str, Any] = {}
    for key in ("compose_root", "volumes_root"):
        raw = _field(payload, key, str(current[key])).strip()
        if not raw or len(raw) > 500 or "\x00" in raw or "\n" in raw:
            return _fail(f"{key} must be a non-empty path (max 500 characters).")
        path = Path(raw).expanduser().resolve()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _fail(f"Cannot create {path}: {exc}")
        changes[key] = str(path)
    try:
        timeout = int(_field(payload, "timeout", str(current["timeout"])))
    except ValueError:
        return _fail("Timeout must be a whole number of seconds.")
    if not 5 <= timeout <= 600:
        return _fail("Timeout must be between 5 and 600 seconds.")
    changes["timeout"] = timeout
    with _LOCK:
        merged = {**current, **changes}
        SETTINGS_FILE.write_text(
            json.dumps(merged, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return _ok("Docker paths saved.", settings=merged)


_STANDARD_BIN_DIRS = (
    "/usr/local/bin", "/usr/bin", "/bin",
    "/usr/local/sbin", "/usr/sbin", "/sbin", "/opt/bin",
)


def _binary() -> str | None:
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


def _compose_command() -> list[str]:
    """Compose invocation available on this host, plugin v2 first.

    Docker Desktop (macOS/Windows) and current Debian/Ubuntu/Fedora packages
    ship ``docker compose``. Alpine's ``docker-compose`` package often provides
    only the standalone binary, so fall back to it when the plugin is absent.
    The probe is cached because live widgets poll every few seconds.
    """
    now = time.monotonic()
    cached = _COMPOSE_CACHE.get("argv") or []
    if cached and now - _COMPOSE_CACHE["at"] < 30:
        return list(cached)
    docker = _binary()
    standalone = shutil.which("docker-compose")
    if docker:
        ok, _ = _run([docker, "compose", "version"], 10)
        argv = [docker, "compose"] if ok else ([standalone] if standalone else [docker, "compose"])
    else:
        argv = [standalone] if standalone else []
    _COMPOSE_CACHE.update({"at": now, "argv": argv})
    return list(argv)


_DAEMON_CACHE: dict[str, Any] = {"at": 0.0, "value": None}


def _daemon(binary: str | None, *, force: bool = False) -> dict[str, Any]:
    """Check whether the Docker daemon/service answers, not just the CLI.

    Cached for three seconds so the live navbar poll does not run ``docker
    info`` on every request. ``force`` is used while waiting for a start.
    """
    now = time.monotonic()
    cached = _DAEMON_CACHE["value"]
    if not force and cached is not None and now - _DAEMON_CACHE["at"] < 3:
        return cached
    if not binary:
        value = {"state": "cli_missing", "version": "", "message": "Docker CLI not found on PATH."}
    else:
        ok, output = _run([binary, "info", "--format", "{{.ServerVersion}}"], 8)
        value = (
            {"state": "running", "version": output, "message": "Docker is running."}
            if ok else
            {"state": "stopped", "version": "",
             "message": (output or "Docker daemon is not reachable.")[:300]}
        )
    _DAEMON_CACHE.update({"at": now, "value": value})
    return value


def _daemon_banner() -> str:
    status = _daemon(_binary())
    if status["state"] in {"running", "cli_missing"}:
        return ""
    return (
        '<div role="alert" class="alert alert-warning text-sm mb-4">'
        f'<span>{_e(status["message"])} Docker commands will fail until the service is running.</span>'
        '<button type="button" class="btn btn-sm btn-warning" '
        'onclick="window.zbcDockerService({action: \'start\'}, true)">Start Docker</button>'
        "</div>"
    )


def _start_docker() -> tuple[bool, str]:
    """Attempt a fixed, per-OS command to start the host Docker service."""
    docker = _binary()
    if not docker:
        return False, "Docker CLI not found on PATH. Install Docker first."
    if _daemon(docker, force=True)["state"] == "running":
        return True, "Docker is already running."

    if _HOST_OS == "windows":
        candidates = [
            Path(r"C:\Program Files\Docker\Docker\Docker Desktop.exe"),
            Path(r"C:\Program Files\Docker\Docker\DockerDesktop.exe"),
            Path(r"C:\Program Files (x86)\Docker\Docker\Docker Desktop.exe"),
        ]
        executable = next((path for path in candidates if path.is_file()), None)
        if executable is None:
            return False, "Docker Desktop was not found; start it from the Start menu."
        try:
            subprocess.Popen(
                [str(executable)], shell=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            return False, f"Could not start Docker Desktop: {exc}"
    elif _HOST_OS == "linux":
        # Alpine uses OpenRC (rc-service); Debian/Ubuntu/Fedora use systemd or
        # SysV service. Only commands present on PATH are attempted.
        attempts = [
            ["sudo", "-n", "rc-service", "docker", "start"],
            ["rc-service", "docker", "start"],
            ["sudo", "-n", "systemctl", "start", "docker"],
            ["sudo", "-n", "service", "docker", "start"],
            ["systemctl", "start", "docker"],
            ["service", "docker", "start"],
        ]
        tried = False
        for argv in attempts:
            if shutil.which(argv[0]) is None:
                continue
            tried = True
            ok, _ = _run(argv, 30)
            if ok:
                break
        if not tried:
            return False, "No systemctl/service or sudo found; start Docker as an administrator."
    elif _HOST_OS == "macos":
        if shutil.which("open") is None:
            return False, "Cannot start Docker Desktop automatically on this host."
        output = ""
        opened = False
        if shutil.which("open"):
            for app in ("Docker", "OrbStack"):
                ok, output = _run(["open", "-a", app], 30)
                if ok:
                    opened = True
                    break
        if not opened and shutil.which("colima"):
            ok, output = _run(["colima", "start"], 90)
            opened = ok
        if not opened:
            return False, output or (
                "Could not start Docker Desktop, OrbStack or Colima on this host."
            )
    else:
        return False, "Automatic Docker startup is not supported on this host."

    for _ in range(8):  # give the daemon up to ~24 seconds to answer
        if _daemon(docker, force=True)["state"] == "running":
            return True, "Docker service started."
        time.sleep(3)
    return False, "Docker was launched but is not answering yet; check its status and try again."


def _run(argv: list[str], timeout: int = 30) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False,
            **_HIDDEN,
        )
        output = (result.stdout or "").strip() or (result.stderr or "").strip()
        return result.returncode == 0, output
    except FileNotFoundError:
        return False, "Docker CLI not found on PATH."
    except subprocess.TimeoutExpired:
        return False, f"Docker command timed out after {timeout} seconds."
    except OSError as exc:
        return False, f"Could not run Docker: {exc}"


def _relative_path(value: str, field: str = "file") -> Path:
    text = str(value or "").strip().replace("\\", "/")
    if not text or len(text) > 200 or text.startswith("/") or not _REL_RE.match(text):
        raise ValueError(f"Invalid {field} name.")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Invalid {field} name.")
    return Path(*parts)


def _project_dir(root: str, name: str, *, must_exist: bool = True) -> Path:
    text = str(name or "").strip()
    if not _PROJECT_RE.match(text):
        raise ValueError("Project name must be 1-64 letters, digits, '-' or '_'.")
    path = (Path(root) / text).resolve()
    if path.parent != Path(root).resolve():
        raise ValueError("Project must be a direct child of the Compose root.")
    if must_exist and not path.is_dir():
        raise ValueError(f"Project '{text}' was not found.")
    return path


def _compose_file(directory: Path) -> Path | None:
    for name in COMPOSE_NAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def _assert_not_managed(directory: Path) -> None:
    compose = _compose_file(directory)
    if compose and MANAGED_MARKER in compose.read_text(encoding="utf-8", errors="replace"):
        raise ValueError(
            "This Compose project is managed by Reverse Proxy Toolkit; "
            "use that plugin's pages instead."
        )


def _list_containers(binary: str, all_containers: bool = True) -> list[dict[str, str]]:
    # Labels let us spot containers owned by Reverse Proxy Toolkit. Those must
    # only be managed from that plugin's pages, not from this one.
    fmt = (
        '{{.ID}}|{{.Names}}|{{.Image}}|{{.Status}}|{{.Ports}}|'
        '{{.Label "zerrkit.managed_by"}}|{{.Label "com.docker.compose.service"}}|'
        '{{.Label "com.docker.compose.project"}}'
    )
    argv = [binary, "ps"] + (["-a"] if all_containers else []) + ["--format", fmt]
    ok, output = _run(argv, 15)
    rows: list[dict[str, str]] = []
    if not ok:
        return rows
    for line in output.splitlines():
        parts = line.split("|", 7)
        if len(parts) < 5:
            continue
        parts += [""] * (8 - len(parts))
        identifier, name, image, status, ports, managed_by, service, project = parts[:8]
        managed_by, service, project = (
            managed_by.strip(), service.strip(), project.strip()
        )
        by_name = name.startswith("zbc-proxy-")
        # Older projects may only have the Compose project/service label, or a
        # generated name like "caddy-1". Any of these signals identifies one of
        # our two proxy containers.
        proxy = service or project or (
            name[len("zbc-proxy-"):] if by_name else ""
        )
        owned = (
            managed_by == "reverse_proxy_toolkit" or by_name
            or project in {"caddy", "haproxy"}
        )
        # Database Toolkit containers are likewise owned by another plugin's UI.
        db_owned = managed_by == "database_toolkit" or name.startswith("zbc-db-")
        rows.append({
            "id": identifier,
            "name": name,
            "image": image,
            "status": status,
            "ports": ports,
            "proxy": proxy if owned and proxy in {"caddy", "haproxy"} else "",
            "owner": "database_toolkit" if db_owned else "",
        })
    return rows


def _resolve(values: list[dict[str, str]], target: str, field: str) -> str:
    text = str(target or "").strip()
    if not text or len(text) > 200:
        raise ValueError(f"Choose a valid {field}.")
    for row in values:
        identifier = row.get("id") or row.get("name") or ""
        if text == identifier or (row.get("id") and text and row["id"].startswith(text)):
            return identifier
    raise ValueError(f"Unknown {field}: {text}")


def _projects(binary: str | None, root: str) -> list[dict[str, Any]]:
    base = Path(root)
    if not base.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for entry in sorted(base.iterdir(), key=lambda item: item.name)[:100]:
        if not entry.is_dir():
            continue
        compose = _compose_file(entry)
        if compose is None:
            continue
        text = compose.read_text(encoding="utf-8", errors="replace")
        if MANAGED_MARKER in text:
            continue
        services: list[str] = []
        compose_cmd = _compose_command()
        if compose_cmd:
            fmt = "{{.Service}}|{{.Status}}"
            ok, output = _run(
                [*compose_cmd, "-f", str(compose), "ps", "--format", fmt], 15
            )
            if ok:
                services = [line for line in output.splitlines() if line]
        rows.append({
            "name": entry.name,
            "compose": compose.name,
            "services": services,
        })
    return rows


def _list_volumes(binary: str) -> list[dict[str, str]]:
    ok, output = _run(
        [binary, "volume", "ls", "--format", "{{.Name}}|{{.Driver}}|{{.Scope}}"], 15
    )
    rows: list[dict[str, str]] = []
    if ok:
        for line in output.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                rows.append(dict(zip(("name", "driver", "scope"), parts)))
    return rows


def _list_networks(binary: str) -> list[dict[str, str]]:
    ok, output = _run(
        [binary, "network", "ls", "--format", "{{.ID}}|{{.Name}}|{{.Driver}}|{{.Scope}}"],
        15,
    )
    rows: list[dict[str, str]] = []
    if ok:
        for line in output.splitlines():
            parts = line.split("|", 3)
            if len(parts) == 4:
                rows.append(dict(zip(("id", "name", "driver", "scope"), parts)))
    return rows


# --- HTML pages -----------------------------------------------------------------

def render_containers(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    try:
        binary = _binary()
        show_all = _field(query, "all", "1") == "1"
        rows = _list_containers(binary, show_all) if binary else []
        parts = [_intro(
            "Containers",
            "Start, stop, restart or remove containers; proxy and database containers are managed only from their own toolkits.",
            f'<a class="btn btn-sm" href="/docker/containers?all={"0" if show_all else "1"}">'
            f'{"Running only" if show_all else "Show all"}</a>',
        )]
        parts.append(_daemon_banner())
        if not binary:
            parts.append(_alert(
                "Docker CLI not found on PATH. Install Docker and enable its command before using this page.",
                "warning",
            ))
        elif not rows:
            parts.append(_alert("No containers found. Start one from a Compose project below."))
        else:
            body: list[str] = []
            for row in rows:
                status = row["status"]
                running = status.startswith("Up")
                badge = (
                    '<span class="badge badge-soft badge-success badge-sm">Running</span>'
                    if running else
                    '<span class="badge badge-soft badge-ghost badge-sm">Stopped</span>'
                )
                if row.get("owner") == "database_toolkit":
                    # Database engines are deployed and controlled by their own
                    # plugin; this list only shows their state with a link.
                    header_right = (
                        '<div class="flex flex-wrap items-center justify-end gap-1">'
                        + badge
                        + '<span class="badge badge-soft badge-info badge-sm">'
                        "Managed by Database Toolkit</span></div>"
                    )
                    actions_html = (
                        '<div class="card-actions flex-wrap">'
                        '<a class="btn btn-xs btn-primary ml-auto" '
                        'href="/database/engines">Manage databases</a></div>'
                    )
                elif row["proxy"]:
                    # Keep the proxy markers with the status badge at the top
                    # right; there are no container controls for these rows.
                    header_right = (
                        '<div class="flex flex-wrap items-center justify-end gap-1">'
                        + badge
                        + '<span class="badge badge-soft badge-info badge-sm">'
                        "Managed by Reverse Proxy Toolkit</span></div>"
                    )
                    actions_html = (
                        '<div class="card-actions flex-wrap">'
                        + f'<a class="btn btn-xs btn-primary ml-auto" '
                        f'href="/proxy/{_e(row["proxy"])}">Manage proxy</a></div>'
                    )
                else:
                    header_right = badge
                    actions = []
                    if not running:
                        actions.append(_button("Start", "start", "btn-success", target=row["id"]))
                    else:
                        actions.append(_button("Stop", "stop", "btn-warning", target=row["id"]))
                    actions.append(_button("Restart", "restart", target=row["id"]))
                    actions.append(
                        f'<button type="button" class="btn btn-xs btn-ghost" '
                        f'data-docker-get="logs" data-target="{_e(row["id"])}">Logs</button>'
                    )
                    actions.append(_button(
                        "Remove", "remove", "btn-error ml-auto", target=row["id"],
                        confirm=f"Remove container {row['name']}? This cannot be undone.",
                    ))
                    actions_html = (
                        '<div class="card-actions flex-wrap">' + "".join(actions) + "</div>"
                    )
                body.append(
                    '<div class="card card-border bg-base-100 min-w-0"><div class="card-body gap-2">'
                    '<div class="flex flex-wrap items-start justify-between gap-2">'
                    f'<div><h3 class="card-title text-base break-all">{_e(row["name"])}</h3>'
                    f'<p class="text-xs font-mono text-base-content/60">{_e(row["id"][:12])} · '
                    f'{_e(row["image"])}</p></div>{header_right}</div>'
                    f'<p class="text-xs"><span class="text-base-content/60">Status:</span> '
                    f'{_e(status)}</p>'
                    f'<p class="text-xs break-all"><span class="text-base-content/60">Ports:</span> '
                    f'{_e(row["ports"] or "—")}</p>'
                    + actions_html
                    + "</div></div>"
                )
            parts.append(
                '<div class="grid grid-cols-1 gap-3">'
                + "".join(body) + "</div>"
            )
            parts.append(
                '<pre id="log-output" class="hidden mt-4 max-h-96 overflow-auto rounded-box '
                'bg-base-300 p-3 text-xs whitespace-pre-wrap"></pre>'
            )
            parts.append(
                '<p class="text-xs text-base-content/60 mt-2">'
                "Logs are fetched only when the Logs button is pressed (last 200 lines)."
                "</p>"
            )
        parts.append(_script("/api/docker/containers"))
        return {"{{DOCKER_CONTAINERS}}": "".join(parts)}
    except Exception as exc:
        return {"{{DOCKER_CONTAINERS}}": _error(exc)}


def _file_tree(project_dir: Path, project: str, current: str) -> str:
    links: list[str] = []
    for path in sorted(project_dir.rglob("*"), key=lambda item: item.as_posix()):
        if not path.is_file() or len(links) >= 200:
            continue
        rel = path.relative_to(project_dir).as_posix()
        marker = " menu-active" if rel == current else ""
        links.append(
            f'<li><a class="{marker}" href="/docker/compose?project={_e(project)}&amp;file={_e(rel)}">'
            f"{_e(rel)}</a></li>"
        )
    if not links:
        return '<p class="text-sm text-base-content/60">No files yet.</p>'
    return f'<ul class="menu menu-sm bg-base-200 rounded-box w-full">{"".join(links)}</ul>'


def render_compose(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    try:
        config = settings()
        binary = _binary()
        projects = _projects(binary, config["compose_root"])
        selected = _field(query, "project")
        parts = [_intro(
            "Compose projects",
            f'Projects are read from <code>{_e(config["compose_root"])}</code>. '
            "Projects owned by Reverse Proxy Toolkit are excluded here.",
        )]
        parts.append(_daemon_banner())
        if not binary:
            parts.append(_alert("Docker CLI not found on PATH.", "warning"))

        parts.append(
            '<section class="card card-border bg-base-100 mb-4"><div class="card-body gap-2">'
            '<h3 class="card-title text-base">Remote Docker node</h3>'
            '<p class="text-xs text-base-content/60">Choose a registered Docker node. '
            'Deploy a single container below (the default), or use the Compose buttons '
            'on each project for advanced multi-service stacks. Local buttons stay local.</p>'
            '<label class="form-control max-w-xs"><span class="label-text">Deploy to Docker node</span>'
            '<select id="compose-node" class="select select-bordered select-sm w-full">'
            + _node_options() + '</select></label></div></section>'
        )

        parts.append(
            '<section class="card card-border bg-base-100 mb-4"><div class="card-body gap-2">'
            '<h3 class="card-title text-base">Single container on node</h3>'
            '<div class="grid gap-2 md:grid-cols-2">'
            '<label class="form-control"><span class="label-text">Container name</span>'
            '<input id="node-container-name" class="input input-bordered input-sm" '
            'placeholder="my-app" maxlength="64"></label>'
            '<label class="form-control"><span class="label-text">Image</span>'
            '<input id="node-container-image" class="input input-bordered input-sm" '
            'placeholder="nginx:latest"></label>'
            '<label class="form-control md:col-span-2"><span class="label-text">Ports (host:container, comma separated)</span>'
            '<input id="node-container-ports" class="input input-bordered input-sm" '
            'placeholder="8080:80, 8443:443"></label>'
            '<label class="form-control md:col-span-2"><span class="label-text">Environment (KEY=value per line)</span>'
            '<textarea id="node-container-env" class="textarea textarea-bordered textarea-sm" '
            'rows="3" placeholder="TZ=Europe/Berlin"></textarea></label></div>'
            '<div class="card-actions flex-wrap">'
            '<button type="button" class="btn btn-xs btn-primary" id="node-container-deploy">'
            'Deploy container to node</button>'
            '<button type="button" class="btn btn-xs" id="node-container-logs">'
            'Logs on node</button>'
            '<button type="button" class="btn btn-xs btn-error" id="node-container-remove">'
            'Remove container on node</button></div>'
            '<pre id="node-container-output" class="hidden mt-2 max-h-64 overflow-auto '
            'rounded-box bg-base-200 p-2 font-mono text-xs"></pre>'
            '</div></section>'
        )
        parts.append(_NODE_CONTAINER_SCRIPT)

        parts.append(
            '<section class="card card-border bg-base-100 mb-4"><div class="card-body gap-3">'
            '<h3 class="card-title text-base">New project</h3>'
            '<div class="flex flex-wrap items-end gap-2">'
            '<label class="form-control w-full max-w-xs"><span class="label-text">Name</span>'
            '<input id="new-project-name" class="input input-bordered input-sm" '
            'placeholder="my-stack" maxlength="64"></label>'
            + _button(
                "Create", "new", "btn-primary", value_from="#new-project-name",
                value_key="name",
            )
            + "</div></div></section>"
        )

        if projects:
            cards = []
            for item in projects:
                services = " · ".join(_e(line) for line in item["services"][:8]) or "—"
                name = _e(item["name"])
                cards.append(
                    '<div class="card card-border bg-base-100 min-w-0"><div class="card-body gap-2">'
                    f'<h3 class="card-title text-base break-all">{name}</h3>'
                    f'<p class="text-xs font-mono text-base-content/60">{_e(item["compose"])}</p>'
                    f'<p class="text-xs break-all"><span class="text-base-content/60">Containers:</span> '
                    f'{services}</p>'
                    '<div class="card-actions flex-wrap">'
                    + _button("Up", "up", "btn-success", project=item["name"])
                    + _button("Restart", "restart", project=item["name"])
                    + _button("Stop", "stop", "btn-warning", project=item["name"])
                    + _button("Down", "down", "btn-error", project=item["name"],
                              confirm=f"Run compose down for {item['name']}?")
                    + _button("Deploy Compose to node", "node_up", "btn-info",
                              project=item["name"], node_from="#compose-node")
                    + _button("Down Compose on node", "node_down", "btn-error",
                              project=item["name"], node_from="#compose-node",
                              confirm=f"Run compose down on the node for {item['name']}?")
                    + f'<a class="btn btn-xs btn-ghost" href="/docker/compose?project={_e(item["name"])}">Edit files</a>'
                    + "</div></div></div>"
                )
            parts.append(
                '<div class="grid grid-cols-1 gap-3">'
                + "".join(cards) + "</div>"
            )
        else:
            parts.append(_alert("No Compose projects found in that folder yet."))

        if selected:
            try:
                directory = _project_dir(config["compose_root"], selected)
                _assert_not_managed(directory)
                compose = _compose_file(directory)
                current = _field(query, "file", compose.name if compose else "")
                target = _relative_path(current)
                content = ""
                if target.is_file() and target.stat().st_size <= _MAX_FILE_BYTES:
                    content = target.read_text(encoding="utf-8", errors="replace")
                filename = Path(current).name
                file_mode = (
                    "yaml" if Path(current).suffix.lower() in {".yml", ".yaml"} else
                    "env" if ".env" in filename else "text"
                )
                parts.append(
                    f'<section class="card card-border bg-base-100 mt-4"><div class="card-body gap-3">'
                    f'<h3 class="card-title text-base">Files · {_e(selected)}</h3>'
                    '<div class="grid gap-4 lg:grid-cols-[14rem_1fr]">'
                    f'<div>{_file_tree(directory, selected, current)}</div>'
                    "<div>"
                    '<label class="form-control"><span class="label-text">Editing '
                    f'<code>{_e(current)}</code></span>'
                    '<div class="relative mt-1 overflow-hidden rounded-box border border-base-300 bg-base-100" '
                    'style="min-height:22rem">'
                    '<pre id="compose-highlight" class="m-0 overflow-hidden p-3 font-mono text-xs leading-5 '
                    'whitespace-pre-wrap break-words" aria-hidden="true"></pre>'
                    '<textarea id="file-content" '
                    f'data-file-mode="{file_mode}" '
                    'class="absolute inset-0 h-full w-full resize-none overflow-auto bg-transparent p-3 '
                    'font-mono text-xs leading-5 whitespace-pre-wrap break-words outline-none" '
                    f'rows="18" spellcheck="false">{_e(content)}</textarea></div></label>'
                    '<ul id="compose-issues" class="mt-2 space-y-1 text-xs"></ul>'
                    '<div id="compose-suggestions" '
                    'class="hidden mt-1 flex-wrap gap-1 rounded-box border border-base-300 bg-base-200 p-2 text-xs"></div>'
                    '<div class="mt-2 flex flex-wrap gap-2">'
                    + _button(
                        "Save file", "save", "btn-primary", project=selected,
                        file=current, content_source="#file-content",
                    )
                    + "</div>"
                    '<div class="mt-4 flex flex-wrap items-end gap-2 border-t border-base-300 pt-3">'
                    '<label class="form-control"><span class="label-text">New file name</span>'
                    '<input id="new-file-name" class="input input-bordered input-sm" '
                    'placeholder="extra.env or folder/file.yml"></label>'
                    + _button(
                        "Add file", "new_file", project=selected,
                        value_from="#new-file-name", value_key="file",
                    )
                    + _button(
                        "Delete file", "delete_file", "btn-error", project=selected,
                        file=current,
                        confirm=f"Delete {current} from {selected}?",
                    )
                    + _button(
                        "Delete project", "delete_project", "btn-error",
                        project=selected,
                        confirm=f"Delete the whole {selected} project folder?",
                    )
                    + "</div>"
                    '<p class="text-xs text-base-content/60 mt-2">'
                    "The Compose file, <code>.env</code> and any extra files can be edited here. "
                    "Files are written as plain text on this host."
                    "</p></div></div></div></section>"
                )
            except (OSError, ValueError) as exc:
                parts.append(_alert(str(exc), "warning"))
        parts.append(_script("/api/docker/compose"))
        if selected:
            parts.append(_COMPOSE_EDITOR_SCRIPT)
        return {"{{DOCKER_COMPOSE}}": "".join(parts)}
    except Exception as exc:
        return {"{{DOCKER_COMPOSE}}": _error(exc)}


def render_volumes(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    try:
        config = settings()
        binary = _binary()
        rows = _list_volumes(binary) if binary else []
        parts = [_intro(
            "Volumes",
            f'Named Docker volumes. The default host folder for bind mounts is '
            f'<code>{_e(config["volumes_root"])}</code> (set on the Settings page).',
        )]
        parts.append(_daemon_banner())
        driver_options = "".join(
            f'<option value="{value}">{label}</option>'
            for value, label in (
                ("local", "local (default)"), ("tmpfs", "tmpfs"), ("nfs", "nfs"),
                ("cifs", "cifs"), ("vfs", "vfs"),
            )
        )
        parts.append(
            '<section class="card card-border bg-base-100 mb-4"><div class="card-body gap-3">'
            '<h3 class="card-title text-base">Create volume</h3>'
            '<div class="flex flex-wrap items-end gap-2">'
            '<label class="form-control"><span class="label-text">Name</span>'
            '<input id="new-volume-name" class="input input-bordered input-sm" maxlength="128"></label>'
            '<label class="form-control"><span class="label-text">Driver</span>'
            f'<select id="new-volume-driver" class="select select-bordered select-sm">'
            f'{driver_options}</select></label>'
            + _button(
                "Create", "create", "btn-primary", value_from="#new-volume-name",
                value_key="name", driver_from="#new-volume-driver",
                path_from="#new-volume-path", opts_from="#new-volume-opts",
                labels_from="#new-volume-labels",
            )
            + _button("Prune unused", "prune", "btn-warning", confirm="Remove all unused volumes?")
            + "</div>"
            '<details class="collapse collapse-arrow bg-base-200 mt-3">'
            '<summary class="collapse-title text-sm font-medium">Advanced options</summary>'
            '<div class="collapse-content grid grid-cols-1 gap-3 md:grid-cols-2">'
            '<label class="form-control w-full"><span class="label-text">Labels (key=value, one per line)</span>'
            '<textarea id="new-volume-labels" class="textarea textarea-bordered textarea-sm w-full font-mono text-xs" '
            'rows="3" placeholder="purpose=cache"></textarea></label>'
            '<label class="form-control w-full"><span class="label-text">Driver options (key=value, one per line)</span>'
            '<textarea id="new-volume-opts" class="textarea textarea-bordered textarea-sm w-full font-mono text-xs" '
            'rows="3" placeholder="type=nfs&#10;device=:/exports/data&#10;o=addr=10.0.0.5,rw"></textarea></label>'
            '<label class="form-control w-full"><span class="label-text">Host path (local driver)</span>'
            f'<input id="new-volume-path" class="input input-bordered input-sm w-full" '
            f'placeholder="{_e(str(Path(config["volumes_root"]) / "my-volume"))}"></label>'
            '<p class="text-xs text-base-content/60 col-span-full">'
            "Leave the host path empty for a Docker-managed volume. With the local driver, a path "
            "creates a volume bound to that folder (useful for another drive). Driver options and "
            "labels are passed as repeated <code>--opt</code> / <code>--label</code> flags."
            "</p></div></details></div></section>"
        )
        if not binary:
            parts.append(_alert("Docker CLI not found on PATH.", "warning"))
        elif not rows:
            parts.append(_alert("No volumes found."))
        else:
            known_paths = config.get("volume_paths") or {}
            body = []
            for row in rows[:200]:
                path = known_paths.get(row["name"], "")
                path_line = (
                    f'<p class="text-xs break-all"><span class="text-base-content/60">Path:</span> '
                    f'<code>{_e(path)}</code></p>' if path else ""
                )
                driver, scope = row["driver"], row["scope"]
                badges = (
                    f'<span class="badge badge-soft badge-ghost badge-sm" '
                    f'title="Driver / scope">{_e(driver)}</span>'
                    if driver == scope else
                    f'<span class="badge badge-soft badge-ghost badge-sm" title="Driver">'
                    f'Driver: {_e(driver)}</span>'
                    f'<span class="badge badge-soft badge-ghost badge-sm" title="Scope">'
                    f'Scope: {_e(scope)}</span>'
                )
                body.append(
                    '<div class="card card-border bg-base-100 min-w-0"><div class="card-body gap-2">'
                    f'<div class="flex flex-wrap items-start justify-between gap-2">'
                    f'<h3 class="card-title text-base break-all">{_e(row["name"])}</h3>'
                    f'<div class="flex flex-wrap gap-1">{badges}'
                    "</div></div>"
                    + path_line
                    + '<div class="card-actions">'
                    + _button(
                        "Remove", "remove", "btn-error btn-xs ml-auto", target=row["name"],
                        confirm=f"Remove volume {row['name']}? Existing data may be lost.",
                    )
                    + "</div></div></div>"
                )
            parts.append(
                '<div class="grid grid-cols-1 gap-3">'
                + "".join(body) + "</div>"
            )
        parts.append(_script("/api/docker/volumes"))
        return {"{{DOCKER_VOLUMES}}": "".join(parts)}
    except Exception as exc:
        return {"{{DOCKER_VOLUMES}}": _error(exc)}


def render_networks(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    try:
        binary = _binary()
        rows = _list_networks(binary) if binary else []
        parts = [_intro(
            "Networks",
            "Create and remove Docker networks; external networks can be used by Compose projects and proxies.",
        )]
        parts.append(_daemon_banner())
        options = "".join(f'<option value="{driver}">{driver}</option>' for driver in _DRIVERS)
        parts.append(
            '<section class="card card-border bg-base-100 mb-4"><div class="card-body gap-3">'
            '<h3 class="card-title text-base">Create network</h3>'
            '<div class="flex flex-wrap items-end gap-2">'
            '<label class="form-control"><span class="label-text">Name</span>'
            '<input id="new-network-name" class="input input-bordered input-sm" maxlength="128"></label>'
            '<label class="form-control"><span class="label-text">Driver</span>'
            f'<select id="new-network-driver" class="select select-bordered select-sm">{options}</select></label>'
            + _button(
                "Create", "create", "btn-primary", value_from="#new-network-name",
                value_key="name", driver_from="#new-network-driver",
            )
            + _button("Prune unused", "prune", "btn-warning", confirm="Remove all unused networks?")
            + "</div></div></section>"
        )
        if not binary:
            parts.append(_alert("Docker CLI not found on PATH.", "warning"))
        elif not rows:
            parts.append(_alert("No networks found."))
        else:
            body = []
            for row in rows[:200]:
                body.append(
                    '<div class="card card-border bg-base-100 min-w-0"><div class="card-body gap-2">'
                    f'<div class="flex flex-wrap items-start justify-between gap-2">'
                    f'<div><h3 class="card-title text-base break-all">{_e(row["name"])}</h3>'
                    f'<p class="text-xs font-mono text-base-content/60">{_e(row["id"][:12])}</p></div>'
                    f'<div class="flex flex-wrap gap-1">'
                    f'<span class="badge badge-soft badge-ghost badge-sm">{_e(row["driver"])}</span>'
                    f'<span class="badge badge-soft badge-ghost badge-sm">{_e(row["scope"])}</span>'
                    "</div></div>"
                    '<div class="card-actions">'
                    + _button(
                        "Remove", "remove", "btn-error btn-xs ml-auto", target=row["name"],
                        confirm=f"Remove network {row['name']}?",
                    )
                    + "</div></div></div>"
                )
            parts.append(
                '<div class="grid grid-cols-1 gap-3">'
                + "".join(body) + "</div>"
            )
        parts.append(_script("/api/docker/networks"))
        return {"{{DOCKER_NETWORKS}}": "".join(parts)}
    except Exception as exc:
        return {"{{DOCKER_NETWORKS}}": _error(exc)}


def render_settings(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    try:
        config = settings()
        binary = _binary()
        version = _run([binary, "--version"], 10)[1] if binary else "unavailable"
        parts = [_intro(
            "Docker settings",
            "Paths used when creating projects and bind-mount folders on this host.",
        )]
        parts.append(_daemon_banner())
        parts.append(
            '<section class="card card-border bg-base-100"><div class="card-body gap-3">'
            '<h3 class="card-title text-base">Paths and timeouts</h3>'
            '<form method="post" action="/api/docker/settings" id="docker-settings-form">'
            '<input type="hidden" name="action" value="save">'
            '<div class="grid gap-3 md:grid-cols-2">'
            '<label class="form-control"><span class="label-text">Compose projects path</span>'
            f'<input class="input input-bordered" name="compose_root" value="{_e(config["compose_root"])}"></label>'
            '<label class="form-control"><span class="label-text">Volumes / bind-mount path</span>'
            f'<input class="input input-bordered" name="volumes_root" value="{_e(config["volumes_root"])}"></label>'
            '<label class="form-control"><span class="label-text">Compose timeout (seconds)</span>'
            f'<input class="input input-bordered" type="number" min="5" max="600" '
            f'name="timeout" value="{_e(config["timeout"])}"></label>'
            "</div>"
            '<div class="mt-4"><button type="submit" class="btn btn-primary">Save settings</button></div>'
            "</form>"
            '<p class="text-xs text-base-content/60">'
            "Folders are created when saved. Docker Toolkit only manages Compose projects under the "
            "Compose projects path, and never projects marked as owned by Reverse Proxy Toolkit."
            "</p></div></section>"
        )
        parts.append(
            '<section class="card card-border bg-base-100 mt-4"><div class="card-body gap-2">'
            '<h3 class="card-title text-base">Docker CLI</h3>'
            f'<p class="text-sm">Executable: <code>{_e(binary or "not found")}</code></p>'
            f'<p class="text-sm">Version: <code>{_e(version)}</code></p>'
            "</div></section>"
        )
        parts.append(
            '<script>'
            "document.getElementById('docker-settings-form').addEventListener('submit', function (event) {"
            "  event.preventDefault();"
            "  var body = new URLSearchParams(new FormData(event.target));"
            "  fetch('/api/docker/settings', {method: 'POST', body: body})"
            "    .then(function (r) { return r.json(); })"
            "    .then(function (data) {"
            "      if (window.zbcToast) window.zbcToast(data.message || 'Saved', !!data.ok);"
            "      if (data.ok) setTimeout(function () { location.reload(); }, 400);"
            "    })"
            "    .catch(function () { if (window.zbcToast) window.zbcToast('Request failed', false); });"
            "});</script>"
        )
        return {"{{DOCKER_SETTINGS}}": "".join(parts)}
    except Exception as exc:
        return {"{{DOCKER_SETTINGS}}": _error(exc)}


# --- JSON action handlers -------------------------------------------------------

def api_containers(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    try:
        binary = _binary()
        if not binary:
            return _fail("Docker CLI not found on PATH.")
        action = _field(payload, "action")
        rows = _list_containers(binary, True)
        target = _resolve(rows, _field(payload, "target"), "container")
        managed = next(
            (row for row in rows if (row["id"] or row["name"]) == target
             and (row["proxy"] or row.get("owner"))),
            None,
        )
        if managed:
            if managed.get("owner") == "database_toolkit":
                return _fail(
                    "This container is managed by Database Toolkit; "
                    "use /database/engines instead."
                )
            return _fail(
                "This container is managed by Reverse Proxy Toolkit; "
                f"use /proxy/{managed['proxy']} instead."
            )
        if action == "logs":
            ok, output = _run([binary, "logs", "--tail", "200", target], 30)
            return _ok("Loaded logs.", text=output) if ok else _fail(output)
        commands = {
            "start": [binary, "start", target],
            "stop": [binary, "stop", target],
            "restart": [binary, "restart", target],
            "remove": [binary, "rm", "-f", target],
        }
        if action not in commands:
            return _fail("Unknown container action.")
        ok, output = _run(commands[action], 60)
        if not ok:
            return _fail(output or f"Could not {action} the container.")
        return _ok(f"Container {action} completed.")
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


def api_compose(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    try:
        action = _field(payload, "action")
        config = settings()
        root = config["compose_root"]
        binary = _binary()
        if action in {"up", "down", "restart", "stop", "logs"}:
            if not binary:
                return _fail("Docker CLI not found on PATH.")
            directory = _project_dir(root, _field(payload, "project"))
            _assert_not_managed(directory)
            compose = _compose_file(directory)
            if compose is None:
                return _fail("No Compose file found in that project.")
            compose_cmd = _compose_command()
            if not compose_cmd:
                return _fail("Docker CLI or docker-compose was not found on PATH.")
            argv = {
                "up": [*compose_cmd, "-f", str(compose), "up", "-d", "--remove-orphans"],
                "down": [*compose_cmd, "-f", str(compose), "down"],
                "restart": [*compose_cmd, "-f", str(compose), "restart"],
                "stop": [*compose_cmd, "-f", str(compose), "stop"],
                "logs": [*compose_cmd, "-f", str(compose), "logs", "--tail", "200"],
            }[action]
            ok, output = _run(argv, int(config["timeout"]) if action != "logs" else 30)
            if not ok:
                return _fail(output or f"Compose {action} failed.")
            if action == "logs":
                return _ok("Loaded logs.", text=output)
            return _ok(f"Compose {action} completed for {directory.name}.")

        if action in {"node_container_deploy", "node_container_remove", "node_container_logs"}:
            node = _field(payload, "node")
            if not node or node == "local" or core_nodes is None:
                return _fail("Choose a registered Docker node.")
            valid = {item["key"] for item in core_nodes.public_nodes()}
            if node not in valid:
                return _fail("Unknown or disabled Docker node.")
            name = _field(payload, "name")
            if action == "node_container_deploy":
                ports = [
                    part.strip() for part in _field(payload, "ports").split(",")
                    if part.strip()
                ]
                env_vars: dict[str, str] = {}
                for line in _field(payload, "env_text").splitlines():
                    if "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    if key.strip():
                        env_vars[key.strip()] = value.strip()
                result = core_nodes.container_action(
                    node, "deploy", name, image=_field(payload, "image"),
                    ports=ports, env_vars=env_vars,
                )
            else:
                result = core_nodes.container_action(
                    node, "logs" if action == "node_container_logs" else "remove", name
                )
            if not result.get("ok"):
                return _fail(str(result.get("message") or "Action failed."))
            if action == "node_container_logs":
                return _ok(str(result.get("message") or "Loaded logs."),
                           text=str(result.get("output") or ""))
            return _ok(str(result.get("message") or "Action completed."))

        if action in {"node_up", "node_down"}:
            node = _field(payload, "node")
            if not node or node == "local" or core_nodes is None:
                return _fail("Choose a registered Docker node.")
            valid = {item["key"] for item in core_nodes.public_nodes()}
            if node not in valid:
                return _fail("Unknown or disabled Docker node.")
            directory = _project_dir(root, _field(payload, "project"))
            _assert_not_managed(directory)
            compose = _compose_file(directory)
            if compose is None:
                return _fail("No Compose file found in that project.")
            files: dict[str, str] = {}
            for path in sorted(directory.rglob("*")):
                if not path.is_file() or path.stat().st_size > _MAX_FILE_BYTES:
                    continue
                files[path.relative_to(directory).as_posix()] = path.read_text(
                    encoding="utf-8", errors="replace"
                )
            result = core_nodes.compose_action(
                node, "up" if action == "node_up" else "down", directory.name,
                compose=files.pop(compose.name, ""), env=files.pop(".env", ""),
                files=files,
            )
            if not result.get("ok"):
                return _fail(str(result.get("message") or "Deployment failed."))
            return _ok(str(result.get("message") or "Deployment completed."))

        if action == "new":
            directory = _project_dir(root, _field(payload, "name"), must_exist=False)
            if directory.exists():
                return _fail("A project with that name already exists.")
            directory.mkdir(parents=True)
            (directory / "compose.yaml").write_text(
                "# Edit this file with the Compose editor.\nservices: {}\n", encoding="utf-8"
            )
            (directory / ".env").write_text("", encoding="utf-8")
            return _ok(f"Created project {directory.name}.")

        directory = _project_dir(root, _field(payload, "project"))
        _assert_not_managed(directory)
        if action == "files":
            current = _field(payload, "file")
            if not current:
                compose = _compose_file(directory)
                current = compose.name if compose else ""
            target = _relative_path(current) if current else None
            content = ""
            if target and (directory / target).is_file():
                content = (directory / target).read_text(encoding="utf-8", errors="replace")
            return _ok("Loaded files.", current=current, content=content)

        if action in {"save", "new_file", "delete_file"}:
            relative = _relative_path(_field(payload, "file"))
            target = (directory / relative).resolve()
            if not target.is_relative_to(directory.resolve()):
                return _fail("File path escapes the project folder.")
            if action == "delete_file":
                if relative.name in COMPOSE_NAMES:
                    return _fail("The Compose file cannot be deleted; edit it instead.")
                if not target.is_file():
                    return _fail("File not found.")
                target.unlink()
                return _ok(f"Deleted {relative.as_posix()}.")
            content = _field(payload, "content")
            if len(content.encode("utf-8")) > _MAX_FILE_BYTES:
                return _fail("File is too large (200 KB limit).")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return _ok(f"Saved {relative.as_posix()}.")

        if action == "delete_project":
            if directory == Path(root).resolve() or directory.parent != Path(root).resolve():
                return _fail("Invalid project folder.")
            shutil.rmtree(directory)
            return _ok(f"Deleted project {directory.name}.")

        return _fail("Unknown Compose action.")
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


def api_volumes(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    try:
        binary = _binary()
        if not binary:
            return _fail("Docker CLI not found on PATH.")
        action = _field(payload, "action")
        if action == "prune":
            ok, output = _run([binary, "volume", "prune", "-f"], 60)
            return _ok("Unused volumes pruned.") if ok else _fail(output)
        if action == "create":
            name = _field(payload, "name").strip()
            if not _VOLUME_RE.match(name):
                return _fail("Invalid volume name.")
            driver = _field(payload, "driver", "local").strip() or "local"
            if not _DRIVER_RE.match(driver):
                return _fail("Invalid volume driver name.")

            def pairs(field: str, kind: str) -> list[str]:
                values: list[str] = []
                for line in _field(payload, field).splitlines():
                    item = line.strip()
                    if not item:
                        continue
                    if not _KV_RE.match(item) or len(values) >= 20:
                        raise ValueError(f"Invalid {kind}: {item[:80]}")
                    values.append(item)
                return values

            try:
                opts = pairs("opts", "driver option")
                labels = pairs("labels", "label")
            except ValueError as exc:
                return _fail(str(exc))

            raw_path = _field(payload, "path").strip()
            bound_path = ""
            if raw_path:
                if driver != "local":
                    return _fail("A host path is only supported by the local driver.")
                if len(raw_path) > 500 or "\x00" in raw_path or "\n" in raw_path:
                    return _fail("Invalid host path.")
                bound_path = str(Path(raw_path).expanduser().resolve())
                try:
                    Path(bound_path).mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    return _fail(f"Cannot create host folder: {exc}")
                opts = ["type=none", f"device={bound_path}", "o=bind"] + opts

            argv: list[str] = [binary, "volume", "create", "--driver", driver]
            for option in opts:
                argv += ["--opt", option]
            for label in labels:
                argv += ["--label", label]
            argv.append(name)
            ok, output = _run(argv, 30)
            if not ok:
                return _fail(output or f"Could not create volume {name}.")
            if bound_path:
                remember_volume_path(name, bound_path)
            return _ok(
                f"Created volume {name} (driver {driver})."
                + (f" Bound to {bound_path}." if bound_path else "")
            )
        if action == "remove":
            target = _resolve(
                _list_volumes(binary), _field(payload, "target"), "volume"
            )
            ok, output = _run([binary, "volume", "rm", target], 30)
            if not ok:
                return _fail(output or f"Could not remove volume {target}.")
            remember_volume_path(target, "", remove=True)
            return _ok(f"Removed volume {target}.")
        return _fail("Unknown volume action.")
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


def api_networks(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    try:
        binary = _binary()
        if not binary:
            return _fail("Docker CLI not found on PATH.")
        action = _field(payload, "action")
        if action == "prune":
            ok, output = _run([binary, "network", "prune", "-f"], 60)
            return _ok("Unused networks pruned.") if ok else _fail(output)
        if action == "create":
            name = _field(payload, "name").strip()
            driver = _field(payload, "driver", "bridge")
            if not _VOLUME_RE.match(name):
                return _fail("Invalid network name.")
            if driver not in _DRIVERS:
                return _fail("Unsupported network driver.")
            ok, output = _run([binary, "network", "create", "--driver", driver, name], 30)
            return _ok(f"Created network {name}.") if ok else _fail(output)
        if action == "remove":
            target = _resolve(
                _list_networks(binary), _field(payload, "target"), "network"
            )
            ok, output = _run([binary, "network", "rm", target], 30)
            return _ok(f"Removed network {target}.") if ok else _fail(output)
        return _fail("Unknown network action.")
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


def api_settings(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    if _field(payload, "action") != "save":
        return _fail("Unknown settings action.")
    try:
        return save_settings(payload)
    except (ValueError, OSError) as exc:
        return _fail(str(exc))


def api_service(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Status/start handler for the host Docker service."""
    try:
        action = _field(payload, "action")
        docker = _binary()
        if action == "status":
            status = _daemon(docker)
            result = _ok(
                status["message"], state=status["state"], version=status["version"]
            )
            if docker and status["state"] == "running":
                rows = [row for row in _list_containers(docker, True)
                        if not row["proxy"] and not row.get("owner")]
                result["running"] = sum(
                    1 for row in rows if row["status"].startswith("Up")
                )
                result["total"] = len(rows)
            return result
        if action == "start":
            ok, message = _start_docker()
            state = _daemon(docker, force=True)["state"]
            return _ok(message, state=state) if ok else _fail(message)
        return _fail("Unknown Docker service action.")
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


_DOCKER_HOME_SCRIPT = """
<script>
(function () {
  function update(data) {
    var badge = document.getElementById('docker-state-badge');
    if (!badge) return;
    var label = data.state === 'running' ? 'Available' :
      (data.state === 'cli_missing' ? 'CLI missing' : 'Daemon offline');
    badge.textContent = label;
    badge.className = 'badge badge-soft badge-' +
      (data.state === 'running' ? 'success' :
        (data.state === 'cli_missing' ? 'warning' : 'error'));
    var count = document.getElementById('docker-count');
    if (count) count.textContent = data.total == null ? '—' :
      (data.running + ' / ' + data.total + ' containers running');
    var start = document.getElementById('docker-start');
    if (start) start.classList.toggle('hidden', data.state !== 'stopped');
  }
  function refresh() {
    fetch('/api/docker/service?action=status', {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(update)
      .catch(function () {});
  }
  window.zbcDockerHomeStart = function () {
    fetch('/api/docker/service', {
      method: 'POST', body: new URLSearchParams({action: 'start'})
    })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (window.zbcToast) window.zbcToast(data.message || 'Done', !!data.ok);
        setTimeout(refresh, 1200);
      })
      .catch(function () { if (window.zbcToast) window.zbcToast('Request failed', false); });
  };
  refresh();
  setInterval(refresh, 5000);
})();
</script>
"""


def home_widget(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    """Fragment for the shared ``home_widgets`` hook on the homepage."""
    docker = _binary()
    status = _daemon(docker)
    state = status["state"]
    label = {
        "running": "Available", "stopped": "Daemon offline", "cli_missing": "CLI missing",
    }[state]
    kind = {"running": "success", "stopped": "error", "cli_missing": "warning"}[state]
    rows = (
        [row for row in _list_containers(docker, True)
         if not row["proxy"] and not row.get("owner")]
        if state == "running" else []
    )
    running = sum(1 for row in rows if row["status"].startswith("Up"))
    start_button = (
        '<button id="docker-start" type="button" class="btn btn-sm btn-warning" '
        'onclick="window.zbcDockerHomeStart()">Start Docker</button>'
        if state == "stopped" else
        '<button id="docker-start" type="button" class="btn btn-sm btn-warning hidden" '
        'onclick="window.zbcDockerHomeStart()">Start Docker</button>'
    )
    content = f"""<div class="card card-border bg-base-100">
  <div class="card-body gap-3">
    <div class="flex items-center justify-between gap-2">
      <h3 class="card-title text-base">Docker Toolkit</h3>
      <span id="docker-state-badge" class="badge badge-soft badge-{kind}">{label}</span>
    </div>
    <p id="docker-count" class="text-sm text-base-content/70">
      {running} / {len(rows)} containers running
    </p>
    <p class="text-xs text-base-content/60">
      {_e(status["message"] if state != "running" else f"Engine {status['version']}")}
    </p>
    <div class="card-actions justify-between">
      {start_button}
      <a class="btn btn-sm btn-ghost" href="/docker/containers">Manage</a>
    </div>
  </div>
</div>"""
    return {"{{DOCKER_WIDGET}}": content + _DOCKER_HOME_SCRIPT}


def nav_status(query: dict[str, list[str]] | None = None) -> list[dict[str, str]]:
    status = _daemon(_binary())
    if status["state"] == "cli_missing":
        return [{
            "label": "Docker CLI missing", "kind": "warning",
            "title": "Install Docker to use Docker Toolkit and the proxy toolkits.",
        }]
    if status["state"] == "stopped":
        return [{
            "label": "Docker offline", "kind": "error",
            "title": "Docker service is not running. Use Start Docker on a Docker Toolkit page.",
        }]
    return []
