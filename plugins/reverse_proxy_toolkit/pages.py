"""Trusted page handlers for the Reverse Proxy Toolkit plugin.

Only Caddy and HAProxy are implemented. ``proxy_core.py`` owns state, validation,
Compose generation and every Docker call; this module renders HTML and dispatches
the fixed actions declared in ``plugin.json``. Proxy keys are selected from the
core registry, and request data never becomes a command or an arbitrary path.
"""

from __future__ import annotations

import html
import importlib.util
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("zbc_reverse_proxy_core", HERE / "proxy_core.py")
if _spec is None or _spec.loader is None:
    raise RuntimeError("Cannot load proxy_core.py")
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)

try:  # core node registry (unavailable in older panels → local deployment only)
    import nodes as core_nodes
except ImportError:  # pragma: no cover - older panel
    core_nodes = None  # type: ignore[assignment]


def _registered_nodes() -> list[dict[str, Any]]:
    try:
        return list(core_nodes.public_nodes()) if core_nodes is not None else []
    except Exception:
        return []


def _node_options(current: str) -> str:
    options = ['<option value="local">This host (local)</option>']
    for node in _registered_nodes():
        selected = " selected" if node["key"] == current else ""
        options.append(
            f'<option value="{_e(node["key"])}"{selected}>'
            f'{_e(node["name"])} (Docker node)</option>'
        )
    return "".join(options)


def _remote_one(node_key: str, action: str, proxy: str, data: dict[str, Any]) -> dict[str, Any]:
    """Send one generated Compose project to a remote Docker worker."""
    changes = data["proxies"][proxy]
    glob = data["global"]
    meta = core.PROXIES[proxy]
    files: dict[str, str] = {
        meta["config_file"]: changes["config"].strip()
        or core.default_config(proxy, changes, glob)
    }
    for name, content in changes["files"].items():
        files["extra/" + name] = content
    if proxy == "caddy" and changes["plugins"]:
        files["Dockerfile"] = core.caddyfile_from_plugins(changes["plugins"])
    docker_action = "down" if action in {"down", "stop_all"} else "up"
    return core_nodes.compose_action(
        node_key, docker_action, f"zbc-proxy-{proxy}",
        compose=core.compose_text(proxy, changes, glob, relative=True),
        env=core.env_text(changes), files=files,
    )


def _remote(node_key: str, action: str, proxy: str = "") -> dict[str, Any] | None:
    """Deploy fixed Compose projects to a registered remote Docker node."""
    if not node_key or node_key == "local" or core_nodes is None:
        return None
    valid = {node["key"] for node in _registered_nodes()}
    if node_key not in valid:
        return _fail("Unknown or disabled Docker node.")
    data = core.state()
    if proxy:
        targets = [proxy]
    else:
        targets = [
            key for key in core.PROXIES
            if key in data["proxies"]
            and (action != "deploy_all" or data["proxies"][key]["enabled"])
        ]
    if not targets:
        return _ok("Nothing to do — no matching proxy projects.")
    messages: list[str] = []
    failed = False
    for key in targets:
        result = _remote_one(node_key, action, key, data)
        messages.append(str(result.get("message") or ""))
        failed = failed or not result.get("ok")
    message = " ".join(part for part in messages if part)
    return _fail(message) if failed else _ok(message or "Deployment completed.")


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _value(payload: dict[str, list[str]] | None, key: str, default: str = "") -> str:
    values = (payload or {}).get(key) or []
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
    return _intro("Reverse Proxy Toolkit", "This page could not be loaded.") + _alert(
        f"Error: {exc}", "error"
    )


def _legacy_banner(proxy: str | None = None) -> str:
    """Warn about config/files left by a previous plugin version."""
    files = core.legacy_files(proxy)
    if not files:
        return ""
    items = "".join(
        f'<li><code>{_e(item["path"])}</code> '
        f'<span class="text-base-content/60">({_e(item["size"])} bytes, '
        f'{_e(item["modified"])})</span></li>'
        for item in files[:30]
    )
    return (
        '<div class="alert alert-warning mb-4">'
        '<div class="w-full">'
        '<span class="font-semibold">Files from a previous version were found.</span> '
        "They may be incompatible with this version — review them before loading."
        f'<ul class="mt-2 list-disc ml-5 text-xs">{items}</ul>'
        '<div class="mt-3">'
        '<button type="button" class="btn btn-sm btn-warning" '
        'data-import-legacy '
        + (f'data-proxy="{_e(proxy)}" ' if proxy else "")
        + 'data-confirm="Overwrite the current config with files from the previous version?">'
        "Load into current version</button></div>"
        "</div></div>"
    )


def _post_js() -> str:
    """Shared POST/fetch helpers, kept outside f-strings for readable braces."""
    return """
<script>
(function () {
  function toast(message, ok) {
    if (window.zbcToast) window.zbcToast(message, ok);
    else console.log((ok ? 'OK: ' : 'Error: ') + message);
  }
  // All proxy actions are AJAX-only: never reload, so edits in other fields
  // stay in the DOM. An optional callback refreshes just the affected region.
  window.zbcProxyPost = function (url, fields, after) {
    var body = new URLSearchParams();
    Object.keys(fields).forEach(function (key) {
      var value = fields[key];
      if (Array.isArray(value)) value.forEach(function (item) { body.append(key, item); });
      else if (value !== undefined && value !== null) body.append(key, value);
    });
    return fetch(url, {method: 'POST', body: body})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        toast(data.message || (data.ok ? 'Done' : 'Failed'), !!data.ok);
        if (data.ok && typeof after === 'function') after(data);
        return data;
      })
      .catch(function () { toast('Request failed', false); });
  };
  document.querySelectorAll('[data-import-legacy]').forEach(function (button) {
    button.addEventListener('click', function () {
      if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
      window.zbcProxyPost('/api/proxy/settings', {
        action: 'import_legacy', proxy: button.dataset.proxy || ''
      });
    });
  });
})();
</script>
"""


