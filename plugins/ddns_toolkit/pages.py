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
import re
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


def _default_provider(settings: dict[str, Any]) -> str:
    for name in ddns_core.PROVIDERS:
        if ddns_core.provider_configured(name, settings):
            return name
    return next(iter(ddns_core.PROVIDERS))


def _provider_options(settings: dict[str, Any], selected: str) -> str:
    chosen = selected or _default_provider(settings)
    options: list[str] = []
    for key, info in ddns_core.PROVIDERS.items():
        state = "configured" if ddns_core.provider_configured(key, settings) else "not configured"
        options.append(
            f'          <option value="{_e(key)}"{" selected" if key == chosen else ""}>'
            f'{_e(info["label"])} ({state})</option>'
        )
    return "\n".join(options)


def _provider_vars(provider: str) -> list[tuple[str, str, str]]:
    """Return (form field, env name, label) for a provider's credentials."""
    fields = [
        (field, aliases[0], field.replace("_", " ").title())
        for field, aliases in ddns_core.PROVIDER_ENV_ALIASES[provider].items()
    ]
    if provider == "cloudflare":
        fields.append(("zone_id", ddns_core.ZONE_ENV_KEY, "Zone Id"))
    return fields


def _endpoint_form(settings: dict[str, Any], edit_id: str) -> str:
    existing = ddns_core.find_endpoint(settings, edit_id) if edit_id else None
    endpoint = existing or {
        "id": "", "domain": "", "provider": _default_provider(settings),
        "address": "", "ttl": 3600,
    }
    selected_provider = str(endpoint.get("provider") or _default_provider(settings))
    provider_warning = ""
    if selected_provider and not ddns_core.provider_configured(selected_provider, settings):
        provider_warning = (
            '<p class="text-xs text-warning">The selected resolver is not configured. '
            'Add its variables on the <a class="link" href="/ddns/settings">Settings</a> page.</p>'
        )
    return f"""      <details class="collapse collapse-arrow bg-base-100"{" open" if existing else ""}>
        <summary class="collapse-title font-medium">{'Edit endpoint' if existing else 'Add endpoint'}</summary>
        <div class="collapse-content">
          <form id="ddns-endpoint-form" class="grid gap-3 py-2">
            <input type="hidden" name="id" value="{_e(endpoint.get('id') or '')}">
            <div class="grid gap-3 sm:grid-cols-2">
              <label class="form-control">
                <span class="label-text">Domain</span>
                <input class="input input-sm w-full" type="text" name="domain" maxlength="253" required value="{_e(endpoint.get('domain') or '')}" placeholder="home.example.com">
              </label>
              <label class="form-control">
                <span class="label-text">Address</span>
                <input class="input input-sm w-full" type="text" name="address" maxlength="200" value="{_e(endpoint.get('address') or '')}" placeholder="blank = auto, or ${{VAR}}">
              </label>
            </div>
            <label class="form-control w-full">
              <span class="label-text">TTL (seconds or ${{ENV_NAME}})</span>
              <input class="input input-sm w-full" type="text" name="ttl" maxlength="200" value="{_e(endpoint.get('ttl') or 3600)}" placeholder="3600 or ${{DDNS_TTL}}">
            </label>
            <label class="form-control w-full">
              <span class="label-text">DNS resolver</span>
              <select class="select select-sm w-full" name="provider">
{_provider_options(settings, selected_provider)}
              </select>
            </label>
{provider_warning}
            <p class="text-xs text-base-content/60">
              The full hostname goes in Domain (e.g. <code>home.example.com</code> or
              <code>example.com</code> for the apex). Leave Address blank to detect this
              host's public IP, or enter an IPv4/IPv6 address or a <code>${{NAME}}</code>
              variable. Set the resolver here; its credentials are configured on the
              <a class="link" href="/ddns/settings">Settings</a> page.
            </p>
            <div class="card-actions">
              <button type="button" class="btn btn-sm btn-primary" onclick="zbcDdnsForm(document.getElementById('ddns-endpoint-form'), 'save_endpoint')">Save endpoint</button>
              <a class="btn btn-sm btn-ghost" href="/ddns/endpoints">Cancel</a>
            </div>
          </form>
        </div>
      </details>"""


