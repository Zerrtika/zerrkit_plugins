"""Trusted page handlers for the Win11GamingToolkit plugin.

The three original tool sets stay in isolated modules (``pages_tweaks.py``,
``pages_dns.py`` and ``pages_performance.py``) so each keeps its own state file
and helpers. This module loads them once and re-exports the handlers named in
``plugin.json``; the core app only ever talks to this module.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent


def _load(filename: str, module_name: str) -> ModuleType:
    path = HERE / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {filename}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_tweaks = _load("pages_tweaks.py", "zbc_gaming_toolkit_tweaks")
_dns = _load("pages_dns.py", "zbc_gaming_toolkit_dns")
_performance = _load("pages_performance.py", "zbc_gaming_toolkit_performance")

# Gaming tweaks (Overview / Settings / Libraries / Services / Telemetry)
render_overview = _tweaks.render_overview
render_settings = _tweaks.render_settings
render_libraries = _tweaks.render_libraries
render_services = _tweaks.render_services
render_telemetry = _tweaks.render_telemetry
api_apply = _tweaks.api_apply

# DNS checker
render_dns = _dns.render_dns

# Performance meter
render_monitor = _performance.render_monitor
api_processes = _performance.api_processes
api_sample = _performance.api_sample
api_settings = _performance.api_settings
nav_status = _performance.nav_status