def _proxy_script(proxy: str) -> str:
    """Page-specific controls for ports, env vars, plugins, files and deploy."""
    return """
<script>
(function () {
  var PROXY = '__PROXY__';
  function toast(message, ok) {
    if (window.zbcToast) window.zbcToast(message, ok);
    else console.log((ok ? 'OK: ' : 'Error: ') + message);
  }
  function input(name, css, value, placeholder) {
    var el = document.createElement('input');
    el.type = 'text'; el.name = name; el.className = css;
    el.value = value || '';
    if (placeholder) el.placeholder = placeholder;
    return el;
  }
  function collect(form, generate) {
    var fields = {action: 'save', proxy: PROXY};
    ['image', 'bind_ip', 'config'].forEach(function (name) {
      var el = form.elements[name];
      if (el) fields[name] = el.value;
    });
    var enabled = form.elements['enabled'];
    fields.enabled = enabled && enabled.checked ? '1' : '0';
    fields.port_host = []; fields.port_container = []; fields.port_protocol = [];
    form.querySelectorAll('[data-port-row]').forEach(function (row) {
      var host = row.querySelector('[name="port_host"]').value.trim();
      var container = row.querySelector('[name="port_container"]').value.trim();
      if (!host && !container) return;
      fields.port_host.push(host);
      fields.port_container.push(container || host);
      fields.port_protocol.push(row.querySelector('[name="port_protocol"]').value);
    });
    fields.env_key = []; fields.env_value = [];
    form.querySelectorAll('[data-env-row]').forEach(function (row) {
      fields.env_key.push(row.querySelector('[name="env_key"]').value.trim());
      fields.env_value.push(row.querySelector('[name="env_value"]').value);
    });
    fields.plugin = [];
    form.querySelectorAll('[data-plugin-row]').forEach(function (row) {
      var value = row.querySelector('[name="plugin"]').value.trim();
      if (value) fields.plugin.push(value);
    });
    if (generate) fields.generate = '1';
    return fields;
  }
  function refreshStatus() {
    fetch('/api/proxy/deploy?action=status&proxy=' + PROXY, {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var list = document.getElementById('proxy-status-list');
        if (!list) return;
        list.innerHTML = '';
        var lines = (data.ok && data.text ? data.text : '').split('\\n').filter(Boolean);
        if (!lines.length) lines = ['Not running.'];
        lines.forEach(function (line) {
          var item = document.createElement('li');
          item.textContent = line;
          list.appendChild(item);
        });
      })
      .catch(function () {});
  }
  function refreshFiles(selected) {
    fetch('/api/proxy/files?action=list&proxy=' + PROXY, {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (!data.ok || !data.files) return;
        var files = data.files;
        var names = Object.keys(files).sort();
        if (!selected || !(selected in files)) selected = names[0] || '';
        var list = document.getElementById('proxy-file-list');
        if (list) {
          list.innerHTML = '';
          if (!names.length) {
            list.textContent = 'No additional files yet.';
          } else {
            var menu = document.createElement('ul');
            menu.className = 'menu menu-sm bg-base-200 rounded-box w-full';
            names.forEach(function (name) {
              var item = document.createElement('li');
              var link = document.createElement('a');
              link.className = name === selected ? 'menu-active' : '';
              link.href = '/proxy/' + PROXY + '?file=' + encodeURIComponent(name);
              link.textContent = name;
              link.addEventListener('click', function (event) {
                event.preventDefault();
                history.replaceState(null, '', link.href);
                refreshFiles(name);
              });
              item.appendChild(link);
              menu.appendChild(item);
            });
            list.appendChild(menu);
          }
        }
        var editor = document.getElementById('proxy-file-editor');
        if (!editor) return;
        editor.innerHTML = '';
        if (!selected) {
          var note = document.createElement('p');
          note.className = 'text-sm text-base-content/60';
          note.textContent = 'Choose or add a file to edit it.';
          editor.appendChild(note);
          return;
        }
        var label = document.createElement('label');
        label.className = 'form-control';
        var heading = document.createElement('span');
        heading.className = 'label-text';
        heading.textContent = 'Editing ' + selected;
        var area = document.createElement('textarea');
        area.id = 'additional-content';
        area.className = 'textarea textarea-bordered w-full font-mono text-xs';
        area.rows = 12;
        area.spellcheck = false;
        area.value = files[selected];
        label.appendChild(heading); label.appendChild(area);
        editor.appendChild(label);
        var actions = document.createElement('div');
        actions.className = 'mt-2 flex flex-wrap gap-2';
        [['save', 'btn-primary', 'Save file'], ['delete', 'btn-error', 'Delete file']].forEach(function (spec) {
          var button = document.createElement('button');
          button.type = 'button';
          button.className = 'btn btn-sm ' + spec[1];
          button.dataset[spec[0] === 'save' ? 'fileSave' : 'fileDelete'] = '';
          button.dataset.file = selected;
          button.textContent = spec[2];
          actions.appendChild(button);
        });
        editor.appendChild(actions);
      })
      .catch(function () {});
  }
  function removeButton(element) {
    var button = document.createElement('button');
    button.type = 'button'; button.className = 'btn btn-xs btn-error';
    button.textContent = 'Remove';
    button.addEventListener('click', function () { element.remove(); });
    return button;
  }
  function addPort(host, container, protocol) {
    var element = document.createElement('div');
    element.className = 'flex flex-wrap items-center gap-2 mt-2';
    element.dataset.portRow = '';
    element.appendChild(input('port_host', 'input input-bordered input-sm w-24', host, 'host'));
    var colon = document.createElement('span'); colon.className = 'text-base-content/60'; colon.textContent = ':';
    element.appendChild(colon);
    element.appendChild(input('port_container', 'input input-bordered input-sm w-24', container, 'container'));
    var select = document.createElement('select');
    select.name = 'port_protocol'; select.className = 'select select-bordered select-sm';
    ['tcp', 'udp'].forEach(function (value) {
      var option = document.createElement('option');
      option.value = value; option.textContent = value;
      if (value === (protocol || 'tcp')) option.selected = true;
      select.appendChild(option);
    });
    element.appendChild(select);
    element.appendChild(removeButton(element));
    document.getElementById('ports-rows').appendChild(element);
  }
  function addEnv(key, value) {
    var element = document.createElement('div');
    element.className = 'flex flex-wrap gap-2 mt-2';
    element.dataset.envRow = '';
    element.appendChild(input('env_key', 'input input-bordered input-sm', key, 'VARIABLE'));
    element.appendChild(input('env_value', 'input input-bordered input-sm grow', value, 'value'));
    element.appendChild(removeButton(element));
    document.getElementById('env-rows').appendChild(element);
  }
  function addPlugin(value) {
    var element = document.createElement('div');
    element.className = 'flex flex-wrap items-center gap-2 mt-2';
    element.dataset.pluginRow = '';
    element.appendChild(input('plugin', 'input input-bordered input-sm grow font-mono', value, 'github.com/user/plugin@v1.0.0'));
    element.appendChild(removeButton(element));
    document.getElementById('plugin-rows').appendChild(element);
  }
  document.querySelectorAll('[data-remove-row]').forEach(function (button) {
    button.addEventListener('click', function () { button.closest('[data-port-row],[data-env-row],[data-plugin-row]').remove(); });
  });
  var portForm = document.getElementById('proxy-form');
  document.querySelectorAll('[data-add-port]').forEach(function (button) {
    button.addEventListener('click', function () { addPort('', '', 'tcp'); });
  });
  document.querySelectorAll('[data-port-preset]').forEach(function (select) {
    select.addEventListener('change', function () {
      var parts = select.value.split(':');
      if (parts.length === 2) addPort(parts[0], parts[1], 'tcp');
      select.value = '';
    });
  });
  document.querySelectorAll('[data-add-env]').forEach(function (button) {
    button.addEventListener('click', function () { addEnv('', ''); });
  });
  document.querySelectorAll('[data-add-plugin]').forEach(function (button) {
    button.addEventListener('click', function () {
      var input = document.getElementById('new-plugin');
      var value = input ? input.value.trim() : '';
      if (value) { addPlugin(value); input.value = ''; }
    });
  });
  document.querySelectorAll('[data-save-proxy]').forEach(function (button) {
    button.addEventListener('click', function () {
      window.zbcProxyPost('/api/proxy/config',
        collect(portForm, button.dataset.generate === '1'), function (data) {
          refreshStatus();
          if (data.config !== undefined && window.zbcProxySetConfig) {
            window.zbcProxySetConfig(data.config);
          }
          var ports = document.getElementById('proxy-ports-summary');
          if (ports && data.ports) {
            ports.textContent = data.ports.length ? data.ports.join(', ') : 'none';
          }
          var badge = document.getElementById('proxy-enabled-badge');
          if (badge) {
            badge.textContent = data.enabled ? 'Enabled' : 'Disabled';
            badge.className = 'badge badge-soft ' +
              (data.enabled ? 'badge-success' : 'badge-ghost');
          }
        });
    });
  });
  document.querySelectorAll('[data-proxy-action]').forEach(function (button) {
    button.addEventListener('click', function () {
      var picker = document.getElementById('proxy-node');
      window.zbcProxyPost('/api/proxy/deploy',
        {action: button.dataset.proxyAction, proxy: PROXY,
         node: picker ? picker.value : 'local'}, refreshStatus);
    });
  });
  document.querySelectorAll('[data-proxy-logs]').forEach(function (button) {
    button.addEventListener('click', function () {
      fetch('/api/proxy/deploy?action=logs&proxy=' + PROXY)
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data.ok) { toast(data.message || 'Failed', false); return; }
          var target = document.getElementById('proxy-log');
          if (target) { target.textContent = data.text || ''; target.classList.remove('hidden'); }
        })
        .catch(function () { toast('Request failed', false); });
    });
  });
  // Delegated so freshly rendered file buttons work after an AJAX update.
  document.addEventListener('click', function (event) {
    var target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    var save = target.closest('[data-file-save]');
    if (save) {
      var editor = document.getElementById('additional-content');
      window.zbcProxyPost('/api/proxy/files', {
        action: 'save', proxy: PROXY, file: save.dataset.file,
        content: editor ? editor.value : ''
      });
      return;
    }
    var remove = target.closest('[data-file-delete]');
    if (remove && window.confirm('Delete ' + remove.dataset.file + '?')) {
      window.zbcProxyPost('/api/proxy/files', {
        action: 'delete', proxy: PROXY, file: remove.dataset.file
      }, function () { refreshFiles(''); });
    }
  });
  var newFileButton = document.querySelector('[data-file-new]');
  if (newFileButton) {
    newFileButton.addEventListener('click', function () {
      var input = document.getElementById('new-file-name');
      if (!input || !input.value.trim()) { toast('Enter a file name', false); return; }
      var name = input.value.trim();
      input.value = '';
      window.zbcProxyPost('/api/proxy/files',
        {action: 'new', proxy: PROXY, file: name}, function () { refreshFiles(name); });
    });
  }
  document.querySelectorAll('[data-proxy-container]').forEach(function (button) {
    button.addEventListener('click', function () {
      if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
      window.zbcProxyPost('/api/proxy/container', {
        action: button.dataset.proxyContainer,
        proxy: PROXY,
        target: button.dataset.target || ''
      }, function () {
        refreshStatus();
        var card = button.closest('[data-container-card]');
        if (card) card.remove();
        var alert = document.getElementById('proxy-orphan-alert');
        if (alert) alert.remove();
      });
    });
  });
  // Deployment status is derived from the running containers, so poll it like
  // the rest of the live UI instead of only refreshing after our own actions.
  refreshStatus();
  setInterval(refreshStatus, 5000);
})();
</script>
""".replace("__PROXY__", proxy)


