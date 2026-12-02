"""Trusted page handlers for the Networking Toolkit plugin.

The core app calls the ``render_ports``, ``render_map`` and ``api_ports``
handlers declared in ``plugin.json``. Port discovery lives in ``network_core``
and uses only fixed operating-system commands with ``shell=False``; request
values never become a command or a path.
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

_spec = importlib.util.spec_from_file_location("zbc_network_core", HERE / "network_core.py")
if _spec is None or _spec.loader is None:
    raise RuntimeError("Cannot load network_core.py")
network_core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(network_core)

KIND_INFO = {
    "firewall": ("Firewall blocked", "badge-error", "border-error", "outline-error"),
    "docker": ("Docker container", "badge-info", "border-info", "outline-info"),
    "process": ("Process", "badge-warning", "border-warning", "outline-warning"),
    "other": ("Open socket", "badge-ghost", "border-base-300", "outline-base-300"),
}


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _field(query: dict[str, list[str]] | None, name: str, default: str = "") -> str:
    values = (query or {}).get(name) or []
    return str(values[0]) if values else default


def _intro(text: str, buttons: str = "") -> str:
    return (
        '<div class="mb-4 flex flex-wrap items-center justify-between gap-2">'
        f'<p class="text-sm text-base-content/60">{text}</p>{buttons}</div>'
    )


def _refresh_button() -> str:
    return (
        '<button type="button" class="btn btn-sm btn-primary" '
        'onclick="zbcNetRefresh()">Refresh</button>'
    )


def _legend() -> str:
    items = []
    for kind, (label, badge, _border, _outline) in KIND_INFO.items():
        items.append(
            f'<span class="flex items-center gap-1 text-xs">'
            f'<span class="inline-block size-3 rounded-sm border-2 {_border}"></span>'
            f'{_e(label)}</span>'
        )
    return (
        '<div class="mb-4 flex flex-wrap items-center gap-4 rounded-box '
        'border border-base-300 bg-base-100 p-3">'
        '<span class="text-xs font-semibold">Legend</span>' + "".join(items) + "</div>"
    )


def _counts(state: dict[str, Any]) -> str:
    counts = state.get("counts") or {}
    badges = []
    for kind, (label, badge, _border, _outline) in KIND_INFO.items():
        badges.append(
            f'<span class="badge badge-sm badge-soft {badge}">'
            f'{_e(label)}: {int(counts.get(kind, 0))}</span>'
        )
    return (
        f'<span class="badge badge-sm badge-soft badge-primary">Total: {int(state.get("total", 0))}</span>'
        + "".join(badges)
        + f'<span class="text-xs text-base-content/60">Sampled {_e(state.get("generated", ""))} on {_e(state.get("os", ""))}</span>'
    )


def _script(mode: str) -> str:
    """Shared poller. Kept as a plain string so JS braces stay untouched."""
    return """
