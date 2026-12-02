"""Trusted page handlers for the Firewall Toolkit plugin.

The core app calls the handlers declared in ``plugin.json``. All firewall work
is done by ``firewall_core`` through fixed argv lists with ``shell=False``;
form values only select an engine, an existing rule or a validated address,
port and chain. Enabling an engine here gives this toolkit permission to manage
it — it does not start or stop the host firewall service.
"""

from __future__ import annotations

import html
import importlib.util
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

_spec = importlib.util.spec_from_file_location("zbc_firewall_core", HERE / "firewall_core.py")
if _spec is None or _spec.loader is None:
    raise RuntimeError("Cannot load firewall_core.py")
firewall_core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(firewall_core)


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _field(query: dict[str, list[str]] | None, name: str, default: str = "") -> str:
    values = (query or {}).get(name) or []
    return str(values[0]) if values else default


def _checked(value: Any) -> str:
    return " checked" if value else ""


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


def _linux_notice() -> str:
    return (
        '<div role="alert" class="alert alert-warning">'
        "Firewall Toolkit supports Linux hosts (Debian, Ubuntu, Alpine and others) only.</div>"
    )


def _script() -> str:
    """Shared AJAX helper. Plain string so JavaScript braces stay untouched."""
    return """
<script>
(function () {
  var ENDPOINT = '/api/firewall';
  function params(fields) {
    var body = new URLSearchParams();
    Object.keys(fields).forEach(function (key) {
      if (fields[key] !== undefined && fields[key] !== null) body.append(key, fields[key]);
    });
    return body;
  }
  function toast(message, ok) {
    if (window.zbcToast) window.zbcToast(message, ok);
    else console.log((ok ? 'OK: ' : 'Error: ') + message);
  }
  window.zbcFirewallPost = function (fields, reload) {
    fetch(ENDPOINT, {method: 'POST', body: params(fields)})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        toast(data.message || (data.ok ? 'Done' : 'Failed'), !!data.ok);
        if (data.ok && reload) setTimeout(function () { location.reload(); }, 400);
      })
      .catch(function () { toast('Request failed', false); });
  };
  window.zbcFirewallForm = function (form, action, engine) {
    var fields = {action: action, engine: engine};
    new FormData(form).forEach(function (value, key) { fields[key] = value; });
    window.zbcFirewallPost(fields, true);
  };
  document.addEventListener('click', function (event) {
    var button = event.target.closest('[data-confirm]');
    if (button && !window.confirm(button.dataset.confirm)) event.preventDefault();
  });
})();
</script>
"""


# --- Engines -----------------------------------------------------------------------

