"""Trusted hook handlers for SimpleReverseProxy.

This service contributes its homepage card through the shared ``home_widgets``
hook instead of the core's automatically generated service card (the manifest
sets ``home_widget_only``). The markup deliberately reuses the core card's
``data-service`` / ``data-role`` / ``data-action`` attributes, so the homepage's
existing live status poll and confirmation handlers keep working unchanged.
"""

from __future__ import annotations

import html
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent  # zerrkit_plugins/ for an installed plugin
CONTROL_PANEL = ROOT.parent / "zerrkit" / "control_panel"
if str(CONTROL_PANEL) not in sys.path:
    sys.path.insert(0, str(CONTROL_PANEL))

try:
    import services
except ImportError:  # standalone import during development/tests
    services = None

KEY = "simplereverseproxy"


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def home_widget(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    item = None
    if services is not None:
        try:
            item = services.status(KEY)
        except Exception:
            item = None
    if item is None:
        return {"{{SRP_WIDGET}}": ""}

    name = str(item["name"])
    name_attr = _e(name)
    address = _e(item.get("address") or f"{item['host']}:{item['port']}")
    description = _e(item["description"])
    directory = _e(item["directory"])
    pid = _e(item["pid"]) if item["pid"] is not None else "—"
    started = _e(item["started_at"]) if item["started_at"] else "—"
    running = bool(item["running"])
    badge_class = (
        "badge badge-soft badge-success" if running else "badge badge-soft badge-error"
    )
    badge_text = "Running" if running else "Stopped"
    start_disabled = " disabled" if running else ""
    restart_disabled = "" if running else " disabled"
    stop_disabled = " disabled" if running else ""

    content = f"""<article class="card card-border bg-base-100 min-w-0" data-service="{KEY}">
  <div class="card-body">
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h2 class="card-title">{_e(name)}</h2>
        <p class="text-sm text-base-content/60">Address: <code class="break-all" data-role="address">{address}</code></p>
      </div>
      <span class="{badge_class}" data-role="badge">{badge_text}</span>
    </div>
    <details class="collapse collapse-arrow bg-base-200" data-role="details">
      <summary class="collapse-title text-sm font-medium">Details</summary>
      <div class="collapse-content text-sm">
        <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
          <dt class="text-base-content/60">Description</dt><dd>{description}</dd>
          <dt class="text-base-content/60">PID</dt><dd data-role="pid">{pid}</dd>
          <dt class="text-base-content/60">Since</dt><dd data-role="started">{started}</dd>
          <dt class="text-base-content/60">Source</dt><dd class="break-all"><code>{directory}</code></dd>
        </dl>
      </div>
    </details>
    <div class="card-actions flex-wrap">
      <form method="post" action="/service/{KEY}/start">
        <button type="submit" class="btn btn-sm" data-action="start"{start_disabled}>Start</button>
      </form>
      <form method="post" action="/service/{KEY}/restart">
        <button type="submit" class="btn btn-sm btn-warning" data-action="restart" data-confirm="Restart {name_attr}?"{restart_disabled}>Restart</button>
      </form>
      <form method="post" action="/service/{KEY}/stop">
        <button type="submit" class="btn btn-sm btn-error" data-action="stop" data-confirm="Stop {name_attr}?"{stop_disabled}>Stop</button>
      </form>
      <button type="button" class="btn btn-sm btn-ghost" data-log-key="{KEY}" data-log-name="{name_attr}">View log</button>
      <a class="btn btn-sm btn-ghost" href="/plugins/{KEY}/configure">Configure</a>
    </div>
  </div>
</article>"""
    return {"{{SRP_WIDGET}}": content}