_SETTINGS_SCRIPT = """
<script>
(function () {
  function toast(message, ok) {
    if (window.zbcToast) window.zbcToast(message, ok);
    else console.log((ok ? 'OK: ' : 'Error: ') + message);
  }
  document.querySelectorAll('[data-proxy-settings]').forEach(function (button) {
    button.addEventListener('click', function () {
      if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
      var fields = {action: button.dataset.proxySettings};
      var form = document.getElementById('proxy-global-form');
      if (form) {
        var data = new URLSearchParams(new FormData(form));
        data.forEach(function (value, key) { fields[key] = value; });
      }
      if (button.dataset.networkFrom) {
        var el = document.querySelector(button.dataset.networkFrom);
        if (el) fields.network = el.value;
      }
      if (button.dataset.proxySettings === 'deploy_all' || button.dataset.proxySettings === 'stop_all') {
        var picker = document.getElementById('proxy-global-node');
        fields.node = picker ? picker.value : 'local';
      }
      window.zbcProxyPost('/api/proxy/settings', fields);
    });
  });
})();
</script>
"""


def _port_rows(ports: list[str]) -> str:
    rows = []
    for mapping in ports:
        host, _, rest = mapping.partition(":")
        container, _, protocol = rest.partition("/")
        rows.append(
            '<div class="flex flex-wrap items-center gap-2 mt-2" data-port-row>'
            f'<input class="input input-bordered input-sm w-24" name="port_host" value="{_e(host)}">'
            '<span class="text-base-content/60">:</span>'
            f'<input class="input input-bordered input-sm w-24" name="port_container" value="{_e(container)}">'
            '<select class="select select-bordered select-sm" name="port_protocol">'
            f'<option value="tcp"{" selected" if protocol != "udp" else ""}>tcp</option>'
            f'<option value="udp"{" selected" if protocol == "udp" else ""}>udp</option>'
            '</select>'
            '<button type="button" class="btn btn-xs btn-error" data-remove-row>Remove</button></div>'
        )
    return "".join(rows)


def _env_rows(env: dict[str, str]) -> str:
    return "".join(
        '<div class="flex flex-wrap gap-2 mt-2" data-env-row>'
        f'<input class="input input-bordered input-sm" name="env_key" value="{_e(key)}">'
        f'<input class="input input-bordered input-sm grow" name="env_value" value="{_e(value)}">'
        '<button type="button" class="btn btn-xs btn-error" data-remove-row>Remove</button></div>'
        for key, value in env.items()
    )


def _plugin_rows(plugins: list[str]) -> str:
    return "".join(
        '<div class="flex flex-wrap items-center gap-2 mt-2" data-plugin-row>'
        f'<input class="input input-bordered input-sm grow font-mono" name="plugin" value="{_e(item)}">'
        '<button type="button" class="btn btn-xs btn-error" data-remove-row>Remove</button></div>'
        for item in plugins
    )


def _file_list(proxy: str, files: dict[str, str], current: str) -> str:
    links = []
    for name in sorted(files):
        active = " menu-active" if name == current else ""
        links.append(
            f'<li><a class="{active}" href="/proxy/{proxy}?file={_e(name)}">{_e(name)}</a></li>'
        )
    if not links:
        return '<p class="text-sm text-base-content/60">No additional files yet.</p>'
    return f'<ul class="menu menu-sm bg-base-200 rounded-box w-full">{"".join(links)}</ul>'


def _config_editor(proxy: str, filename: str, value: str) -> str:
    """Textarea with a synchronised highlight layer, lint list and suggestions."""
    return f'''<div class="form-control mt-3">
  <span class="label-text">{_e(filename)} editor</span>
  <span class="label-text-alt text-base-content/60">Ctrl+Space for suggestions · Tab to accept · lint below</span>
  <div class="config-editor relative mt-1 overflow-hidden rounded-box border border-base-300 bg-base-100" data-config-editor="{_e(proxy)}" style="min-height:24rem">
    <pre class="config-highlight m-0 overflow-hidden p-3 font-mono text-xs leading-5 whitespace-pre-wrap break-words" aria-hidden="true"></pre>
    <textarea name="config" class="config-input absolute inset-0 h-full w-full resize-none overflow-auto bg-transparent p-3 font-mono text-xs leading-5 whitespace-pre-wrap break-words outline-none" spellcheck="false" wrap="soft">{_e(value)}</textarea>
  </div>
  <ul class="config-issues mt-2 space-y-1 text-xs"></ul>
  <div class="config-suggestions hidden mt-1 flex-wrap gap-1 rounded-box border border-base-300 bg-base-200 p-2 text-xs"></div>
</div>'''