def render_engines(query: dict[str, list[str]]) -> dict[str, str]:
    if firewall_core.HOST_OS != "linux":
        return {"{{ENGINES}}": _linux_notice()}
    settings = firewall_core.load_settings()
    state = firewall_core.status()
    content = _intro(
        "Firewall engines",
        f"Detected {state['distro']}. Enable the engines you want this toolkit to manage.",
    )
    cards: list[str] = []
    for item in state["engines"]:
        key = item["key"]
        available_badge = (
            '<span class="badge badge-sm badge-soft badge-success">Available</span>'
            if item["available"] else
            '<span class="badge badge-sm badge-soft badge-error">Not installed</span>'
        )
        enabled_badge = (
            '<span class="badge badge-sm badge-soft badge-info">Managed</span>'
            if item["enabled"] else
            '<span class="badge badge-sm badge-soft badge-ghost">Not managed</span>'
        )
        install_button = ""
        if not item["available"]:
            argv, text = firewall_core.install_command(key)
            detail = (
                f'Install with <code>{_e(text)}</code> or press the button below '
                "(needs root or passwordless sudo)."
                if argv else f"Install {_e(item['label'])} with your package manager."
            )
            install_button = (
                f'<button type="button" class="btn btn-sm btn-warning" '
                f'onclick="zbcFirewallPost({{action: \'install_engine\', engine: \'{key}\'}}, true)">'
                f"Install {_e(item['label'])}</button>"
            )
        else:
            detail = item["version"] or "Tool detected on PATH."
        link = ""
        if item["available"] and item["enabled"]:
            link = (
                f'<a class="btn btn-sm btn-primary" href="/firewall/{key}">'
                f"Manage rules</a>"
            )
        cards.append(f"""      <article class="card card-border bg-base-100">
        <div class="card-body gap-2">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div><h3 class="card-title text-base">{_e(item['label'])}</h3>
              <p class="text-xs text-base-content/60">{_e(detail)}</p></div>
            <div class="flex flex-wrap gap-1">{available_badge}{enabled_badge}</div>
          </div>
          <div class="flex flex-wrap items-center gap-2 text-sm">
            <span class="text-base-content/60">{int(item['rule_count'])} rules · {int(item['zone_count'])} zones · {int(item['disabled'])} disabled</span>
            <label class="flex items-center gap-2"><input class="checkbox checkbox-sm" type="checkbox"{_checked(item['enabled'])}
              onchange="zbcFirewallPost({{action: 'toggle_engine', engine: '{key}', enabled: this.checked ? '1' : '0'}}, true)"> Allow this toolkit to manage it</label>
          </div>
          <div class="card-actions flex-wrap gap-2">{link}{install_button}</div>
        </div>
      </article>""")
    content += '<section class="grid grid-cols-1 gap-4">' + "\n".join(cards) + "</section>"
    content += (
        '<p class="mt-4 text-xs text-base-content/60">'
        "Managing an engine only unlocks its rule pages; it never enables or disables "
        "the system firewall service. Firewall changes are made with the engine's own "
        "command-line tool and need root privileges on the host.</p>"
    )
    content += _script()
    return {"{{ENGINES}}": content}


# --- Engine pages ------------------------------------------------------------------

def _zone_cards(engine: str, zones: list[dict[str, Any]]) -> str:
    if not zones:
        return (
            '<article class="card card-border bg-base-100"><div class="card-body">'
            '<p class="text-sm text-base-content/60">No zones or chains found yet.</p>'
            '</div></article>'
        )
    cards: list[str] = []
    for zone in zones:
        labels = []
        for field in ("family", "table", "name"):
            if zone.get(field):
                labels.append(f"{field}: <code>{_e(zone[field])}</code>")
        cards.append(
            '<article class="card card-border bg-base-100"><div class="card-body gap-1 py-3">'
            f'<div class="flex flex-wrap items-center justify-between gap-2">'
            f'<span class="font-medium">{_e(zone.get("name") or "zone")}</span>'
            f'<span class="badge badge-sm badge-soft badge-ghost">{_e(zone.get("policy") or "no policy")}</span></div>'
            f'<p class="text-xs text-base-content/60">{" · ".join(labels)}</p></div></article>'
        )
    return '<section class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">' + "\n".join(cards) + "</section>"


def _rule_rows(engine: str, rules: list[dict[str, Any]], disabled: list[dict[str, Any]]) -> str:
    rows: list[str] = []
    for rule in rules:
        identifier = _e(rule.get("id") or "")
        rows.append(
            '<article class="card card-border bg-base-100"><div class="card-body gap-2 py-3">'
            '<div class="flex flex-wrap items-center justify-between gap-2">'
            f'<div class="min-w-0"><code class="break-all text-sm">{_e(rule.get("text") or rule.get("spec") or "")}</code>'
            f'<p class="text-xs text-base-content/60">{_e(rule.get("chain") or "")} · {_e(rule.get("family") or "")}</p></div>'
            '<div class="flex flex-wrap gap-2">'
            f'<button type="button" class="btn btn-sm btn-warning" onclick="zbcFirewallPost({{action: \'change_rule\', engine: \'{engine}\', id: \'{identifier}\', op: \'disable\'}}, true)">Disable</button>'
            f'<button type="button" class="btn btn-sm btn-error" data-confirm="Remove this rule?" onclick="zbcFirewallPost({{action: \'change_rule\', engine: \'{engine}\', id: \'{identifier}\', op: \'remove\'}}, true)">Remove</button>'
            '</div></div></div></article>'
        )
    if not rows:
        rows.append(
            '<article class="card card-border bg-base-100"><div class="card-body">'
            '<p class="text-sm text-base-content/60">No active rules found.</p></div></article>'
        )
    for saved in disabled:
        sid = _e(saved.get("sid") or "")
        rows.append(
            '<article class="card card-border bg-base-100 opacity-70"><div class="card-body gap-2 py-3">'
            '<div class="flex flex-wrap items-center justify-between gap-2">'
            f'<div class="min-w-0"><code class="break-all text-sm">{_e(saved.get("spec") or "")}</code>'
            '<span class="badge badge-sm badge-soft badge-ghost">Disabled</span></div>'
            '<div class="flex flex-wrap gap-2">'
            f'<button type="button" class="btn btn-sm" onclick="zbcFirewallPost({{action: \'restore_rule\', engine: \'{engine}\', sid: \'{sid}\'}}, true)">Restore</button>'
            f'<button type="button" class="btn btn-sm btn-ghost" onclick="zbcFirewallPost({{action: \'remove_disabled\', engine: \'{engine}\', sid: \'{sid}\'}}, true)">Forget</button>'
            '</div></div></div></article>'
        )
    return '<section class="grid grid-cols-1 gap-2">' + "\n".join(rows) + "</section>"


