"""Trusted page handlers for the DDNS Toolkit plugin.

The core app calls the ``render_*``, ``api_ddns``, ``ddns_status`` and
``home_widget`` handlers declared in ``plugin.json``. All provider traffic is
done by ``ddns_core`` with fixed HTTPS URLs and standard-library HTTP; form
values only select an endpoint action or a validated setting, never a command
or a URL. The module also exports a scheduler job type, which the core discovers
through ``SCHEDULER_JOBS`` (no manifest change needed).
"""

from __future__ import annotations

import html
import importlib.util
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent.parent.parent
CONTROL_PANEL = WORKSPACE / "zerrkit" / "control_panel"
if str(CONTROL_PANEL) not in sys.path:
    sys.path.insert(0, str(CONTROL_PANEL))

# The core loads this file through importlib, so the plugin folder is not on
# sys.path; load the sibling module explicitly (same pattern as the proxy plugin).
_spec = importlib.util.spec_from_file_location("zbc_ddns_core", HERE / "ddns_core.py")
if _spec is None or _spec.loader is None:
    raise RuntimeError("Cannot load ddns_core.py")
ddns_core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ddns_core)

try:
    import scheduler as _scheduler
except ImportError:  # standalone import without the core app on sys.path
    _scheduler = None


SCHEDULER_JOBS = {
    "ddns_sync": {
        "label": "DDNS sync",
        "description": "Sync all enabled DDNS endpoints with their DNS providers.",
        "handler": "scheduled_sync",
        "default_config": {"managed_by": "ddns_toolkit"},
    }
}