def _EDITOR_SCRIPT() -> str:
    return r"""
<style>
  .config-input.editor-active {
    color: transparent;
    -webkit-text-fill-color: transparent;
    caret-color: #9333ea;
  }
</style>
<script>
(function () {
  var KEYWORDS = {
    caddy: ['admin','auto_https','email','local_certs','debug','http','https','respond','reverse_proxy',
      'file_server','root','index','encode','gzip','header','basic_auth','redir','rewrite','try_files',
      'route','handle','handle_errors','match','path','host','method','query','tls','import','log',
      'output','format','console','named','acme','upstream','header_up','header_down','transport',
      'insecure_skip_verify','balance','keepalive','health_check','status','body','close','inject',
      'replace','server','listener','bind','site'],
    haproxy: ['global','defaults','frontend','backend','listen','bind','mode','timeout','option','log',
      'daemon','user','group','chroot','pidfile','stats','acl','use_backend','default_backend','server',
      'balance','http-request','http-response','reqadd','rspadd','compression','errorfile','maxconn',
      'retries','redispatch','cookie','source','tcp-request','stick','capture','monitor-uri','http-check',
      'disabled','enabled','http','tcp','connect','client','check','inter','fall','rise','weight','addr',
      'port','ssl','verify','alpn','crt','resolvers','nameserver','resolve_retries','resolve','hold',
      'valid','other','refused','nx','retry','accepted','exposure','prefer','last','dns','peers','peer',
      'stick-table','table','log-format','unique-id-format','unique-id-header','http-errors','mailers',
      'mailer','errorloc','external-check','load-server-state-from-file','server-state-file',
      'server-state-base','http-reuse','no','http-request','http-response']
  };

  function esc(value) {
    return String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function highlightLine(line, mode) {
    var hash = line.indexOf('#');
    var code = hash >= 0 ? line.slice(0, hash) : line;
    var comment = hash >= 0 ? line.slice(hash) : '';
    var out = '';
    var pattern = /("(?:[^"\\]|\\.)*"|\{[\w.$-]+\}|[A-Za-z_][\w.-]*|\d+(?:\.\d+)?|[{}])/g;
    var last = 0;
    var match;
    while ((match = pattern.exec(code)) !== null) {
      out += esc(code.slice(last, match.index));
      var token = match[0];
      var cls = 'text-base-content';
      if (token.charAt(0) === '"') cls = 'text-warning';
      else if (token.charAt(0) === '{' && token.length > 2) cls = 'text-secondary';
      else if (token === '{' || token === '}') cls = 'text-primary font-bold';
      else if (/^\d/.test(token)) cls = 'text-info';
      else if (KEYWORDS[mode].indexOf(token.toLowerCase()) !== -1) cls = 'text-primary font-semibold';
      out += '<span class="' + cls + '">' + esc(token) + '</span>';
      last = match.index + token.length;
    }
    out += esc(code.slice(last));
    if (comment) out += '<span class="text-base-content/40">' + esc(comment) + '</span>';
    return out;
  }

  function lint(lines, mode) {
    var issues = [];
    var depth = 0;
    lines.forEach(function (line, index) {
      var trimmed = line.trim();
      if (!trimmed || trimmed.charAt(0) === '#') return;
      if (mode === 'caddy') {
        depth += (line.match(/\{/g) || []).length - (line.match(/\}/g) || []).length;
        if (depth < 0) issues.push({line: index + 1, text: 'Unexpected closing brace', kind: 'error'});
        var word = (trimmed.match(/^([A-Za-z_][\w_-]*)/) || [])[1];
        if (word && KEYWORDS.caddy.indexOf(word.toLowerCase()) === -1 &&
            trimmed.charAt(0) !== '@' && trimmed.charAt(0) !== '{' && word.indexOf('.') === -1) {
          issues.push({line: index + 1, text: 'Not in keyword list: ' + word, kind: 'warning'});
        }
      } else {
        var key = (trimmed.split(/\s+/)[0] || '').toLowerCase();
        if (KEYWORDS.haproxy.indexOf(key) === -1) {
          issues.push({line: index + 1, text: 'Not in keyword list: ' + key, kind: 'warning'});
        }
        if (/^ +\S/.test(line) && !/^ {2,}\S/.test(line)) {
          issues.push({line: index + 1,
            text: 'Use consistent indentation (at least two spaces)', kind: 'error'});
        }
      }
    });
    if (mode === 'caddy' && depth > 0) {
      issues.push({line: lines.length, text: 'Unclosed block (' + depth + ')', kind: 'error'});
    }
    return issues.slice(0, 20);
  }

  document.querySelectorAll('[data-config-editor]').forEach(function (wrap) {
    var mode = wrap.dataset.configEditor;
    var textarea = wrap.querySelector('.config-input');
    var pre = wrap.querySelector('.config-highlight');
    var panel = wrap.parentElement;
    var issues = panel.querySelector('.config-issues');
    var suggestions = panel.querySelector('.config-suggestions');
    var ctx = null;
    var selected = 0;

    function render() {
      var lines = textarea.value.split('\n');
      pre.innerHTML = lines.map(function (line) {
        return highlightLine(line || ' ', mode);
      }).join('\n');
      pre.scrollTop = textarea.scrollTop;
      var found = lint(lines, mode);
      issues.innerHTML = found.length
        ? found.map(function (item) {
            return '<li class="' + (item.kind === 'warning' ? 'text-warning' : 'text-error') +
              '">Line ' + item.line + ': ' + esc(item.text) + '</li>';
          }).join('')
        : '<li class="text-success">No syntax issues found.</li>';
    }

    function hide() {
      suggestions.classList.add('hidden');
      suggestions.innerHTML = '';
      ctx = null;
    }

    function tokenAt() {
      var before = textarea.value.slice(0, textarea.selectionStart);
      var match = before.match(/([A-Za-z_][A-Za-z0-9_.-]*)$/);
      if (!match || match[1].length < 2) return null;
      return {word: match[1], start: textarea.selectionStart - match[1].length,
        end: textarea.selectionStart};
    }

    function mark() {
      Array.prototype.forEach.call(suggestions.children, function (child, index) {
        child.className = 'badge badge-outline badge-sm cursor-pointer ' +
          (index === selected ? 'badge-primary' : '');
      });
    }

    function show() {
      if (!ctx) return;
      var list = KEYWORDS[mode].filter(function (word) {
        return word.indexOf(ctx.word.toLowerCase()) === 0 && word !== ctx.word;
      }).slice(0, 8);
      if (!list.length) return hide();
      selected = 0;
      suggestions.innerHTML = list.map(function (word) {
        return '<button type="button" data-value="' + esc(word) + '">' + esc(word) + '</button>';
      }).join('');
      suggestions.classList.remove('hidden');
      mark();
      Array.prototype.forEach.call(suggestions.children, function (child) {
        child.addEventListener('mousedown', function (event) {
          event.preventDefault();
          accept(child.dataset.value);
        });
      });
    }

    function accept(word) {
      if (!ctx) return;
      var value = textarea.value;
      textarea.value = value.slice(0, ctx.start) + word + value.slice(ctx.end);
      var position = ctx.start + word.length;
      textarea.setSelectionRange(position, position);
      textarea.focus();
      hide();
      render();
    }

    window.zbcProxySetConfig = function (text) {
      textarea.value = text || '';
      render();
    };
    textarea.classList.add('editor-active');
    render();
    textarea.addEventListener('input', function () { render(); ctx = tokenAt(); show(); });
    textarea.addEventListener('scroll', function () { pre.scrollTop = textarea.scrollTop; });
    textarea.addEventListener('keydown', function (event) {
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
  });
})();
</script>
"""