def _add_form(engine: str, data: dict[str, Any]) -> str:
    if engine == "iptables":
        chains = sorted({zone.get("name", "") for zone in data.get("zones", [])
                         if zone.get("name")} | {"INPUT", "OUTPUT", "FORWARD"})
        chain_options = "\n".join(
            f'<option value="{_e(chain)}">{_e(chain)}</option>' for chain in chains
        )
        fields = f"""
          <label class="form-control"><span class="label-text">Chain</span>
            <select class="select select-sm w-full" name="chain">{chain_options}</select></label>
          <label class="form-control"><span class="label-text">Target</span>
            <select class="select select-sm w-full" name="target">
              <option value="ACCEPT">ACCEPT</option><option value="DROP">DROP</option>
              <option value="REJECT">REJECT</option></select></label>
          <label class="form-control"><span class="label-text">Protocol</span>
            <select class="select select-sm w-full" name="proto">
              <option value="tcp">tcp</option><option value="udp">udp</option>
              <option value="icmp">icmp</option><option value="all">all</option></select></label>
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="form-control"><span class="label-text">Source IP / CIDR</span>
              <input class="input input-sm w-full" name="source" maxlength="80" placeholder="192.168.1.0/24 (blank = any)"></label>
            <label class="form-control"><span class="label-text">Destination IP / CIDR</span>
              <input class="input input-sm w-full" name="destination" maxlength="80" placeholder="blank = any"></label>
          </div>
          <label class="form-control"><span class="label-text">Destination port (tcp/udp)</span>
            <input class="input input-sm w-full" name="port" maxlength="20" placeholder="443 or 8000:8080"></label>"""
    elif engine == "ufw":
        fields = """
          <label class="form-control"><span class="label-text">Action</span>
            <select class="select select-sm w-full" name="action">
              <option value="allow">allow</option><option value="deny">deny</option>
              <option value="reject">reject</option><option value="limit">limit</option></select></label>
          <label class="form-control"><span class="label-text">Direction</span>
            <select class="select select-sm w-full" name="direction">
              <option value="in">in</option><option value="out">out</option>
              <option value="">either</option></select></label>
          <label class="form-control"><span class="label-text">Protocol</span>
            <select class="select select-sm w-full" name="proto">
              <option value="tcp">tcp</option><option value="udp">udp</option></select></label>
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="form-control"><span class="label-text">Source IP / CIDR</span>
              <input class="input input-sm w-full" name="source" maxlength="80" placeholder="blank = any"></label>
            <label class="form-control"><span class="label-text">Destination IP / CIDR</span>
              <input class="input input-sm w-full" name="destination" maxlength="80" placeholder="blank = any"></label>
          </div>
          <label class="form-control"><span class="label-text">Port</span>
            <input class="input input-sm w-full" name="port" maxlength="20" placeholder="22 or 8000:8080 (blank = protocol only)"></label>"""
    else:
        zones = data.get("zones", [])
        pairs = sorted({(z.get("family", ""), z.get("table", ""), z.get("name", ""))
                        for z in zones}, key=lambda item: "/".join(item))
        options = "\n".join(
            f'<option value="{_e(family)}|{_e(table)}|{_e(chain)}">'
            f'{_e(family)} {_e(table)} / {_e(chain)}</option>'
            for family, table, chain in pairs
        )
        fields = f"""
          <label class="form-control"><span class="label-text">Table / chain</span>
            <select class="select select-sm w-full" name="target_chain">{options}</select></label>
          <label class="form-control"><span class="label-text">Verdict</span>
            <select class="select select-sm w-full" name="target">
              <option value="accept">accept</option><option value="drop">drop</option>
              <option value="reject">reject</option></select></label>
          <label class="form-control"><span class="label-text">Protocol</span>
            <select class="select select-sm w-full" name="proto">
              <option value="tcp">tcp</option><option value="udp">udp</option></select></label>
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="form-control"><span class="label-text">Source IP / CIDR</span>
              <input class="input input-sm w-full" name="source" maxlength="80" placeholder="blank = any"></label>
            <label class="form-control"><span class="label-text">Port</span>
              <input class="input input-sm w-full" name="port" maxlength="20" placeholder="443 or 8000:8080"></label>
          </div>"""
    return (
        '<details class="collapse collapse-arrow bg-base-100 mb-4"><summary class="collapse-title font-medium">'
        "Add a rule</summary><div class=\"collapse-content\">"
        f'<form id="rule-form" class="grid gap-3 py-2 sm:grid-cols-2">{fields}'
        '<div class="card-actions sm:col-span-2">'
        f'<button type="button" class="btn btn-sm btn-primary" '
        f'onclick="zbcFirewallForm(document.getElementById(\'rule-form\'), \'add_rule\', \'{engine}\')">Add rule</button>'
        "</div></form></div></details>"
    )