def scheduled_sync(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Handler invoked by the core scheduler for the ``ddns_sync`` job type."""
    return ddns_core.sync_endpoints()


# --- small helpers ---------------------------------------------------------------

def _e(value: Any, *, quote: bool = True) -> str:
    return html.escape(str(value), quote=quote)


def _field(query: dict[str, list[str]], name: str, default: str = "") -> str:
    values = (query or {}).get(name) or []
    return str(values[0]) if values else default


def _ok(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": True, "message": message, **extra}


def _fail(message: str) -> dict[str, Any]:
    return {"ok": False, "message": message}


def _intro(title: str, text: str, buttons: str = "") -> str:
    return (
        '<div class="mb-4 flex flex-wrap items-center justify-between gap-2">'
        f'<div><h2 class="text-xl font-semibold">{_e(title)}</h2>'
        f'<p class="text-sm text-base-content/60">{_e(text)}</p></div>{buttons}</div>'
    )


def _script() -> str:
    """Shared AJAX helper, kept as a plain string to avoid f-string braces."""
    return """
<script>
(function () {
  if (!window.zbcDdnsPost) {
    window.zbcDdnsPost = function (fields, reload) {
      var body = new URLSearchParams();
      Object.keys(fields).forEach(function (key) {
        if (fields[key] !== undefined && fields[key] !== null) body.append(key, fields[key]);
      });
      fetch('/api/ddns', {method: 'POST', body: body})
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (window.zbcToast) window.zbcToast(data.message || (data.ok ? 'Done' : 'Failed'), !!data.ok);
          if (data.ok && reload) setTimeout(function () { location.reload(); }, 400);
        })
        .catch(function () {
          if (window.zbcToast) window.zbcToast('Request failed', false);
        });
    };
  }
  window.zbcDdnsForm = function (form, action) {
    var fields = {action: action};
    new FormData(form).forEach(function (value, key) { fields[key] = value; });
    window.zbcDdnsPost(fields, true);
  };
  document.addEventListener('submit', function (event) {
    var button = event.target.querySelector('[data-confirm]');
    if (button && !window.confirm(button.dataset.confirm)) event.preventDefault();
  });
})();
</script>
"""


def _provider_options(selected: str) -> str:
    return "\n".join(
        f'          <option value="{_e(key)}"{" selected" if key == selected else ""}>{_e(info["label"])}</option>'
        for key, info in ddns_core.PROVIDERS.items()
    )


def _credential_fields(provider: str, credentials: dict[str, str]) -> str:
    fields = ddns_core.PROVIDERS.get(provider, {}).get("credentials", ())
    if not fields:
        return ""
    rows: list[str] = []
    for field in fields:
        value = ddns_core.mask_secret(credentials.get(field, ""))
        label = field.replace("_", " ").title()
        rows.append(
            f'          <label class="form-control">\n'
            f'            <span class="label-text">{_e(label)}</span>\n'
            f'            <input class="input input-sm w-full" type="text" autocomplete="off" '
            f'name="cred_{_e(field)}" value="{_e(value)}" placeholder="value or ${{ENV_NAME}}">\n'
            f'          </label>'
        )
    return (
        '<div class="grid gap-3 sm:grid-cols-2">\n'
        + "\n".join(rows)
        + "\n        </div>"
    )


def _endpoint_form(settings: dict[str, Any], edit_id: str) -> str:
    existing = ddns_core.find_endpoint(settings, edit_id) if edit_id else None
    endpoint = existing or {
        "name": "", "provider": "spaceship", "domain": "", "record": "@",
        "type": "A", "ttl": 3600, "ip": "", "zone_id": "", "credentials": {},
    }
    provider = str(endpoint["provider"])
    hint = ddns_core.PROVIDERS.get(provider, {}).get("hint", "")
    return f"""      <details class="collapse collapse-arrow bg-base-100"{" open" if existing else ""}>
        <summary class="collapse-title font-medium">{'Edit endpoint' if existing else 'Add endpoint'}</summary>
        <div class="collapse-content">
          <form id="ddns-endpoint-form" class="grid gap-3 py-2">
            <input type="hidden" name="id" value="{_e(endpoint.get('id') or '')}">
            <div class="grid gap-3 sm:grid-cols-2">
              <label class="form-control">
                <span class="label-text">Name</span>
                <input class="input input-sm w-full" type="text" name="name" maxlength="60" required value="{_e(endpoint['name'])}" placeholder="Home A record">
              </label>
              <label class="form-control">
                <span class="label-text">DNS provider</span>
                <select class="select select-sm w-full" name="provider">
{_provider_options(provider)}
                </select>
              </label>
            </div>
            <div class="grid gap-3 sm:grid-cols-3">
              <label class="form-control">
                <span class="label-text">Domain</span>
                <input class="input input-sm w-full" type="text" name="domain" maxlength="253" required value="{_e(endpoint['domain'])}" placeholder="example.com">
              </label>
              <label class="form-control">
                <span class="label-text">Record</span>
                <input class="input input-sm w-full" type="text" name="record" maxlength="80" required value="{_e(endpoint['record'])}" placeholder="@ or home">
              </label>
              <label class="form-control">
                <span class="label-text">Type</span>
                <select class="select select-sm w-full" name="type">
                  <option value="A"{" selected" if endpoint['type'] == 'A' else ""}>A (IPv4)</option>
                  <option value="AAAA"{" selected" if endpoint['type'] == 'AAAA' else ""}>AAAA (IPv6)</option>
                </select>
              </label>
            </div>
            <div class="grid gap-3 sm:grid-cols-3">
              <label class="form-control">
                <span class="label-text">TTL (seconds or ${{ENV_NAME}})</span>
                <input class="input input-sm w-full" type="text" name="ttl" maxlength="200" value="{_e(endpoint['ttl'])}" placeholder="3600 or ${{DDNS_TTL}}">
              </label>
              <label class="form-control">
                <span class="label-text">Fixed IP (optional)</span>
                <input class="input input-sm w-full" type="text" name="ip" maxlength="200" value="{_e(endpoint.get('ip') or '')}" placeholder="auto or ${{ENV_NAME}}">
              </label>
              <label class="form-control">
                <span class="label-text">Cloudflare zone ID</span>
                <input class="input input-sm w-full" type="text" name="zone_id" maxlength="64" value="{_e(endpoint.get('zone_id') or '')}" placeholder="only for Cloudflare">
              </label>
            </div>
{_credential_fields(provider, endpoint.get('credentials') or {})}
            <label class="flex items-center gap-2 text-sm">
              <input class="checkbox checkbox-sm" type="checkbox" name="enabled" value="1"{" checked" if endpoint.get('enabled', True) else ""}>
              Enabled
            </label>
            <p class="text-xs text-base-content/60">{_e(hint)} Credentials showing **** are saved; leave them blank or masked to keep them. TTL is sent to Spaceship and Cloudflare (DuckDNS and No-IP do not expose a TTL).</p>
            <div class="card-actions">
              <button type="button" class="btn btn-sm btn-primary" onclick="zbcDdnsForm(document.getElementById('ddns-endpoint-form'), 'save_endpoint')">Save endpoint</button>
              <a class="btn btn-sm btn-ghost" href="/ddns">Cancel</a>
            </div>
          </form>
        </div>
      </details>"""


def _endpoint_cards(settings: dict[str, Any]) -> str:
    cards: list[str] = []
    for endpoint in settings.get("endpoints", []):
        identifier = _e(endpoint.get("id") or "")
        name = _e(endpoint.get("name") or "endpoint")
        provider = ddns_core.PROVIDERS.get(
            str(endpoint.get("provider")), {"label": endpoint.get("provider")}
        )["label"]
        record = _e(ddns_core.full_name(endpoint))
        try:
            ttl_display = f"{ddns_core.resolve_ttl(endpoint, settings)}s"
        except ValueError:
            ttl_display = f"{_e(endpoint.get('ttl'))} (unresolved)"
        last_sync = _e(endpoint.get("last_sync") or "—")
        result = str(endpoint.get("last_result") or "n/a")
        result_class = {"success": "badge-success", "failed": "badge-error"}.get(result, "badge-ghost")
        enabled_badge = (
            '<span class="badge badge-sm badge-soft badge-success">Enabled</span>'
            if endpoint.get("enabled", True) else
            '<span class="badge badge-sm badge-soft badge-ghost">Disabled</span>'
        )
        cards.append(f"""        <article class="card card-border bg-base-100">
          <div class="card-body gap-2">
            <div class="flex flex-wrap items-start justify-between gap-2">
              <div class="min-w-0">
                <h3 class="card-title text-base break-words">{name}</h3>
                <p class="text-xs text-base-content/60"><code class="break-all">{record}</code> &middot; {_e(endpoint.get('type'))} &middot; TTL {ttl_display}</p>
              </div>
              <div class="flex flex-col items-end gap-1">
                {enabled_badge}
                <span class="badge badge-sm badge-soft badge-info">{_e(provider)}</span>
                <span class="badge badge-sm badge-soft {result_class}">{_e(result)}</span>
              </div>
            </div>
            <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
              <dt class="text-base-content/60">Last sync</dt><dd>{last_sync}</dd>
              <dt class="text-base-content/60">Last IP</dt><dd><code>{_e(endpoint.get('last_ip') or '—')}</code></dd>
            </dl>
            <div class="card-actions flex-wrap gap-2">
              <a class="btn btn-sm btn-ghost" href="/ddns?edit={identifier}">Edit</a>
              <button type="button" class="btn btn-sm" onclick="zbcDdnsPost({{action: 'test_endpoint', id: '{identifier}'}}, true)">Sync now</button>
              <button type="button" class="btn btn-sm btn-ghost" onclick="zbcDdnsPost({{action: 'toggle_endpoint', id: '{identifier}'}}, true)">{'Disable' if endpoint.get('enabled', True) else 'Enable'}</button>
              <button type="button" class="btn btn-sm btn-error" data-confirm="Delete {name}?" onclick="zbcDdnsPost({{action: 'delete_endpoint', id: '{identifier}'}}, true)">Delete</button>
            </div>
          </div>
        </article>""")
    return "\n".join(cards) or (
        '<article class="card card-border bg-base-100"><div class="card-body">'
        '<p class="text-base-content/60">No endpoints yet. Add one below, then run a sync.</p>'
        '</div></article>'
    )


def render_endpoints(query: dict[str, list[str]]) -> dict[str, str]:
    settings = ddns_core.load_settings()
    status = ddns_core.status()
    buttons = (
        '<button type="button" class="btn btn-sm btn-primary" '
        "onclick=\"zbcDdnsPost({action: 'sync'}, true)\">Sync all now</button>"
    )
    content = _intro(
        "DDNS endpoints",
        f"{status['enabled']} of {status['total']} endpoints enabled · last sync "
        f"{status['last_sync'] or 'never'} ({status['last_result']})",
        buttons,
    )
    content += '\n    <section class="grid grid-cols-1 gap-4 mb-4">\n' + _endpoint_cards(settings) + "\n    </section>"
    content += _endpoint_form(settings, _field(query, "edit"))
    content += """
    <p class="mt-4 text-sm text-base-content/60">
      Records are updated through each provider's HTTPS API by the scheduler job on the
      <a class="link" href="/scheduler">Scheduler</a> page. Environment references such as
      <code>${SPACESHIP_API_KEY}</code> read the variables configured on the
      <a class="link" href="/ddns/settings">Settings</a> page.
    </p>""" + _script()
    return {"{{ENDPOINTS}}": content}


def render_settings(query: dict[str, list[str]]) -> dict[str, str]:
    settings = ddns_core.load_settings()
    interval = int(settings.get("sync_interval") or 300)
    interval_options = "\n".join(
        f'          <option value="{seconds}"{" selected" if seconds == interval else ""}>{_e(ddns_core.format_interval(seconds))}</option>'
        for seconds in ddns_core.INTERVALS
    )
    env_rows: list[str] = []
    for name, value in sorted((settings.get("env") or {}).items()):
        env_rows.append(
            f'            <div class="flex flex-wrap items-center gap-2">\n'
            f'              <code class="min-w-32 flex-1 break-all">{_e(name)}</code>\n'
            f'              <input class="input input-sm" type="password" name="value_{_e(name)}" placeholder="saved (leave blank to keep)">\n'
            f'              <label class="flex items-center gap-1 text-xs"><input class="checkbox checkbox-sm" type="checkbox" name="remove_{_e(name)}" value="1"> Remove</label>\n'
            f'            </div>'
        )
    env_list = "\n".join(env_rows) or (
        '            <p class="text-sm text-base-content/60">No variables stored yet.</p>'
    )
    job_note = ""
    if _scheduler is not None:
        job = _scheduler.find_managed_job(
            job_type="ddns_sync", owner="ddns_toolkit"
        )
        if job:
            job_note = (
                f'Scheduler job <a class="link" href="/scheduler/{_e(job["id"])}/edit">'
                f'{_e(job["name"])}</a> runs {_e(_scheduler.format_interval(int(job["interval_seconds"])))}.'
            )
        else:
            job_note = "No scheduler job yet; saving these settings creates one."
    content = _intro(
        "DDNS settings",
        "Choose the sync interval, public-IP source and environment variables used by endpoints.",
        '<button type="button" class="btn btn-sm" '
        "onclick=\"zbcDdnsPost({action: 'sync'}, true)\">Sync now</button>",
    )
    content += f"""    <div class="grid gap-4 lg:grid-cols-2">
      <section class="card card-border bg-base-100">
        <form id="ddns-settings-form" class="card-body gap-3">
          <h3 class="card-title text-base">Sync schedule</h3>
          <label class="form-control w-full">
            <span class="label-text">Sync interval</span>
            <select class="select select-sm w-full" name="sync_interval">
{interval_options}
            </select>
          </label>
          <label class="form-control w-full">
            <span class="label-text">Public IP source</span>
            <select class="select select-sm w-full" name="ip_detection">
              <option value="auto"{" selected" if settings.get('ip_detection') == 'auto' else ""}>Detect automatically (ipify)</option>
              <option value="env"{" selected" if settings.get('ip_detection') == 'env' else ""}>Use DDNS_IPV4 / DDNS_IPV6 variables</option>
            </select>
          </label>
          <p class="text-xs text-base-content/60">{job_note}</p>
          <div class="card-actions">
            <button type="button" class="btn btn-sm btn-primary" onclick="zbcDdnsForm(document.getElementById('ddns-settings-form'), 'save_settings')">Save settings</button>
          </div>
        </form>
      </section>
      <section class="card card-border bg-base-100">
        <div class="card-body gap-3">
          <h3 class="card-title text-base">Environment variables</h3>
          <p class="text-sm text-base-content/60">Stored unencrypted in the plugin data folder; values stay hidden once saved.</p>
          <div class="space-y-2">
{env_list}
          </div>
          <form id="ddns-env-form" class="grid gap-2">
            <label class="form-control">
              <span class="label-text">Name</span>
              <input class="input input-sm w-full" type="text" name="new_name" maxlength="63" placeholder="SPACESHIP_API_KEY">
            </label>
            <label class="form-control">
              <span class="label-text">Value</span>
              <input class="input input-sm w-full" type="password" name="new_value" maxlength="512" autocomplete="off">
            </label>
            <button type="button" class="btn btn-sm" onclick="zbcDdnsForm(document.getElementById('ddns-env-form'), 'add_env')">Add variable</button>
          </form>
          <form id="ddns-env-save-form" class="hidden"></form>
          <button type="button" class="btn btn-sm btn-primary" onclick="zbcDdnsPost(collectEnv(), 'save_settings')">Save environment</button>
        </div>
      </section>
    </div>""" + _script() + """