def render_proxy(proxy: str, query: dict[str, list[str]] | None = None) -> dict[str, str]:
    try:
        meta = core.PROXIES[proxy]
        data = core.state()
        config = data["proxies"][proxy]
        glob = data["global"]
        status = core.compose_status(proxy)
        parts = [_intro(
            meta["name"],
            f'Compose project: <code>{(core.PROJECTS / proxy)}</code>. Managed only here — '
            "Docker Toolkit excludes it.",
            '<span id="proxy-enabled-badge" class="badge badge-soft '
            f'{"badge-success" if config["enabled"] else "badge-ghost"}">'
            f'{"Enabled" if config["enabled"] else "Disabled"}</span>',
        )]
        parts.append(_legacy_banner(proxy))
        if not core.binary():
            parts.append(_alert(
                "Docker CLI not found on PATH. Install Docker to deploy proxies.", "warning"
            ))

        controls = "".join(
            f'<button type="button" class="btn btn-xs {css}" data-proxy-action="{action}">{label}</button>'
            for label, action, css in (
                ("Deploy", "up", "btn-success"), ("Restart", "restart", ""), ("Stop", "down", "btn-warning"),
            )
        )
        controls += (
            '<button type="button" class="btn btn-xs btn-ghost" data-proxy-logs>Logs</button>'
        )
        default_node = str(glob.get("deploy_node", "local"))
        node_picker = (
            '<label class="form-control"><span class="label-text">Deploy Compose to Docker node</span>'
            '<select id="proxy-node" class="select select-bordered select-xs w-full">'
            + _node_options(default_node) + '</select></label>'
        )
        parts.append(
            '<section class="card card-border bg-base-100 mb-4"><div class="card-body gap-2">'
            '<h3 class="card-title text-base">Deployment</h3>'
            f'<p class="text-sm">Network: <code>{_e(glob["network"])}</code> · Ports: '
            f'<code id="proxy-ports-summary">'
            f'{_e(", ".join(core.port_mappings(config)) or "none")}</code></p>'
            + node_picker
            + '<ul id="proxy-status-list" class="text-sm list-disc ml-5">'
            + ("".join(f"<li>{_e(line)}</li>" for line in status[:12])
               if status else "<li>Not running.</li>")
            + "</ul>"
            + f'<div class="flex flex-wrap gap-2">{controls}</div>'
            '<pre id="proxy-log" class="hidden max-h-80 overflow-auto rounded-box bg-base-300 p-3 text-xs whitespace-pre-wrap"></pre>'
            "</div></section>"
        )

        detected = [row for row in core.proxy_containers() if row["proxy"] == proxy]
        current_ids = core.compose_container_ids(proxy)
        orphans = [row for row in detected if row["id"] not in current_ids]
        if detected:
            existing = []
            for row in detected:
                orphan = row["id"] not in current_ids
                badge = (
                    '<span class="badge badge-soft badge-warning badge-sm">'
                    "From previous install</span>" if orphan else
                    '<span class="badge badge-soft badge-success badge-sm">Current</span>'
                )
                actions = (
                    '<div class="card-actions flex-wrap">'
                    + f'<button type="button" class="btn btn-xs btn-warning" '
                    f'data-proxy-container="stop" data-target="{_e(row["id"])}">Stop</button>'
                    + f'<button type="button" class="btn btn-xs btn-error ml-auto" '
                    f'data-proxy-container="remove" data-target="{_e(row["id"])}" '
                    f'data-confirm="Remove container {_e(row["name"])}?">Remove</button>'
                    + "</div>"
                ) if orphan else ""
                existing.append(
                    '<div class="card card-border bg-base-100" data-container-card>'
                    '<div class="card-body gap-2">'
                    '<div class="flex flex-wrap items-start justify-between gap-2">'
                    f'<div><h3 class="card-title text-base break-all">{_e(row["name"])}</h3>'
                    f'<p class="text-xs font-mono text-base-content/60">{_e(row["id"][:12])} · '
                    f'{_e(row["image"])}</p></div>{badge}</div>'
                    f'<p class="text-xs">{_e(row["status"])}</p>'
                    f'<p class="text-xs break-all">{_e(row["ports"] or "—")}</p>'
                    + actions + "</div></div>"
                )
            parts.append(
                '<section class="card card-border bg-base-100 mb-4"><div class="card-body gap-3">'
                '<h3 class="card-title text-base">Existing containers</h3>'
                + (
                    '<div id="proxy-orphan-alert" role="status" '
                    'class="alert alert-warning text-sm">'
                    "Containers from a previous install were found. They are not managed by the "
                    "current Compose project; stop/remove them or redeploy to replace them."
                    "</div>" if orphans else ""
                )
                + '<div class="grid grid-cols-1 gap-3">' + "".join(existing) + "</div>"
                + (
                    '<div class="card-actions">'
                    '<button type="button" class="btn btn-sm btn-primary ml-auto" '
                    'data-proxy-container="redeploy">Redeploy (remove old containers)</button>'
                    "</div>" if orphans else ""
                )
                + "</div></section>"
            )

        preset_options = "".join(
            f'<option value="{value}">{label}</option>'
            for value, label in (
                ("", "Add a port mapping…"), ("80:80", "80 → 80 (HTTP)"),
                ("443:443", "443 → 443 (HTTPS)"), ("8080:80", "8080 → 80"),
                ("8443:443", "8443 → 443"),
            )
        )
        plugin_section = ""
        if proxy == "caddy":
            plugin_section = (
                '<div class="mt-3 border-t border-base-300 pt-3">'
                '<span class="label-text">Caddy plugins (xcaddy build)</span>'
                f'<div id="plugin-rows">{_plugin_rows(config["plugins"])}</div>'
                '<div class="flex flex-wrap items-center gap-2 mt-2">'
                '<input id="new-plugin" class="input input-bordered input-sm grow font-mono" '
                'placeholder="github.com/empressmarissa/caddy-dns-spaceship@v1.2.0">'
                '<button type="button" class="btn btn-sm" data-add-plugin>Add plugin</button></div>'
                '<p class="text-xs text-base-content/60 mt-2">'
                "Each plugin is a Go module path with an optional @version. Saving builds a custom "
                "image from the generated Dockerfile; an empty list uses the stock "
                f'<code>{_e(config["image"])}</code> image.'
                "</p>"
                '<details class="mt-2"><summary class="cursor-pointer text-sm">Generated Dockerfile</summary>'
                f'<pre class="mt-2 rounded-box bg-base-300 p-3 text-xs whitespace-pre-wrap">{_e(core.caddyfile_from_plugins(config["plugins"])) if config["plugins"] else "No plugins — no custom build."}</pre>'
                "</details></div>"
            )

        parts.append(
            '<section class="card card-border bg-base-100"><div class="card-body gap-3">'
            f'<h3 class="card-title text-base">{_e(meta["name"])} settings</h3>'
            '<form id="proxy-form">'
            '<label class="flex items-center gap-2 text-sm">'
            '<input type="checkbox" name="enabled" class="checkbox checkbox-sm" '
            f'{"checked" if config["enabled"] else ""}> Enabled (included in Deploy all)'
            "</label>"
            '<div class="grid gap-3 md:grid-cols-2">'
            '<label class="form-control"><span class="label-text">Container image</span>'
            f'<input class="input input-bordered" name="image" value="{_e(config["image"])}"></label>'
            '<label class="form-control"><span class="label-text">Bind IP (host address for published ports)</span>'
            f'<input class="input input-bordered font-mono" name="bind_ip" spellcheck="false" '
            f'placeholder="0.0.0.0" value="{_e(config["bind_ip"])}"></label>'
            "</div>"
            '<p class="text-xs text-base-content/60">0.0.0.0 publishes on all host interfaces. '
            "Set a host IP such as <code>10.99.0.2</code> to expose the proxy only on that address."
            "</p>"
            '<div class="mt-3 border-t border-base-300 pt-3">'
            '<span class="label-text">Port selector</span>'
            f'<select class="select select-bordered select-sm" data-port-preset>{preset_options}</select>'
            f'<div id="ports-rows">{_port_rows(config["ports"])}</div>'
            '<button type="button" class="btn btn-xs mt-2" data-add-port>Add custom port</button>'
            "</div>"
            '<div class="mt-3 border-t border-base-300 pt-3">'
            '<span class="label-text">Environment variables</span>'
            f'<div id="env-rows">{_env_rows(config["env"])}</div>'
            '<button type="button" class="btn btn-xs mt-2" data-add-env>Add variable</button></div>'
            + plugin_section
            + _config_editor(proxy, meta["config_file"], config["config"])
            + '<div class="mt-3 flex flex-wrap gap-2">'
            '<button type="button" class="btn btn-primary" data-save-proxy>Save settings</button>'
            '<button type="button" class="btn" data-save-proxy data-generate="1">'
            "Load starter config</button></div>"
            "</form></div></section>"
        )

        files = config["files"]
        current_file = _value(query, "file")
        if current_file not in files:
            current_file = sorted(files)[0] if files else ""
        content = files.get(current_file, "")
        parts.append(
            '<section class="card card-border bg-base-100 mt-4"><div class="card-body gap-3">'
            '<h3 class="card-title text-base">Additional files</h3>'
            '<p class="text-xs text-base-content/60">'
            f'Stored in the project as <code>extra/</code> and mounted read-only at '
            f'<code>{_e(meta["extra_path"])}</code>, so the config can reference them.'
            "</p>"
            '<div class="grid gap-4 lg:grid-cols-[14rem_1fr]">'
            f'<div id="proxy-file-list">{_file_list(proxy, files, current_file)}</div>'
            "<div>"
            + '<div id="proxy-file-editor">'
            + (f'<label class="form-control"><span class="label-text">Editing <code>{_e(current_file)}</code></span>'
               f'<textarea id="additional-content" class="textarea textarea-bordered w-full font-mono text-xs" '
               f'rows="12" spellcheck="false">{_e(content)}</textarea></label>'
               f'<div class="mt-2 flex flex-wrap gap-2">'
               f'<button type="button" class="btn btn-sm btn-primary" data-file-save data-file="{_e(current_file)}">Save file</button>'
               f'<button type="button" class="btn btn-sm btn-error" data-file-delete data-file="{_e(current_file)}">Delete file</button>'
               "</div>" if current_file else '<p class="text-sm text-base-content/60">Choose or add a file to edit it.</p>')
            + "</div>"
            + '<div class="mt-4 flex flex-wrap items-end gap-2 border-t border-base-300 pt-3">'
            '<label class="form-control"><span class="label-text">New file name</span>'
            '<input id="new-file-name" class="input input-bordered input-sm" '
            'placeholder="certs/example.pem or extra.txt"></label>'
            '<button type="button" class="btn btn-sm" data-file-new>Add file</button></div>'
            "</div></div></div></section>"
        )
        parts.append(_post_js())
        parts.append(_proxy_script(proxy))
        parts.append(_EDITOR_SCRIPT())
        return {"{{PROXY_PAGE}}": "".join(parts)}
    except Exception as exc:
        return {"{{PROXY_PAGE}}": _error(exc)}


