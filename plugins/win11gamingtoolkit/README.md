# Win11GamingToolkit

A Windows 11 gaming toolkit for ZerrKit - Power User Toolkit. It combines three
earlier plugins — Win11GamingTweaker, Win11DNSChecker and
Win11GamingPerformaneMeter — into one install and one **Win11GamingToolkit**
sidebar dropdown.

## Install

Install `Win11GamingToolkit.zip` from the marketplace (one click) or at
`/plugins/install`, then enable it on `/plugins`. Run the panel as Administrator
for system-wide changes. The plugin is dashboard-only: it launches no service.

## Pages

| Page | Path | What it does |
| --- | --- | --- |
| Overview | `/win11-gaming` | Host CPU/RAM/GPU/storage/power plan/ReBAR |
| Settings | `/win11-gaming/settings` | Current values, recommendations and risks |
| Libraries | `/win11-gaming/libraries` | Runtime checks plus winget install/copy |
| Services | `/win11-gaming/services` | Windows service state and controls |
| Telemetry | `/win11-gaming/telemetry` | Telemetry services and registry controls |
| DNS Checker | `/win11-gaming-dns` | Resolver latency, apply/restore DNS with netsh |
| Performance Meter | `/win11-gaming-performance` | Live per-process CPU/GPU/FPS graphs and bottleneck detection |

All seven pages declare `"group": "Win11GamingToolkit"`, so the core renders one
sidebar dropdown, ordered by each page's `order` value (Overview first).
JSON endpoints used by the pages keep their original paths:
`/api/gaming-tweaks/apply`, `/api/gaming-performance/processes`,
`/api/gaming-performance/sample` and `/api/gaming-performance/settings`.

## State and sources

Each original tool set remains an isolated module (`pages_tweaks.py`,
`pages_dns.py`, `pages_performance.py`) loaded by `pages.py`. Runtime state lives
in `zerrkit_plugins/runtime/plugin_data/win11gamingtoolkit/` (`ZBCP_DATA_DIR`
override): `dns_settings.json` holds custom resolvers and `monitor.json` holds
the shared on/off toggle and interval. Older in-folder files are migrated on
first load; neither is shipped in the archive. The performance meter reads PowerShell/CIM, nvidia-smi and the
optional PresentMon console app (`Intel.PresentMon.Console`); missing counters
show no value rather than a guess. Tweak, service and DNS commands are fixed
argv lists built in the plugin code — HTTP input only selects a named action.

## Rebuilding the archive

From the repository root:

```
python -c "import pathlib,zipfile; s=pathlib.Path('zerrkit_plugins/plugins/win11gamingtoolkit'); skip={'__pycache__','dns_settings.json','monitor.json'}; z=zipfile.ZipFile('zerrkit_plugins/archives/Win11GamingToolkit.zip','w',zipfile.ZIP_DEFLATED); [z.write(p,p.relative_to(s)) for p in sorted(s.rglob('*')) if p.is_file() and not any(part in skip for part in p.parts)]; z.close()"
```

The marketplace install from the sibling repository uses the archive in
`zerrkit_plugins/archives/` automatically.