def _render_engine_page(engine: str, query: dict[str, list[str]]) -> dict[str, str]:
    engine = firewall_core._engine(engine)
    if firewall_core.HOST_OS != "linux":
        return {"{{RULES}}": _linux_notice()}
    settings = firewall_core.load_settings()
    if not settings["engines"][engine].get("enabled"):
        return {
            "{{RULES}}": _intro(
                f"{firewall_core.ENGINES[engine]['label']} is not managed",
                "Enable this engine on the Engines page first.",
            )
            + '<a class="btn btn-sm btn-primary" href="/firewall/engines">Go to Engines</a>'
        }
    available = firewall_core.availability(engine)
    if not available["available"]:
        return {
            "{{RULES}}": _intro(
                f"{firewall_core.ENGINES[engine]['label']} is not installed",
                "Install the engine on the Engines page first.",
            )
            + '<a class="btn btn-sm btn-warning" href="/firewall/engines">Install engine</a>'
        }
    data = firewall_core.snapshot(engine)
    content = _intro(
        f"{firewall_core.ENGINES[engine]['label']} rules",
        f"{len(data.get('rules', []))} active rules · {len(data.get('zones', []))} zones · "
        f"{available['version']}",
    )
    content += (
        '<p class="mb-4 text-xs text-base-content/60">'
        "Disabling a rule removes it from the live firewall and keeps a copy in the "
        "disabled list below so it can be restored. Root privileges are required.</p>"
    )
    content += "<h3 class=\"mb-2 text-base font-semibold\">Zones / chains</h3>"
    content += _zone_cards(engine, data.get("zones", []))
    content += '<h3 class="mb-2 mt-6 text-base font-semibold">Rules</h3>'
    content += _rule_rows(engine, data.get("rules", []),
                          settings["disabled_rules"].get(engine, []))
    content += '<div class="mt-4">' + _add_form(engine, data) + "</div>"
    content += _script()
    return {"{{RULES}}": content}


def render_iptables(query: dict[str, list[str]]) -> dict[str, str]:
    return _render_engine_page("iptables", query)


def render_ufw(query: dict[str, list[str]]) -> dict[str, str]:
    return _render_engine_page("ufw", query)