def render_caddy(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    return render_proxy("caddy", query)


def render_haproxy(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    return render_proxy("haproxy", query)


def render_settings(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    try:
        data = core.state()
        glob = data["global"]
        parts = [_intro(
            "Global settings", "Defaults shared by Caddy and HAProxy, plus bulk deployment controls.",
        )]
        parts.append(_legacy_banner())
        if not core.binary():
            parts.append(_alert("Docker CLI not found on PATH.", "warning"))
        rows = []
        for key, meta in core.PROXIES.items():
            config = data["proxies"][key]
            badge = (
                '<span class="badge badge-soft badge-success badge-sm">Enabled</span>'
                if config["enabled"] else
                '<span class="badge badge-soft badge-ghost badge-sm">Disabled</span>'
            )
            rows.append(
                "<tr>"
                f'<td>{_e(meta["name"])}</td><td>{badge}</td>'
                f'<td class="font-mono text-xs">{_e(config["bind_ip"])}</td>'
                f'<td>{len(config["config"].splitlines())} lines</td>'
                f'<td class="text-xs">{_e(", ".join(core.port_mappings(config)) or "—")}</td></tr>'
            )
        parts.append(
            '<section class="card card-border bg-base-100 mb-4"><div class="card-body gap-3">'
            '<h3 class="card-title text-base">Proxies</h3>'
            '<div class="overflow-x-auto"><table class="table table-sm table-zebra">'
            "<thead><tr><th>Proxy</th><th>State</th><th>Bind IP</th><th>Config</th>"
            "<th>Ports</th></tr></thead>"
            f'<tbody>{"".join(rows)}</tbody></table></div>'
            '<div class="flex flex-wrap items-end gap-2">'
            '<label class="form-control"><span class="label-text">Deploy Compose to Docker node</span>'
            '<select id="proxy-global-node" name="deploy_node" class="select select-bordered select-sm w-full">'
            + _node_options(str(glob.get("deploy_node", "local"))) + '</select></label>'
            '<button type="button" class="btn btn-sm btn-success" data-proxy-settings="deploy_all">'
            "Deploy all enabled</button>"
            '<button type="button" class="btn btn-sm btn-warning" data-proxy-settings="stop_all">'
            "Stop all</button></div></div></section>"
        )
        parts.append(
            '<section class="card card-border bg-base-100"><div class="card-body gap-3">'
            '<h3 class="card-title text-base">Defaults</h3>'
            '<form id="proxy-global-form"><div class="grid gap-3 md:grid-cols-2">'
            '<label class="form-control"><span class="label-text">Default external network</span>'
            f'<input class="input input-bordered" name="network" value="{_e(glob["network"])}"></label>'
            '<label class="form-control"><span class="label-text">ACME email (Caddy)</span>'
            f'<input class="input input-bordered" name="email" value="{_e(glob["email"])}"></label>'
            '<label class="form-control"><span class="label-text">Data / certificates path</span>'
            f'<input class="input input-bordered" name="data_root" value="{_e(glob["data_root"])}"></label>'
            '<label class="flex items-center gap-2 text-sm self-end pb-2">'
            '<input type="checkbox" name="auto_deploy" class="checkbox checkbox-sm" '
            f'{"checked" if glob["auto_deploy"] else ""}> Deploy on save when enabled'
            "</label></div>"
            '<div class="mt-3 flex flex-wrap items-end gap-2">'
            '<label class="form-control"><span class="label-text">Create a Docker network</span>'
            '<input id="new-network-name" class="input input-bordered input-sm" '
            'placeholder="proxy" maxlength="128"></label>'
            '<button type="button" class="btn btn-sm" data-proxy-settings="create_network" '
            'data-network-from="#new-network-name">Create network</button>'
            '<button type="button" class="btn btn-sm btn-primary" data-proxy-settings="save">'
            "Save defaults</button></div></form>"
            '<p class="text-xs text-base-content/60 mt-2">'
            "Nginx and Traefik are not implemented yet; their pages are intentionally absent."
            "</p></div></section>"
        )
        parts.append(_post_js())
        parts.append(_SETTINGS_SCRIPT)
        return {"{{PROXY_SETTINGS}}": "".join(parts)}
    except Exception as exc:
        return {"{{PROXY_SETTINGS}}": _error(exc)}


# --- JSON action handlers -------------------------------------------------------

def _proxy_key(payload: dict[str, list[str]] | None) -> str:
    key = _value(payload, "proxy")
    if key not in core.PROXIES:
        raise ValueError("Unknown proxy.")
    return key


def _deploy(proxy: str) -> tuple[bool, str]:
    data = core.state()
    config = data["proxies"][proxy]
    if not config["enabled"]:
        return False, f"{core.PROXIES[proxy]['name']} is disabled; enable it first."
    core.write_project_files(proxy, config, data["global"])
    compose_cmd = core.compose_command()
    if not compose_cmd:
        return False, "Docker CLI or docker-compose was not found on PATH."
    argv = [
        *compose_cmd, "-f", str(core.compose_file(proxy)), "up", "-d", "--remove-orphans"
    ]
    if proxy == "caddy" and config["plugins"]:
        argv.insert(-1, "--build")
    ok, output = core.run(argv, 180)
    return (True, f"{core.PROXIES[proxy]['name']} deployed.") if ok else (False, output)


def api_config(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    try:
        proxy = _proxy_key(payload)
        action = _value(payload, "action", "save")
        data = core.state()
        if action == "reset":
            data["proxies"][proxy]["config"] = ""
            core.write_state(data)
            core.write_project_files(
                proxy, data["proxies"][proxy], data["global"], generate=True
            )
            return _ok(f"Generated a fresh config for {core.PROXIES[proxy]['name']}.")
        if action != "save":
            return _fail("Unknown proxy configuration action.")
        changes = core.validate_proxy_changes(proxy, payload or {})
        enabled = _value(payload, "enabled", "") in {"1", "true", "on", "yes"}
        generate = _value(payload, "generate", "") in {"1", "true", "on", "yes"}
        data["proxies"][proxy] = {**changes, "enabled": enabled}
        directory = core.write_project_files(
            proxy, changes, data["global"], generate=generate
        )
        data["proxies"][proxy]["config"] = (
            directory / core.PROXIES[proxy]["config_file"]
        ).read_text(encoding="utf-8")
        core.write_state(data)
        message = f"Saved {core.PROXIES[proxy]['name']} settings."
        if enabled and data["global"]["auto_deploy"]:
            ok, result = _deploy(proxy)
            message += " " + result
            if not ok:
                return _fail(message)
        return _ok(
            message, config=data["proxies"][proxy]["config"],
            enabled=bool(data["proxies"][proxy]["enabled"]),
            ports=core.port_mappings(changes),
            bind_ip=changes["bind_ip"],
        )
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


def api_container(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Inspect or clean up proxy containers left behind by an update."""
    try:
        proxy = _proxy_key(payload)
        action = _value(payload, "action")
        docker = core.binary()
        if not docker:
            return _fail("Docker CLI not found on PATH.")
        found = [row for row in core.proxy_containers() if row["proxy"] == proxy]
        if action == "list":
            return _ok("Loaded containers.", containers=found)
        if action == "redeploy":
            current = core.compose_container_ids(proxy)
            stale = [row["id"] for row in found if row["id"] and row["id"] not in current]
            if stale:
                ok, output = core.run([docker, "rm", "-f", *stale], 60)
                if not ok:
                    return _fail(output or "Could not remove the old containers.")
            ok, message = _deploy(proxy)
            return _ok(message) if ok else _fail(message)
        if action in {"stop", "remove"}:
            target = _value(payload, "target").strip()
            row = next((item for item in found if item["id"] == target), None)
            if row is None:
                return _fail("Unknown proxy container.")
            argv = [docker, "stop", target] if action == "stop" else [docker, "rm", "-f", target]
            ok, output = core.run(argv, 60)
            if not ok:
                return _fail(output or f"Could not {action} the container.")
            return _ok(f"Container {action} completed for {row['name']}.")
        return _fail("Unknown proxy container action.")
    except ValueError as exc:
        return _fail(str(exc))
    except OSError as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


def api_files(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    try:
        proxy = _proxy_key(payload)
        action = _value(payload, "action")
        data = core.state()
        config = data["proxies"][proxy]
        files = dict(config["files"])
        if action == "list":
            return _ok("Loaded files.", files=files)
        relative = core.safe_relative(_value(payload, "file"), "file")
        name = relative.as_posix()
        reserved = {
            core.PROXIES[proxy]["config_file"], "compose.yaml", ".env", "Dockerfile",
        }
        if name in reserved:
            return _fail("That file is managed by the proxy itself; edit it on the main form.")
        if action == "save":
            content = _value(payload, "content")
            if len(content.encode("utf-8")) > core._MAX_FILE_BYTES:
                return _fail("File is too large (200 KB limit).")
            files[name] = content
        elif action == "new":
            if name in files:
                return _fail("That file already exists.")
            files[name] = ""
        elif action == "delete":
            if name not in files:
                return _fail("File not found.")
            files.pop(name)
        else:
            return _fail("Unknown file action.")
        config["files"] = files
        core.write_state(data)
        core.write_project_files(proxy, config, data["global"])
        verb = {"save": "Saved", "new": "Added", "delete": "Deleted"}[action]
        return _ok(f"{verb} {name}.")
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


def api_deploy(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    try:
        action = _value(payload, "action")
        if action == "summary":
            # Page-wide status: no proxy key needed, so handle it before the
            # per-proxy key lookup below.
            state = core.state()
            enabled = [key for key, value in state["proxies"].items() if value["enabled"]]
            deployed = [key for key in core.PROXIES if core.compose_file(key).is_file()]
            running = [key for key in core.PROXIES if core.compose_status(key)]
            return _ok(
                "Loaded summary.", enabled=enabled, deployed=deployed, running=running,
                names={key: core.PROXIES[key]["name"] for key in core.PROXIES},
            )
        proxy = _proxy_key(payload)
        if action in {"up", "down", "restart"}:
            node_key = _value(payload, "node") or str(
                core.state()["global"].get("deploy_node", "local")
            )
            remote = _remote(node_key, action, proxy)
            if remote is not None:
                return remote
            if node_key not in {"", "local"}:
                return _fail("Unknown or disabled node.")
        compose_cmd = core.compose_command()
        if not compose_cmd:
            return _fail("Docker CLI or docker-compose was not found on PATH.")
        file = core.compose_file(proxy)
        if action == "status":
            return _ok("Loaded status.", text="\n".join(core.compose_status(proxy)))
        if action == "logs":
            if not file.is_file():
                return _fail("No Compose project has been saved yet.")
            ok, output = core.run(
                [*compose_cmd, "-f", str(file), "logs", "--tail", "200"], 30
            )
            return _ok("Loaded logs.", text=output) if ok else _fail(output)
        if action == "up":
            ok, message = _deploy(proxy)
            return _ok(message) if ok else _fail(message)
        if action == "down":
            if not file.is_file():
                return _fail("No Compose project has been saved yet.")
            ok, output = core.run([*compose_cmd, "-f", str(file), "down"], 120)
            return _ok(f"{core.PROXIES[proxy]['name']} stopped.") if ok else _fail(output)
        if action == "restart":
            data = core.state()
            core.write_project_files(proxy, data["proxies"][proxy], data["global"])
            ok, output = core.run(
                [*compose_cmd, "-f", str(file), "up", "-d", "--force-recreate"], 180
            )
            return _ok(f"{core.PROXIES[proxy]['name']} restarted.") if ok else _fail(output)
        return _fail("Unknown deployment action.")
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


def api_settings(payload: dict[str, list[str]] | None = None) -> dict[str, Any]:
    try:
        action = _value(payload, "action", "save")
        data = core.state()
        if action in {"deploy_all", "stop_all"}:
            node_key = _value(payload, "node") or str(
                data["global"].get("deploy_node", "local")
            )
            remote = _remote(node_key, action)
            if remote is not None:
                return remote
            if node_key not in {"", "local"}:
                return _fail("Unknown or disabled node.")
        docker = core.binary()
        if action == "save":
            changes = core.validate_global_changes(payload or {})
            Path(changes["data_root"]).mkdir(parents=True, exist_ok=True)
            data["global"] = changes
            core.write_state(data)
            return _ok("Global proxy settings saved.")
        if action == "import_legacy":
            requested = _value(payload, "proxy")
            proxy = requested if requested in core.PROXIES else None
            count, copied = core.import_legacy_files(proxy)
            if not count:
                return _fail("No previous-version files were found to load.")
            return _ok(
                f"Loaded {count} file(s) from the previous version: "
                + ", ".join(copied[:8])
            )
        if action == "create_network":
            name = _value(payload, "network").strip()
            if not core._NETWORK_RE.match(name):
                return _fail("Invalid network name.")
            if not docker:
                return _fail("Docker CLI not found on PATH.")
            ok, output = core.run([docker, "network", "create", name], 30)
            return _ok(f"Created network {name}.") if ok else _fail(output)
        if action in {"deploy_all", "stop_all"}:
            if not docker:
                return _fail("Docker CLI not found on PATH.")
            compose_cmd = core.compose_command() if action == "stop_all" else []
            if action == "stop_all" and not compose_cmd:
                return _fail("Docker CLI or docker-compose was not found on PATH.")
            messages: list[str] = []
            failed = False
            for proxy in core.PROXIES:
                file = core.compose_file(proxy)
                if action == "deploy_all":
                    if not data["proxies"][proxy]["enabled"]:
                        continue
                    ok, message = _deploy(proxy)
                else:
                    if not file.is_file():
                        continue
                    ok, output = core.run([*compose_cmd, "-f", str(file), "down"], 120)
                    message = f"{core.PROXIES[proxy]['name']} stopped." if ok else output
                messages.append(message)
                failed = failed or not ok
            if not messages:
                return _fail("Nothing to do — no matching proxy projects.")
            result = _ok(" ".join(messages))
            return _fail(result["message"]) if failed else result
        return _fail("Unknown global settings action.")
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Unexpected error: {exc}")


_PROXY_HOME_SCRIPT = """
<script>
(function () {
  function update(data) {
    var badge = document.getElementById('proxy-state-badge');
    if (!badge) return;
    var enabled = data.enabled || [], running = data.running || [];
    var label = enabled.length ? (running.length + ' / ' + enabled.length + ' running') : 'No proxies enabled';
    badge.textContent = label;
    badge.className = 'badge badge-soft badge-' +
      (!enabled.length ? 'warning' : (running.length === enabled.length ? 'success' : 'error'));
    var list = document.getElementById('proxy-detail');
    if (list && data.names) {
      list.textContent = Object.keys(data.names).map(function (key) {
        var state = running.indexOf(key) !== -1 ? 'running' :
          ((data.deployed || []).indexOf(key) !== -1 ? 'deployed' : 'not deployed');
        return data.names[key] + ': ' + state;
      }).join(' · ');
    }
  }
  function refresh() {
    fetch('/api/proxy/deploy?action=summary', {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(update)
      .catch(function () {});
  }
  window.zbcProxyHomeDeploy = function () {
    fetch('/api/proxy/settings', {
      method: 'POST', body: new URLSearchParams({action: 'deploy_all'})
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
    state = core.state()
    enabled = [key for key, value in state["proxies"].items() if value["enabled"]]
    running = [key for key in core.PROXIES if core.compose_status(key)]
    label = (
        f"{len(running)} / {len(enabled)} running" if enabled else "No proxies enabled"
    )
    kind = (
        "warning" if not enabled else
        ("success" if len(running) == len(enabled) else "error")
    )
    detail = " · ".join(
        f"{meta['name']}: {'running' if key in running else 'stopped'}"
        for key, meta in core.PROXIES.items()
    )
    content = f"""<div class="card card-border bg-base-100">
  <div class="card-body gap-3">
    <div class="flex items-center justify-between gap-2">
      <h3 class="card-title text-base">Reverse Proxy Toolkit</h3>
      <span id="proxy-state-badge" class="badge badge-soft badge-{kind}">{label}</span>
    </div>
    <p id="proxy-detail" class="text-sm text-base-content/70">{_e(detail)}</p>
    <p class="text-xs text-base-content/60">
      Caddy and HAProxy Compose projects are managed only from this plugin.
    </p>
    <div class="card-actions justify-between">
      <button type="button" class="btn btn-sm btn-success" onclick="window.zbcProxyHomeDeploy()">Deploy all enabled</button>
      <a class="btn btn-sm btn-ghost" href="/proxy/settings">Manage</a>
    </div>
  </div>
</div>"""
    return {"{{PROXY_WIDGET}}": content + _PROXY_HOME_SCRIPT}


def nav_status(query: dict[str, list[str]] | None = None) -> list[dict[str, str]]:
    enabled = [
        core.PROXIES[key]["name"]
        for key, config in core.state()["proxies"].items()
        if config["enabled"]
    ]
    alerts: list[dict[str, str]] = []
    if enabled:
        alerts.append({
            "label": f"{len(enabled)} proxy(ies) enabled",
            "kind": "info",
            "title": "Enabled in Reverse Proxy Toolkit: " + ", ".join(enabled),
        })
    stale = [
        row for row in core.proxy_containers()
        if row["proxy"] and row["id"] not in core.compose_container_ids(row["proxy"])
    ]
    if stale:
        alerts.append({
            "label": "Unmanaged proxy container",
            "kind": "warning",
            "title": "Container(s) left by a previous install; manage them on the proxy page.",
        })
    if core.legacy_files():
        alerts.append({
            "label": "Legacy proxy config",
            "kind": "warning",
            "title": "Config/files from a previous version found; load them from the global settings page.",
        })
    return alerts