<script>
(function () {
  var MODE = '__MODE__';
  var ENDPOINT = '/api/network/ports';
  function esc(value) {
    var node = document.createElement('span');
    node.textContent = value === null || value === undefined ? '' : String(value);
    return node.innerHTML;
  }
  function badgeClass(kind) {
    if (kind === 'firewall') return 'badge-error';
    if (kind === 'docker') return 'badge-info';
    if (kind === 'process') return 'badge-warning';
    return 'badge-ghost';
  }
  function borderClass(kind) {
    if (kind === 'firewall') return 'border-error outline-error';
    if (kind === 'docker') return 'border-info outline-info';
    if (kind === 'process') return 'border-warning outline-warning';
    return 'border-base-300 outline-base-300';
  }
  function kindLabel(kind) {
    if (kind === 'firewall') return 'Firewall blocked';
    if (kind === 'docker') return 'Docker container';
    if (kind === 'process') return 'Process';
    return 'Open socket';
  }
  function renderList(ports) {
    if (!ports.length) {
      return '<article class="card card-border bg-base-100"><div class="card-body">'
        + '<p class="text-sm text-base-content/60">No active TCP/UDP sockets were found.</p>'
        + '</div></article>';
    }
    return ports.map(function (p) {
      var owner = p.container || p.process || (p.pid && p.pid !== '0' ? 'PID ' + p.pid : '—');
      var detail = p.container ? ('container ' + esc(p.container)) :
        (p.process ? esc(p.process) + (p.pid ? ' · PID ' + esc(p.pid) : '') : 'no owning process');
      return '<article class="card card-border bg-base-100" data-net-row>'
        + '<div class="card-body gap-1 py-3">'
        + '<div class="flex flex-wrap items-center justify-between gap-2">'
        + '<div class="flex items-baseline gap-2"><span class="text-lg font-semibold">' + esc(p.port) + '</span>'
        + '<span class="badge badge-sm badge-soft">' + esc(p.proto) + '</span>'
        + '<span class="badge badge-sm badge-soft ' + badgeClass(p.kind) + '">' + kindLabel(p.kind) + '</span></div>'
        + '<span class="text-xs text-base-content/60">' + esc(p.state) + '</span></div>'
        + '<div class="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-3">'
        + '<div><span class="text-base-content/60">Address</span><br><code>' + esc(p.address) + '</code></div>'
        + '<div><span class="text-base-content/60">Process</span><br><code>' + esc(owner) + '</code></div>'
        + '<div><span class="text-base-content/60">Details</span><br><span class="text-xs">' + detail + '</span></div>'
        + '</div></div></article>';
    }).join('');
  }
  function renderMap(ports) {
    if (!ports.length) {
      return '<p class="text-sm text-base-content/60">No active TCP/UDP sockets were found.</p>';
    }
    return '<div class="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-6">' + ports.map(function (p) {
      var owner = p.container || p.process || (p.pid && p.pid !== '0' ? 'PID ' + p.pid : 'idle');
      return '<article class="card bg-base-100 border-2 outline outline-2 '
        + borderClass(p.kind) + '" data-net-box>'
        + '<div class="card-body items-center gap-1 p-3 text-center">'
        + '<span class="text-xl font-semibold">' + esc(p.port) + '</span>'
        + '<span class="text-xs text-base-content/60">' + esc(p.proto) + '</span>'
        + '<span class="badge badge-xs badge-soft ' + badgeClass(p.kind) + '">' + kindLabel(p.kind) + '</span>'
        + '<span class="w-full truncate text-xs text-base-content/60" title="' + esc(owner) + '">' + esc(owner) + '</span>'
        + '<span class="w-full truncate text-xs text-base-content/50" title="' + esc(p.address) + '">' + esc(p.address) + '</span>'
        + '</div></article>';
    }).join('') + '</div>';
  }
  function apply(data) {
    if (!data || !data.ok) return;
    var host = document.getElementById('zbc-net-content');
    if (host) host.innerHTML = MODE === 'map' ? renderMap(data.ports) : renderList(data.ports);
    var counts = document.getElementById('zbc-net-counts');
    if (counts) {
      var c = data.counts || {};
      counts.innerHTML = '<span class="badge badge-sm badge-soft badge-primary">Total: '
        + esc(data.total) + '</span> '
        + '<span class="badge badge-sm badge-soft badge-error">Firewall blocked: ' + esc(c.firewall) + '</span> '
        + '<span class="badge badge-sm badge-soft badge-info">Docker container: ' + esc(c.docker) + '</span> '
        + '<span class="badge badge-sm badge-soft badge-warning">Process: ' + esc(c.process) + '</span> '
        + '<span class="badge badge-sm badge-soft badge-ghost">Open socket: ' + esc(c.other) + '</span> '
        + '<span class="text-xs text-base-content/60">Sampled ' + esc(data.generated) + ' on ' + esc(data.os) + '</span>';
    }
  }
  function load(force) {
    fetch(ENDPOINT + (force ? '?action=refresh' : ''), {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(apply)
      .catch(function () { /* keep the last known inventory offline */ });
  }
  window.zbcNetRefresh = function () { load(true); };
  setInterval(function () { load(false); }, 10000);
})();
</script>
""".replace("__MODE__", mode)


def api_ports(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """JSON inventory of active ports (also the POST bridge target)."""
    return network_core.snapshot(force=_field(query, "action") == "refresh")


def render_ports(query: dict[str, list[str]]) -> dict[str, str]:
    state = api_ports(query)
    content = _intro(
        f"Host socket inventory on {state.get('os', 'this host')}. "
        "Every listening or active TCP/UDP port, its bind address and the "
        "process, container or firewall rule responsible for it.",
        _refresh_button(),
    )
    content += f'<div id="zbc-net-counts" class="mb-4 flex flex-wrap items-center gap-2">{_counts(state)}</div>'
    content += '<section id="zbc-net-content" class="grid grid-cols-1 gap-2">'
    content += _render_rows(state.get("ports", []))
    content += "</section>"
    content += '<p class="mt-4 text-xs text-base-content/60">Refreshes every 10 seconds. '
    content += "Firewall rules are read from the host firewall; container ownership comes from <code>docker ps</code>.</p>"
    content += _script("list")
    return {"{{PORTS}}": content}


def _render_rows(ports: list[dict[str, Any]]) -> str:
    if not ports:
        return (
            '<article class="card card-border bg-base-100"><div class="card-body">'
            '<p class="text-sm text-base-content/60">No active TCP/UDP sockets were found.</p>'
            '</div></article>'
        )
    cards: list[str] = []
    for port in ports:
        kind = str(port.get("kind") or "other")
        label, badge, _border, _outline = KIND_INFO.get(kind, KIND_INFO["other"])
        owner = (
            port.get("container") or port.get("process") or
            (f"PID {port['pid']}" if port.get("pid") and port["pid"] != "0" else "—")
        )
        if port.get("container"):
            detail = f"container {_e(port['container'])}"
        elif port.get("process"):
            detail = f"{_e(port['process'])}{' · PID ' + _e(port['pid']) if port.get('pid') else ''}"
        else:
            detail = "no owning process"
        cards.append(
            '<article class="card card-border bg-base-100"><div class="card-body gap-1 py-3">'
            '<div class="flex flex-wrap items-center justify-between gap-2">'
            f'<div class="flex items-baseline gap-2"><span class="text-lg font-semibold">{_e(port["port"])}</span>'
            f'<span class="badge badge-sm badge-soft">{_e(port["proto"])}</span>'
            f'<span class="badge badge-sm badge-soft {badge}">{_e(label)}</span></div>'
            f'<span class="text-xs text-base-content/60">{_e(port["state"])}</span></div>'
            '<div class="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-3">'
            f'<div><span class="text-base-content/60">Address</span><br><code>{_e(port["address"])}</code></div>'
            f'<div><span class="text-base-content/60">Process</span><br><code>{_e(owner)}</code></div>'
            f'<div><span class="text-base-content/60">Details</span><br><span class="text-xs">{detail}</span></div>'
            '</div></div></article>'
        )
    return "\n".join(cards)


def render_map(query: dict[str, list[str]]) -> dict[str, str]:
    state = api_ports(query)
    content = _intro(
        "The same inventory shown as colour-coded boxes. Each box is one active "
        "socket; hover the process/address line for the full value.",
        _refresh_button(),
    )
    content += f'<div id="zbc-net-counts" class="mb-4 flex flex-wrap items-center gap-2">{_counts(state)}</div>'
    content += _legend()
    content += '<section id="zbc-net-content">' + _render_boxes(state.get("ports", [])) + "</section>"
    content += '<p class="mt-4 text-xs text-base-content/60">'
    content += "Blue = Docker-published port · Red = firewall-blocked · Orange = occupied by a process · Grey = other active socket.</p>"
    content += _script("map")
    return {"{{MAP}}": content}


def _render_boxes(ports: list[dict[str, Any]]) -> str:
    if not ports:
        return '<p class="text-sm text-base-content/60">No active TCP/UDP sockets were found.</p>'
    boxes: list[str] = []
    for port in ports:
        kind = str(port.get("kind") or "other")
        label, badge, border, outline = KIND_INFO.get(kind, KIND_INFO["other"])
        owner = (
            port.get("container") or port.get("process") or
            (f"PID {port['pid']}" if port.get("pid") and port["pid"] != "0" else "idle")
        )
        boxes.append(
            f'<article class="card bg-base-100 border-2 outline outline-2 {border} {outline}">'
            '<div class="card-body items-center gap-1 p-3 text-center">'
            f'<span class="text-xl font-semibold">{_e(port["port"])}</span>'
            f'<span class="text-xs text-base-content/60">{_e(port["proto"])}</span>'
            f'<span class="badge badge-xs badge-soft {badge}">{_e(label)}</span>'
            f'<span class="w-full truncate text-xs text-base-content/60" title="{_e(owner)}">{_e(owner)}</span>'
            f'<span class="w-full truncate text-xs text-base-content/50" title="{_e(port["address"])}">{_e(port["address"])}</span>'
            '</div></article>'
        )
    return (
        '<div class="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-6">'
        + "\n".join(boxes) + "</div>"
    )