<script>
function collectEnv() {
  var fields = {action: 'save_settings'};
  var form = document.getElementById('ddns-settings-form');
  new FormData(form).forEach(function (value, key) { fields[key] = value; });
  document.querySelectorAll('input[name^="remove_"]').forEach(function (box) {
    if (box.checked) fields[box.name] = '1';
  });
  document.querySelectorAll('input[name^="value_"]').forEach(function (input) {
    if (input.value) fields[input.name] = input.value;
  });
  return fields;
}
</script>"""
    return {"{{SETTINGS}}": content}


def api_ddns(query: dict[str, list[str]]) -> dict[str, Any]:
    """Single POST bridge for endpoint CRUD, settings and manual sync."""
    action = _field(query, "action")
    settings = ddns_core.load_settings()

    if action == "sync":
        return ddns_core.sync_endpoints(settings)

    if action == "test_endpoint":
        return ddns_core.sync_one(_field(query, "id"))

    if action == "delete_endpoint":
        identifier = _field(query, "id")
        before = len(settings["endpoints"])
        settings["endpoints"] = [
            item for item in settings["endpoints"] if item.get("id") != identifier
        ]
        if len(settings["endpoints"]) == before:
            return _fail("Endpoint not found.")
        ddns_core.save_settings(settings)
        return _ok("Deleted the endpoint.")

    if action == "toggle_endpoint":
        endpoint = ddns_core.find_endpoint(settings, _field(query, "id"))
        if endpoint is None:
            return _fail("Endpoint not found.")
        endpoint["enabled"] = not bool(endpoint.get("enabled", True))
        ddns_core.save_settings(settings)
        return _ok(f"Endpoint {'enabled' if endpoint['enabled'] else 'disabled'}.")

    if action == "save_endpoint":
        identifier = _field(query, "id")
        endpoint = ddns_core.find_endpoint(settings, identifier) if identifier else None
        raw_credentials = {
            field: _field(query, f"cred_{field}")
            for field in ("api_key", "api_secret", "token", "username", "password")
        }
        if endpoint:
            for field, value in list(raw_credentials.items()):
                old = str((endpoint.get("credentials") or {}).get(field) or "")
                # A masked or blank field keeps the previously saved secret.
                if not value or value.startswith("********"):
                    raw_credentials[field] = old
        raw = {
            "name": _field(query, "name"),
            "provider": _field(query, "provider", "spaceship"),
            "domain": _field(query, "domain"),
            "record": _field(query, "record", "@"),
            "type": _field(query, "type", "A"),
            "ttl": _field(query, "ttl", "3600"),
            "ip": _field(query, "ip"),
            "zone_id": _field(query, "zone_id"),
            "enabled": _field(query, "enabled") in {"1", "true", "yes", "on"},
            "credentials": raw_credentials,
        }
        try:
            clean = ddns_core.validate_endpoint(raw, endpoint)
        except ValueError as exc:
            return _fail(str(exc))
        if endpoint:
            settings["endpoints"] = [
                clean if item.get("id") == identifier else item
                for item in settings["endpoints"]
            ]
        else:
            settings["endpoints"].append(clean)
        ddns_core.save_settings(settings)
        return _ok(f"Saved endpoint '{clean['name']}'.", id=clean["id"])

    if action in ("save_settings", "add_env"):
        interval_raw = _field(query, "sync_interval")
        if interval_raw:
            try:
                interval = int(interval_raw)
            except ValueError:
                return _fail("Invalid sync interval.")
            if interval not in ddns_core.INTERVALS:
                return _fail("Choose a listed sync interval.")
            settings["sync_interval"] = interval
        detection = _field(query, "ip_detection")
        if detection in ("auto", "env"):
            settings["ip_detection"] = detection
        for name, value in list((settings.get("env") or {}).items()):
            if _field(query, f"remove_{name}") == "1":
                settings["env"].pop(name, None)
            else:
                updated = _field(query, f"value_{name}")
                if updated:
                    settings["env"][name] = updated
        new_name = _field(query, "new_name").upper()
        if new_name:
            if not ddns_core.ENV_NAME_RE.match(new_name):
                return _fail("Variable names use A-Z, digits and underscores.")
            new_value = _field(query, "new_value")
            if new_value:
                settings["env"][new_name] = new_value
            else:
                return _fail("Enter a value for the new variable.")
        ddns_core.save_settings(settings)
        if _scheduler is not None:
            _scheduler.ensure_job(
                job_type="ddns_sync",
                name="DDNS sync",
                interval_seconds=settings["sync_interval"],
                config={"managed_by": "ddns_toolkit"},
                owner="ddns_toolkit",
            )
        return _ok("Saved DDNS settings.")

    return _fail("Unknown action.")


def ddns_status(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """JSON status for the homepage widget."""
    return ddns_core.status()


def home_widget(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    """Homepage card: managed endpoint count and last sync/update."""
    state = ddns_core.status()
    result = state["last_result"]
    result_class = {"success": "badge-success", "failed": "badge-error"}.get(result, "badge-ghost")
    last_sync = _e(state["last_sync"] or "never")
    message = _e(state["last_message"])
    html_text = f"""      <article class="card card-border bg-base-100 min-w-0" data-ddns-widget>
        <div class="card-body gap-2">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div>
              <h3 class="card-title text-base">DDNS Toolkit</h3>
              <p class="text-xs text-base-content/60">Endpoints managed</p>
            </div>
            <span class="badge badge-sm badge-soft {result_class}" data-role="ddns-result">{_e(result)}</span>
          </div>
          <div class="flex items-baseline gap-2">
            <span class="text-3xl font-semibold" data-role="ddns-count">{state['enabled']}</span>
            <span class="text-sm text-base-content/60">of <span data-role="ddns-total">{state['total']}</span> enabled</span>
          </div>
          <p class="text-xs text-base-content/60">Last sync: <span data-role="ddns-last">{last_sync}</span></p>
          <p class="text-xs break-words text-base-content/60" data-role="ddns-message">{message}</p>
          <div class="card-actions justify-end">
            <a class="btn btn-sm btn-ghost" href="/ddns">Manage endpoints</a>
          </div>
        </div>
      </article>
      <script>
      (function () {{
        var card = document.querySelector('[data-ddns-widget]');
        if (!card || card.dataset.wired) return;
        card.dataset.wired = '1';
        function set(role, value) {{
          var node = card.querySelector('[data-role="' + role + '"]');
          if (node) node.textContent = value;
        }}
        function refresh() {{
          fetch('/api/ddns/status', {{cache: 'no-store'}})
            .then(function (r) {{ return r.json(); }})
            .then(function (data) {{
              if (!data.ok) return;
              set('ddns-count', String(data.enabled));
              set('ddns-total', String(data.total));
              set('ddns-last', data.last_sync || 'never');
              set('ddns-message', data.last_message || '');
              var badge = card.querySelector('[data-role="ddns-result"]');
              badge.textContent = data.last_result;
              badge.className = 'badge badge-sm badge-soft ' +
                (data.last_result === 'success' ? 'badge-success' :
                 data.last_result === 'failed' ? 'badge-error' : 'badge-ghost');
            }})
            .catch(function () {{ /* keep the last known values offline */ }});
        }}
        setInterval(refresh, 5000);
      }})();
      </script>"""
    return {"{{DDNS_WIDGET}}": html_text}