def render_nftables(query: dict[str, list[str]]) -> dict[str, str]:
    return _render_engine_page("nftables", query)


# --- JSON bridge and widget --------------------------------------------------------

def api_firewall(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    if firewall_core.HOST_OS != "linux":
        return _fail("Firewall Toolkit supports Linux only.")
    action = _field(query, "action")
    engine = _field(query, "engine")
    try:
        if action == "toggle_engine":
            engine = firewall_core._engine(engine)
            settings = firewall_core.load_settings()
            settings["engines"][engine]["enabled"] = _field(query, "enabled") in (
                "1", "true", "on", "yes"
            )
            firewall_core.save_settings(settings)
            return _ok(f"{firewall_core.ENGINES[engine]['label']} management "
                       f"{'enabled' if settings['engines'][engine]['enabled'] else 'disabled'}.")
        if action == "install_engine":
            ok, message = firewall_core.install_engine(engine)
            return _ok(message, ok=ok)
        if action == "add_rule":
            ok, message = firewall_core.add_rule(engine, query or {})
            return _ok(message, ok=ok)
        if action == "change_rule":
            ok, message = firewall_core.change_rule(
                engine, query or {}, disable=_field(query, "op") == "disable"
            )
            return _ok(message, ok=ok)
        if action == "restore_rule":
            ok, message = firewall_core.restore_rule(engine, _field(query, "sid"))
            return _ok(message, ok=ok)
        if action == "remove_disabled":
            ok, message = firewall_core.remove_disabled(engine, _field(query, "sid"))
            return _ok(message, ok=ok)
    except ValueError as exc:
        return _fail(str(exc))
    return _fail("Unknown action.")


def firewall_status(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    return firewall_core.status()


def home_widget(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    state = firewall_core.status()
    rows: list[str] = []
    for engine in state["engines"]:
        if not engine["enabled"]:
            continue
        badge = "badge-success" if engine["available"] else "badge-error"
        rows.append(
            f'<div class="flex items-center justify-between gap-2 border-b border-base-200 py-1">'
            f'<span class="text-sm">{_e(engine["label"])} '
            f'<span class="badge badge-xs badge-soft {badge}">'
            f'{"available" if engine["available"] else "missing"}</span></span>'
            f'<span class="text-xs"><strong data-role="fw-rules-{_e(engine["key"])}">{int(engine["rule_count"])}</strong> rules</span></div>'
        )
    content = f"""      <article class="card card-border bg-base-100 min-w-0" data-fw-widget>
        <div class="card-body gap-2">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div><h3 class="card-title text-base">Firewall Toolkit</h3>
              <p class="text-xs text-base-content/60">Active rules per engine</p></div>
            <span class="badge badge-sm badge-soft badge-ghost">{_e(state['distro'])}</span>
          </div>
          <div class="text-sm">
            {''.join(rows) or '<p class="text-xs text-base-content/60">No engines enabled yet.</p>'}
          </div>
          <p class="text-xs text-base-content/60"><span data-role="fw-total">{int(state['total_rules'])}</span> active rules in total</p>
          <div class="card-actions justify-end">
            <a class="btn btn-sm btn-ghost" href="/firewall/engines">Manage firewall</a>
          </div>
        </div>
      </article>
      <script>
      (function () {{
        var card = document.querySelector('[data-fw-widget]');
        if (!card || card.dataset.wired) return;
        card.dataset.wired = '1';
        function set(role, value) {{
          var node = card.querySelector('[data-role="' + role + '"]');
          if (node) node.textContent = value;
        }}
        function refresh() {{
          fetch('/api/firewall/status', {{cache: 'no-store'}})
            .then(function (r) {{ return r.json(); }})
            .then(function (data) {{
              if (!data.ok) return;
              set('fw-total', String(data.total_rules));
              (data.engines || []).forEach(function (engine) {{
                if (engine.enabled) set('fw-rules-' + engine.key, String(engine.rule_count));
              }});
            }})
            .catch(function () {{ /* keep last known values offline */ }});
        }}
        setInterval(refresh, 5000);
      }})();
      </script>"""
    return {"{{FW_WIDGET}}": content}