def _endpoint_cards(settings: dict[str, Any]) -> str:
    cards: list[str] = []
    for endpoint in settings.get("endpoints", []):
        identifier = _e(endpoint.get("id") or "")
        chosen = str(endpoint.get("provider") or "")
        provider_label = ddns_core.PROVIDERS.get(chosen, {}).get(
            "label", chosen or "Provider not set"
        )
        if not ddns_core.provider_configured(chosen, settings):
            provider_label += " (not configured)"
        domain = _e(endpoint.get("domain") or "endpoint")
        address = _e(endpoint.get("address") or "auto")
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
                <h3 class="card-title text-base break-words">{domain}</h3>
                <p class="text-xs text-base-content/60">TTL {ttl_display}</p>
              </div>
              <div class="flex flex-col items-end gap-1">
                {enabled_badge}
                <span class="badge badge-sm badge-soft badge-info">{_e(provider_label)}</span>
                <span class="badge badge-sm badge-soft {result_class}">{_e(result)}</span>
              </div>
            </div>
            <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
              <dt class="text-base-content/60">Address</dt><dd><code>{address}</code></dd>
              <dt class="text-base-content/60">Last sync</dt><dd>{last_sync}</dd>
              <dt class="text-base-content/60">Last IP</dt><dd><code>{_e(endpoint.get('last_ip') or '—')}</code></dd>
            </dl>
            <div class="card-actions flex-wrap gap-2">
              <a class="btn btn-sm btn-ghost" href="/ddns/endpoints?edit={identifier}">Edit</a>
              <button type="button" class="btn btn-sm" onclick="zbcDdnsPost({{action: 'test_endpoint', id: '{identifier}'}}, true)">Sync now</button>
              <button type="button" class="btn btn-sm btn-ghost" onclick="zbcDdnsPost({{action: 'toggle_endpoint', id: '{identifier}'}}, true)">{'Disable' if endpoint.get('enabled', True) else 'Enable'}</button>
              <button type="button" class="btn btn-sm btn-error" data-confirm="Delete {domain}?" onclick="zbcDdnsPost({{action: 'delete_endpoint', id: '{identifier}'}}, true)">Delete</button>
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
      Each endpoint only needs a full Domain, an Address and a TTL. The provider
      and its credentials come from <code>DDNS_PROVIDER</code> and the matching
      variables on the <a class="link" href="/ddns/settings">Settings</a> page;
      leave Address blank to detect this host's public IP. Updates run through
      the <a class="link" href="/scheduler">Scheduler</a> page.
    </p>""" + _script()
    return {"{{ENDPOINTS}}": content}


def _provider_credentials_section(settings: dict[str, Any]) -> str:
    cards: list[str] = []
    for provider, info in ddns_core.PROVIDERS.items():
        configured = ddns_core.provider_configured(provider, settings)
        badge = (
            '<span class="badge badge-sm badge-soft badge-success">Configured</span>'
            if configured else
            '<span class="badge badge-sm badge-soft badge-ghost">Not configured</span>'
        )
        rows: list[str] = []
        for field, env_name, label in _provider_vars(provider):
            saved = bool((settings.get("env") or {}).get(env_name))
            placeholder = "saved (leave blank to keep)" if saved else _e(env_name)
            rows.append(
                f'          <label class="form-control">\n'
                f'            <span class="label-text">{_e(label)}</span>\n'
                f'            <input class="input input-sm w-full" type="password" '
                f'name="provider_var_{provider}_{field}" autocomplete="off" '
                f'placeholder="{placeholder}">\n'
                f'          </label>'
            )
        cards.append(f"""      <section class="card card-border bg-base-100">
        <div class="card-body gap-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h3 class="card-title text-base">{_e(info['label'])}</h3>
            {badge}
          </div>
          <div class="grid gap-2 sm:grid-cols-2">
{chr(10).join(rows)}
          </div>
          <button type="button" class="btn btn-sm w-fit"
                  onclick="zbcDdnsPost({{action: 'test_provider', provider: '{provider}'}}, false)">Test</button>
        </div>
      </section>""")
    return (
        '<div class="mt-4 grid gap-4 sm:grid-cols-2">'
        + "\n".join(cards) + "</div>"
    )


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
    buttons = (
        '<button type="button" class="btn btn-sm" '
        "onclick=\"zbcDdnsPost({action: 'sync'}, true)\">Sync now</button>"
        '<button type="button" class="btn btn-sm btn-primary" '
        "onclick=\"zbcDdnsPost(zbcDdnsSettingsFields(), true)\">Save settings</button>"
    )
    content = _intro(
        "DDNS settings",
        "Choose the sync interval, provider credentials and environment variables used by endpoints.",
        buttons,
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
          <p class="text-xs text-base-content/60">
            Save settings stores the sync schedule and every variable edit together.
          </p>
        </form>
      </section>
      <section class="card card-border bg-base-100">
        <div class="card-body gap-3">
          <h3 class="card-title text-base">Environment variables</h3>
          <p class="text-sm text-base-content/60">Stored unencrypted in the plugin data folder; values stay hidden once saved.</p>
          <p class="text-xs text-base-content/60">
            Choose the resolver on each endpoint and set its variables here:
            <code>SPACESHIP_API_KEY</code> + <code>SPACESHIP_API_SECRET</code>,
            <code>CLOUDFLARE_TOKEN</code> + <code>CLOUDFLARE_ZONE_ID</code>,
            <code>DUCKDNS_TOKEN</code>, or <code>NOIP_USERNAME</code> + <code>NOIP_PASSWORD</code>.
            Older <code>LIBDNS_*</code> names are still accepted.
          </p>
          <div class="space-y-2">
{env_list}
          </div>
          <div id="ddns-new-vars" class="space-y-2"></div>
          <button type="button" class="btn btn-sm w-fit" onclick="zbcDdnsAddVariable()">Add variable</button>
          <p class="text-xs text-base-content/60">
            Adding a variable only shows new fields here. Fill them in and press
            <strong>Save settings</strong> above to store them.
          </p>
        </div>
      </section>
    </div>""" + _provider_credentials_section(settings) + _script() + """
<script>
(function () {
  window.zbcDdnsAddVariable = function () {
    var host = document.getElementById('ddns-new-vars');
    if (!host) return;
    var index = host.querySelectorAll('[data-new-var]').length;
    var row = document.createElement('div');
    row.setAttribute('data-new-var', '1');
    row.className = 'grid gap-2 rounded-box border border-base-300 p-3';
    row.innerHTML =
      '<label class="form-control"><span class="label-text">Name</span>'
      + '<input class="input input-sm w-full" type="text" maxlength="63" '
      + 'name="new_name_' + index + '" placeholder="DDNS_API_KEY"></label>'
      + '<label class="form-control"><span class="label-text">Value</span>'
      + '<input class="input input-sm w-full" type="password" maxlength="512" '
      + 'autocomplete="off" name="new_value_' + index + '"></label>';
    host.appendChild(row);
    row.querySelector('input').focus();
  };
  window.zbcDdnsSettingsFields = function () {
    var fields = {action: 'save_settings'};
    var form = document.getElementById('ddns-settings-form');
    if (form) new FormData(form).forEach(function (value, key) { fields[key] = value; });
    document.querySelectorAll('input[name^="remove_"]').forEach(function (box) {
      if (box.checked) fields[box.name] = '1';
    });
    document.querySelectorAll('input[name^="value_"]').forEach(function (input) {
      if (input.value) fields[input.name] = input.value;
    });
    document.querySelectorAll('input[name^="provider_var_"]').forEach(function (input) {
      if (input.value) fields[input.name] = input.value;
    });
    var host = document.getElementById('ddns-new-vars');
    if (host) {
      host.querySelectorAll('input[name^="new_name_"], input[name^="new_value_"]')
        .forEach(function (input) {
          if (input.value) fields[input.name] = input.value;
        });
    }
    return fields;
  };
})();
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

    if action == "test_provider":
        return ddns_core.test_provider(_field(query, "provider"), settings)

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
        enabled_raw = _field(query, "enabled")
        enabled = (
            enabled_raw in {"1", "true", "yes", "on"}
            if enabled_raw else bool((endpoint or {}).get("enabled", True))
        )
        raw = {
            "provider": _field(query, "provider"),
            "domain": _field(query, "domain"),
            "address": _field(query, "address"),
            "ttl": _field(query, "ttl", "3600"),
            "enabled": enabled,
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
        return _ok(f"Saved endpoint '{clean['domain']}'.", id=clean["id"])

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
        # Settings rows are indexed (new_name_0 / new_value_0, ...) so one save
        # can add several variables at once. Keep the old unpaired fields too.
        new_pairs: list[tuple[str, str]] = []
        for key in sorted(query):
            match = re.fullmatch(r"new_name_(\d+)", key)
            if match:
                new_pairs.append((
                    _field(query, key).upper(),
                    _field(query, f"new_value_{match.group(1)}"),
                ))
        legacy_name = _field(query, "new_name").upper()
        if legacy_name:
            new_pairs.append((legacy_name, _field(query, "new_value")))
        for new_name, new_value in new_pairs:
            if not new_name and not new_value:
                continue
            if not new_name:
                return _fail("Enter a name for the new variable.")
            if not ddns_core.ENV_NAME_RE.match(new_name):
                return _fail("Variable names use A-Z, digits and underscores.")
            if not new_value:
                return _fail(f"Enter a value for {new_name}.")
            settings["env"][new_name] = new_value
        # Dedicated provider credential fields override the generic env rows.
        for provider, aliases in ddns_core.PROVIDER_ENV_ALIASES.items():
            for field, alias_names in aliases.items():
                raw_value = _field(query, f"provider_var_{provider}_{field}")
                if raw_value:
                    settings["env"][alias_names[0]] = raw_value
        zone_value = _field(query, "provider_var_cloudflare_zone_id")
        if zone_value:
            settings["env"][ddns_core.ZONE_ENV_KEY] = zone_value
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
            <a class="btn btn-sm btn-ghost" href="/ddns/endpoints">Manage endpoints</a>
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
